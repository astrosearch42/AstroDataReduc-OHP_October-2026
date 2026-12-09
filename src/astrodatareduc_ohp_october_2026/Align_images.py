from concurrent.futures import ThreadPoolExecutor

import astroalign as aa
from skimage.transform import SimilarityTransform

from .Utils.Utils import (
    FITS_SUFFIXES,
    Path,
    debayer_bilinear,
    image_group_key,
    np,
    processing_workers,
    read_raw_image,
    tk_window_folder_selection,
    write_fits_image,
)

ALIGNED_SUFFIX = "_aligned"
REDUCED_MARKER = "_reduced"
DETECTION_SIGMAS = (5, 4, 3, 2)


def fits_files(directory: Path) -> list[Path]:
    """Retourne les fichiers FITS réduits, en excluant les sorties d'alignement."""
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file()
        and path.suffix.lower() in FITS_SUFFIXES
        and REDUCED_MARKER in path.stem.lower()
        and not path.stem.lower().endswith(ALIGNED_SUFFIX)
    )


def read_image(path: Path) -> tuple[np.ndarray, object]:
    data, header = read_raw_image(path, get_header=1)
    if data is None:
        raise ValueError(f"Le fichier FITS ne contient pas de données : {path}")
    if data.ndim != 2:
        raise ValueError(
            f"L'image FITS doit être en 2 dimensions ({path}, forme {data.shape})."
        )
    if not np.issubdtype(data.dtype, np.number):
        raise TypeError(f"Les données FITS doivent être numériques : {path}")
    return np.asarray(data, dtype=np.float32), header


def color_alignment_data(
    data: np.ndarray,
    header: object,
) -> tuple[np.ndarray, object]:
    """Convertit une mosaïque Bayer en plans RGB avant toute reprojection."""
    if data.ndim != 2 or not header.get("BAYERPAT"):
        return data, header
    rgb = debayer_bilinear(data, str(header["BAYERPAT"]))
    header = header.copy()
    header["DEBAYER"] = "BILINEAR"
    header.remove("BAYERPAT", ignore_missing=True)
    return rgb, header


def _translation_alignment(
    source: np.ndarray,
    reference: np.ndarray,
) -> tuple[SimilarityTransform, int, float]:
    """Estime une translation fiable quand Astroalign ne trouve pas assez de triangles."""
    source_points = aa._find_sources(source, detection_sigma=5, min_area=5)[:100]
    reference_points = aa._find_sources(reference, detection_sigma=5, min_area=5)[:100]
    if len(source_points) == 0 or len(reference_points) == 0:
        raise ValueError("Aucune étoile détectée pour estimer une translation.")

    differences = reference_points[None, :, :] - source_points[:, None, :]
    nearby = np.all(np.abs(differences) <= 20, axis=2)
    if not np.any(nearby):
        raise ValueError("Aucune étoile commune à moins de 20 pixels.")

    shift_bins = np.rint(differences[nearby]).astype(np.int32)
    unique_bins, vote_counts = np.unique(
        shift_bins,
        axis=0,
        return_counts=True,
    )
    best_bin = unique_bins[np.argmax(vote_counts)]
    cluster = differences[
        np.all(np.abs(differences - best_bin) <= 1, axis=2)
    ]
    shift = np.median(cluster, axis=0)

    matched_pairs = []
    for _ in range(4):
        distances = np.linalg.norm(
            source_points[:, None, :] + shift - reference_points[None, :, :],
            axis=2,
        )
        used_sources = set()
        used_references = set()
        matched_pairs = []
        for flat_index in np.argsort(distances, axis=None):
            source_index, reference_index = np.unravel_index(
                flat_index,
                distances.shape,
            )
            if distances[source_index, reference_index] > 2.5:
                break
            if (
                source_index in used_sources
                or reference_index in used_references
            ):
                continue
            used_sources.add(source_index)
            used_references.add(reference_index)
            matched_pairs.append((source_index, reference_index))
        if len(matched_pairs) < 6:
            raise ValueError(
                "Moins de six étoiles communes confirment la translation."
            )
        source_indices, reference_indices = np.asarray(matched_pairs).T
        matched_differences = (
            reference_points[reference_indices] - source_points[source_indices]
        )
        shift = np.median(matched_differences, axis=0)

    residuals = np.linalg.norm(
        source_points[source_indices] + shift - reference_points[reference_indices],
        axis=1,
    )
    rms = float(np.sqrt(np.mean(residuals**2)))
    if rms > 1.25:
        raise ValueError(
            f"Les étoiles ne confirment pas une translation précise "
            f"(erreur quadratique {rms:.2f} px)."
        )

    return (
        SimilarityTransform(translation=(float(shift[0]), float(shift[1]))),
        len(matched_pairs),
        rms,
    )


def register_image(
    source: np.ndarray,
    reference: np.ndarray,
) -> np.ndarray:
    """Aligne des images 2D ou leurs trois plans RGB avec une transformation commune."""
    if source.ndim == 2 and reference.ndim == 2:
        last_error = None
        for detection_sigma in DETECTION_SIGMAS:
            try:
                aligned, _ = aa.register(
                    source,
                    reference,
                    detection_sigma=detection_sigma,
                )
                return aligned
            except (aa.MaxIterError, ValueError) as exc:
                last_error = exc
        try:
            transform, matched_count, rms = _translation_alignment(
                source,
                reference,
            )
        except ValueError as exc:
            raise ValueError(
                f"Astroalign n'a pas trouvé de transformation "
                f"({last_error}); l'alignement par translation a échoué : {exc}"
            ) from last_error
        print(
            f"[Alignement] Repli sur une translation validée par "
            f"{matched_count} étoiles (erreur {rms:.2f} px)."
        )
        aligned, _ = aa.apply_transform(transform, source, reference)
        return aligned
    if source.ndim != 3 or reference.ndim != 3:
        raise ValueError("Les images à aligner doivent avoir la même structure couleur.")
    source_luminance = np.nanmean(source, axis=0)
    reference_luminance = np.nanmean(reference, axis=0)
    last_error = None
    for detection_sigma in DETECTION_SIGMAS:
        try:
            transform, _ = aa.find_transform(
                source_luminance,
                reference_luminance,
                detection_sigma=detection_sigma,
            )
            break
        except (aa.MaxIterError, ValueError) as exc:
            last_error = exc
    else:
        raise last_error
    return np.stack(
        [
            aa.apply_transform(
                transform,
                source[index],
                reference[index],
            )[0]
            for index in range(source.shape[0])
        ],
        axis=0,
    )


def image_fwhm(data: np.ndarray) -> float:
    """Estime le FWHM médian des sources stellaires détectées dans une image."""
    finite_data = np.asarray(data, dtype=np.float32).copy()
    finite_data[~np.isfinite(finite_data)] = np.nanmedian(finite_data)
    sources = aa._find_sources(finite_data, detection_sigma=5, min_area=5)
    if len(sources) == 0:
        raise ValueError("Aucune source stellaire détectée pour mesurer le FWHM.")

    radius = 8
    fwhm_values = []
    for x, y in sources:
        center_x, center_y = round(x), round(y)
        if (
            center_x < radius
            or center_x >= finite_data.shape[1] - radius
            or center_y < radius
            or center_y >= finite_data.shape[0] - radius
        ):
            continue
        cutout = finite_data[
            center_y - radius:center_y + radius + 1,
            center_x - radius:center_x + radius + 1,
        ]
        background = np.median(
            np.concatenate((cutout[0], cutout[-1], cutout[1:-1, 0], cutout[1:-1, -1]))
        )
        signal = np.maximum(cutout - background, 0)
        total = signal.sum()
        if not np.isfinite(total) or total <= 0:
            continue
        yy, xx = np.indices(signal.shape, dtype=np.float32)
        centroid_x = np.sum(xx * signal) / total
        centroid_y = np.sum(yy * signal) / total
        sigma_x = np.sqrt(np.sum((xx - centroid_x) ** 2 * signal) / total)
        sigma_y = np.sqrt(np.sum((yy - centroid_y) ** 2 * signal) / total)
        fwhm = 2.355 * np.sqrt((sigma_x**2 + sigma_y**2) / 2)
        if np.isfinite(fwhm) and 0 < fwhm < radius * 2.355:
            fwhm_values.append(float(fwhm))

    if not fwhm_values:
        raise ValueError("Aucune source stellaire valide pour mesurer le FWHM.")
    return float(np.median(fwhm_values))


def best_fwhm_reference(group_files: list[Path]) -> Path:
    """Retourne l'image au FWHM médian le plus faible."""
    scores = []
    for path in group_files:
        data, _ = read_image(path)
        score = image_fwhm(data)
        scores.append((score, path))
        print(f"[Alignement] FWHM de {path.name} : {score:.2f} px")
    score, reference_path = min(scores, key=lambda item: (item[0], item[1].name))
    print(
        f"[Alignement] Référence choisie par FWHM : "
        f"{reference_path.name} ({score:.2f} px)."
    )
    return reference_path


def align_images(
    lights_dir: str | Path,
    reference_file: str | Path | None = None,
    output_dir: str | Path | None = None,
    workers: int | None = None,
) -> list[Path]:
    """Aligne chaque image FITS de ``lights_dir`` sur une image de référence.

    La référence est choisie par le plus petit FWHM médian, sauf si
    ``reference_file`` est fourni explicitement.
    Les fichiers alignés reçoivent le suffixe ``_aligned`` et l'header FITS
    original est conservé.
    """
    input_dir = Path(lights_dir)
    if not input_dir.is_dir():
        raise NotADirectoryError(f"Dossier lights introuvable : {input_dir}")

    files = fits_files(input_dir)
    if not files:
        print(
            "Aucun fichier FITS réduit (*_reduced*.fit ou *.fits) trouvé. "
            "Il faut réduire les données avant de les aligner."
        )
        return []

    if reference_file is not None:
        reference_path = Path(reference_file)
        if not reference_path.is_absolute():
            reference_path = input_dir / reference_path
        reference_path = reference_path.resolve()
        if reference_path not in {file.resolve() for file in files}:
            raise ValueError(
                f"Le fichier de référence doit être un FITS de {input_dir} : "
                f"{reference_path}"
            )

    destination_dir = Path(output_dir) if output_dir is not None else input_dir
    destination_dir.mkdir(parents=True, exist_ok=True)
    stale_outputs = [
        destination_dir / f"{source.stem}{ALIGNED_SUFFIX}{source.suffix}"
        for source in files
    ]
    removed_outputs = 0
    for output in stale_outputs:
        if output.exists():
            output.unlink()
            removed_outputs += 1
    if removed_outputs:
        print(
            f"[Alignement] {removed_outputs} ancien(s) fichier(s) aligné(s) "
            "supprimé(s) avant le traitement."
        )
    print(f"[Alignement] Dossier source : {input_dir}")
    print(f"[Alignement] Dossier de sortie : {destination_dir}")
    print(f"[Alignement] Fichiers détectés : {len(files)}")

    if reference_file is None:
        groups = {}
        for path in files:
            _, header = read_raw_image(path, get_header=1)
            groups.setdefault(image_group_key(header), []).append(path)
        reference_groups = [
            (best_fwhm_reference(group_files), group_files)
            for group_files in groups.values()
        ]
    else:
        _, reference_header = read_image(reference_path)
        reference_group = image_group_key(reference_header)
        group_files = [
            path for path in files
            if image_group_key(read_raw_image(path, get_header=1)[1]) == reference_group
        ]
        reference_groups = [(reference_path, group_files)]

    aligned_files: list[Path] = []
    total_files = sum(len(group_files) for _, group_files in reference_groups)
    print(
        f"Les calculs en cours : alignement astroalign de {total_files} image(s) "
        f"dans {len(reference_groups)} groupe(s)."
    )
    def align_group(group_reference, group_files):
        print(
            f"Référence d'alignement : {group_reference.name} "
            f"({len(group_files)} image(s))."
        )
        print(
            "[Alignement] La référence est chargée ; astroalign cherchera "
            "les étoiles communes dans chaque autre image."
        )
        reference_data, reference_header = read_image(group_reference)
        reference_data, _ = color_alignment_data(
            reference_data,
            reference_header,
        )

        def align_one(source_path):
            print(f"[Alignement] Lecture de {source_path.name}...")
            source_data, header = read_image(source_path)
            source_data, header = color_alignment_data(source_data, header)
            if source_path.resolve() == group_reference.resolve():
                aligned_data = source_data
                print(
                    f"[Alignement] {source_path.name} est la référence : "
                    "aucune transformation nécessaire."
                )
            else:
                try:
                    print(
                        f"[Alignement] Recherche de la transformation "
                        f"{source_path.name} -> {group_reference.name}..."
                    )
                    aligned_data = register_image(source_data, reference_data)
                    print(
                        f"[Alignement] Transformation trouvée pour "
                        f"{source_path.name}; reprojection terminée."
                    )
                except ValueError as exc:
                    raise ValueError(
                        f"Impossible d'aligner {source_path.name} sur "
                        f"{group_reference.name} : {exc}"
                    ) from exc

            destination = destination_dir / (
                f"{source_path.stem}{ALIGNED_SUFFIX}{source_path.suffix}"
            )
            header["ALIGNREF"] = group_reference.name
            for keyword in (
                "WCSAXES", "CTYPE1", "CTYPE2", "CRPIX1", "CRPIX2",
                "CRVAL1", "CRVAL2", "CDELT1", "CDELT2",
            ):
                header.remove(keyword, ignore_missing=True)
            write_fits_image(destination, aligned_data, header)
            print(
                f"[Alignement] Écriture de l'image alignée : "
                f"{destination.name}"
            )
            return destination

        with ThreadPoolExecutor(
            max_workers=processing_workers(workers)
        ) as executor:
            futures = [executor.submit(align_one, path) for path in group_files]
            return [future.result() for future in futures]

    for group_reference, group_files in reference_groups:
        group_outputs = align_group(group_reference, group_files)
        aligned_files.extend(group_outputs)
        for destination in group_outputs:
            print(f"Image alignée écrite : {destination.name}")

    print(f"Alignement terminé : {len(aligned_files)} image(s) produite(s).")
    return aligned_files


def align_images_basic(
    lights_dir: str | Path,
    output_dir: str | Path | None = None,
) -> list[Path]:
    """Aligne toutes les images sur le premier fichier avec ``astroalign.register``."""
    input_dir = Path(lights_dir)
    if not input_dir.is_dir():
        raise NotADirectoryError(f"Dossier lights introuvable : {input_dir}")

    files = fits_files(input_dir)
    if not files:
        print(
            "Aucun fichier FITS réduit (*_reduced*.fit ou *.fits) trouvé. "
            "Il faut réduire les données avant de les aligner."
        )
        return []

    return align_selected_images_basic(
        files,
        output_dir if output_dir is not None else input_dir,
        reference_file=files[0],
    )


def align_images_superposed(
    lights_dir: str | Path,
    output_dir: str | Path | None = None,
) -> list[Path]:
    """Conserve les images réduites et ajoute uniquement le suffixe d'alignement."""
    input_dir = Path(lights_dir)
    if not input_dir.is_dir():
        raise NotADirectoryError(f"Dossier lights introuvable : {input_dir}")

    files = fits_files(input_dir)
    if not files:
        print(
            "Aucun fichier FITS réduit (*_reduced*.fit ou *.fits) trouvé. "
            "Il faut réduire les données avant de les aligner."
        )
        return []

    destination_dir = Path(output_dir) if output_dir is not None else input_dir
    destination_dir.mkdir(parents=True, exist_ok=True)
    aligned_files = []
    for source_path in files:
        data, header = read_raw_image(source_path, get_header=1)
        destination = destination_dir / (
            f"{source_path.stem}{ALIGNED_SUFFIX}{source_path.suffix}"
        )
        header["ALIGNREF"] = "NONE"
        header["ALIGNMOD"] = "SUPERPOSED"
        write_fits_image(destination, data, header)
        print(
            f"[Alignement superposé] Fichier copié sans transformation : "
            f"{destination.name}"
        )
        aligned_files.append(destination)
    print(
        f"Alignement superposé terminé : {len(aligned_files)} image(s) produite(s)."
    )
    return aligned_files


def align_selected_images(
    files: list[str | Path],
    output_dir: str | Path,
    reference_file: str | Path | None = None,
) -> list[Path]:
    """Aligne une sélection d'images 2D sur une référence commune."""
    input_files = [Path(file) for file in files]
    if not input_files:
        raise ValueError("Aucun fichier FITS à aligner.")
    if any(not file.is_file() for file in input_files):
        missing = next(file for file in input_files if not file.is_file())
        raise FileNotFoundError(f"Fichier FITS introuvable : {missing}")

    reference_path = (
        Path(reference_file)
        if reference_file is not None
        else best_fwhm_reference(input_files)
    )
    if reference_path.resolve() not in {file.resolve() for file in input_files}:
        raise ValueError("La référence doit faire partie des fichiers à aligner.")

    reference_data, reference_header = read_image(reference_path)
    reference_data, _ = color_alignment_data(reference_data, reference_header)
    print(
        f"[Alignement] Référence : {reference_path.name} "
        f"(dimensions : {reference_data.shape})."
    )
    print(
        f"[Alignement] {len(input_files)} fichier(s) vont être traité(s) "
        "séquentiellement."
    )
    destination_dir = Path(output_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    aligned_files = []
    for source_path in input_files:
        print(f"[Alignement] Lecture de {source_path.name}...")
        source_data, header = read_image(source_path)
        source_data, header = color_alignment_data(source_data, header)
        if source_path.resolve() == reference_path.resolve():
            aligned_data = source_data
            print(
                f"[Alignement] {source_path.name} est la référence : "
                "copie sans transformation."
            )
        else:
            try:
                print(
                    f"[Alignement] Astroalign recherche les étoiles communes "
                    f"pour {source_path.name} -> {reference_path.name}..."
                )
                aligned_data = register_image(source_data, reference_data)
                print(
                    f"[Alignement] Astroalign a terminé la reprojection de "
                    f"{source_path.name}."
                )
            except ValueError as exc:
                raise ValueError(
                    f"Impossible d'aligner {source_path.name} sur "
                    f"{reference_path.name} : {exc}"
                ) from exc
        destination = destination_dir / (
            f"{source_path.stem}{ALIGNED_SUFFIX}{source_path.suffix}"
        )
        header["ALIGNREF"] = reference_path.name
        for keyword in (
            "WCSAXES", "CTYPE1", "CTYPE2", "CRPIX1", "CRPIX2",
            "CRVAL1", "CRVAL2", "CDELT1", "CDELT2",
        ):
            header.remove(keyword, ignore_missing=True)
        write_fits_image(destination, aligned_data, header)
        print(f"[Alignement] Fichier écrit : {destination.name}")
        aligned_files.append(destination)
    print(f"Alignement terminé : {len(aligned_files)} image(s) produite(s).")
    return aligned_files


def align_selected_images_basic(
    files: list[str | Path],
    output_dir: str | Path,
    reference_file: str | Path,
) -> list[Path]:
    """Aligne des images 2D avec l'ancienne méthode directe d'Astroalign."""
    input_files = [Path(file) for file in files]
    if not input_files:
        raise ValueError("Aucun fichier FITS à aligner.")
    if any(not file.is_file() for file in input_files):
        missing = next(file for file in input_files if not file.is_file())
        raise FileNotFoundError(f"Fichier FITS introuvable : {missing}")

    reference_path = Path(reference_file)
    if reference_path.resolve() not in {file.resolve() for file in input_files}:
        raise ValueError("La référence doit faire partie des fichiers à aligner.")
    reference_data, reference_header = read_image(reference_path)
    if reference_data.ndim != 2:
        raise ValueError("L'ancienne méthode nécessite des images FITS 2D.")

    destination_dir = Path(output_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    aligned_files: list[Path] = []
    print(
        f"[Alignement basique] Référence : {reference_path.name} "
        f"(dimensions : {reference_data.shape})."
    )
    for source_path in input_files:
        source_data, header = read_image(source_path)
        if source_path.resolve() == reference_path.resolve():
            aligned_data = source_data
        else:
            print(
                f"[Alignement basique] Astroalign register : "
                f"{source_path.name} -> {reference_path.name}..."
            )
            aligned_data = register_image(source_data, reference_data)

        destination = destination_dir / (
            f"{source_path.stem}{ALIGNED_SUFFIX}{source_path.suffix}"
        )
        header["ALIGNREF"] = reference_path.name
        write_fits_image(destination, aligned_data, header)
        print(f"[Alignement basique] Fichier écrit : {destination.name}")
        aligned_files.append(destination)

    print(
        f"Alignement basique terminé : {len(aligned_files)} image(s) produite(s)."
    )
    return aligned_files


def main() -> None:
    lights_dir = tk_window_folder_selection()
    aligned_files = align_images(lights_dir)
    if aligned_files:
        print(f"{len(aligned_files)} image(s) alignée(s) dans {lights_dir}")
