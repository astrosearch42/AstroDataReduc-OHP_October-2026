from pathlib import Path

import numpy as np
from astropy.io import fits


DATA_DIR = Path(r"") # Chemin vers le dossier contenant les sous-dossiers "bias", "darks", "flats" et "masters"
OFFSET_DIR = DATA_DIR / "bias"
DARK_DIR = DATA_DIR / "darks"
FLAT_DIR = DATA_DIR / "flat"
MASTER_DIR = DATA_DIR / "masters"
FILTER_KEYWORD = "FILTER"

FITS_SUFFIXES = (".fit", ".fits")
DEFAULT_MASTER_BIAS = object()

FLTRNM_OHP = {
    "R": "R",
    "V": "V",
    "B": "B",
    "B Baader": "B",
    "Rouge": "R",
    "Vert": "V",
    "Bleu": "B",
    "CH4": "CH4",
    "R Cousin": "R",
    "R Cousins": "R",
    "V Cousin": "V",
    "V Cousins": "V",
    "B Cousin": "B",
    "B Cousins": "B",
    "Ha Baader": "Ha",
    "Halpha": "Ha",
    "I Baader": "I",
    "OIII Baader": "O3",
    "R Baader": "R",
    "V Baader": "V",
    "SDSS g": "G",
    "SDSS i": "I",
    "SDSS r": "R",
    "SDSS z": "Z",
    "Sans Filtre": "None",
}


def iter_fits_files(directory):
    """Liste les fichiers FITS directement dans un dossier."""
    directory = Path(directory)
    return sorted(
        path
        for path in directory.iterdir()
        if path.is_file() and path.suffix.lower() in FITS_SUFFIXES
    )


def iter_fits_files_recursive(directory):
    """Liste les fichiers FITS d'un dossier et de ses sous-dossiers."""
    directory = Path(directory)
    return sorted(
        path
        for path in directory.rglob("*")
        if path.is_file() and path.suffix.lower() in FITS_SUFFIXES
    )


def fits_path(directory, stem):
    """Retrouve un master FITS par nom, y compris si son nom a un suffixe."""
    directory = Path(directory)
    for suffix in reversed(FITS_SUFFIXES):
        candidate = directory / f"{stem}{suffix}"
        if candidate.exists():
            return candidate
    matches = sorted(
        candidate
        for candidate in directory.glob(f"{stem}_*")
        if candidate.is_file() and candidate.suffix.lower() in FITS_SUFFIXES
    )
    return matches[0] if matches else directory / f"{stem}.fits"


def exposure_token(header):
    """Formate la durée d'exposition pour l'utiliser dans un nom de fichier."""
    value = header.get("TM-EXPOS", header.get("EXPTIME"))
    if value is None or str(value).strip() == "":
        return "0s"
    try:
        number = float(value)
    except (TypeError, ValueError):
        token = str(value).strip()
    else:
        token = str(int(number)) if number.is_integer() else f"{number:g}"
    safe_token = "".join(
        character if character.isalnum() or character in ".-" else "_"
        for character in token
    )
    return f"{safe_token}s"


def filter_name_from_header(header, filter_keyword):
    """Retourne le nom OHP du filtre défini dans l'en-tête FITS."""
    raw_filter = header.get(filter_keyword)
    if raw_filter is None or not str(raw_filter).strip():
        return None
    filter_name = str(raw_filter).strip()
    try:
        return FLTRNM_OHP[filter_name]
    except KeyError as exc:
        raise ValueError(f"Nom de filtre OHP inconnu : {filter_name!r}") from exc


def read_raw_image(fits_file, get_header=False):
    """Lit l'image primaire FITS et, sur demande, une copie de son en-tête."""
    with fits.open(fits_file) as hdulist:
        data = hdulist[0].data
        header = hdulist[0].header.copy()
        if data is None:
            raise ValueError(
                f"Le fichier FITS ne contient aucune image primaire : {fits_file}"
            )
        data = data.copy()
    return (data, header) if get_header else data


def write_fits_image(target_file, image, header):
    """Écrit l'image et son en-tête FITS en remplaçant le fichier existant."""
    target_path = Path(target_file)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fits.PrimaryHDU(data=image, header=header).writeto(
        target_path, overwrite=True
    )


def make_master_offset(offset_dir=OFFSET_DIR, output_dir=MASTER_DIR):
    files = iter_fits_files(offset_dir)
    # Charge tous les offsets et calcule le master bias.
    nfiles=len(files)
    if not files:
        raise FileNotFoundError(
            f"Aucun fichier d'offset trouvé dans le dossier indiqué : {offset_dir}"
        )
    data, header_ori = read_raw_image(files[0], get_header=1)
    if data.ndim != 2:
        raise ValueError("Les images d'offset doivent être en deux dimensions")
    datastore = np.empty((nfiles, *data.shape), dtype=np.float32)
    for i, file in enumerate(files):
        current = np.asarray(read_raw_image(file), dtype=np.float32)
        if current.shape != data.shape:
            raise ValueError(f"Les images d'offset ont des dimensions incompatibles : {file}")
        datastore[i] = current
        print(f"Bias en cours : {i + 1}/{nfiles}")
    result = np.median(datastore, axis=0)
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    header = header_ori
    header['OBJECT'] = 'MASTER_BIAS'
    exposure = exposure_token(header_ori)
    master_bias_file = Path(output_dir) / f"master_bias_{exposure}.fits"
    for keyword in ('FILTER', 'TM-EXPOS', 'EXPTIME'):
        header.remove(keyword, ignore_missing=True)
    header['CALIBRAT'] = 'BIAS'
    header['COMBINE'] = 'MEDIAN'
    header['NCOMBINE'] = nfiles
    write_fits_image(master_bias_file, result.astype(np.float32), header)
    print(f'Master bias créé et enregistré dans {master_bias_file}')
    return str(master_bias_file)

def make_master_flat(
    flat_dir=FLAT_DIR,
    master_bias_file=DEFAULT_MASTER_BIAS,
    output_dir=MASTER_DIR,
    filter_keyword="FLTRNM",
):
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    if master_bias_file is DEFAULT_MASTER_BIAS:
        master_bias_file = fits_path(output_dir, "master_bias")
    master_bias = None
    if master_bias_file is not None and Path(master_bias_file).exists():
        master_bias = read_raw_image(master_bias_file)
    master_flat_files = []

    flat_dir = Path(flat_dir)
    files = iter_fits_files_recursive(flat_dir)
    files = [file for file in files if not Path(file).stem.endswith("_norm")]
    files_by_filter = {}
    filter_keyword = filter_keyword.strip()
    if not filter_keyword:
        raise ValueError("La clé FITS du filtre ne peut pas être vide.")
    for file in files:
        _, header = read_raw_image(file, get_header=1)
        filter_name = filter_name_from_header(header, filter_keyword)
        files_by_filter.setdefault(filter_name, []).append(file)

    if not files_by_filter:
        raise FileNotFoundError(f"Aucun flat brut trouvé dans {flat_dir}")

    for filter_name, filter_files in sorted(
        files_by_filter.items(), key=lambda item: item[0] or ""
    ):
        nfiles = len(filter_files)
        data, header_ori = read_raw_image(filter_files[0], get_header=1)
        if master_bias is not None and data.shape != master_bias.shape:
            raise ValueError(f"Les dimensions du flat et du bias diffèrent pour le filtre {filter_name or 'inconnu'}")
        calculation_dtype = np.result_type(data.dtype, np.float32)
        normalized = np.full((nfiles, *data.shape), np.nan, dtype=calculation_dtype)
        for i, file in enumerate(filter_files):
            current = np.asarray(read_raw_image(file), dtype=calculation_dtype)
            if current.shape != data.shape:
                raise ValueError(f"Les images flat ont des dimensions incompatibles : {file}")
            current[current >= 65535] = np.nan
            if master_bias is not None:
                current -= master_bias
            current[current <= 0] = np.nan
            level = np.nanmedian(current)
            if not np.isfinite(level) or level <= 0:
                raise ValueError(
                    f"Le flat ne contient aucun signal valide"
                    f"{' après soustraction du bias' if master_bias is not None else ''} : {file}"
                )
            normalized[i] = current / level
            print(
                f"Flat {filter_name or 'général'} en cours : "
                f"{i + 1}/{nfiles}"
            )
        result = np.nanmedian(normalized, axis=0)
        result /= np.nanmedian(result)
        exposure = exposure_token(header_ori)
        master_stem = "master_flat" if filter_name is None else f"master_flat_{filter_name}"
        master_stem = f"{master_stem}_{exposure}"
        master_flat_file = Path(output_dir) / f"{master_stem}.fits"
        header=header_ori
        header['OBJECT']='MASTER_FLAT'
        if filter_name is None:
            header.remove(filter_keyword, ignore_missing=True)
        else:
            header["FLTRCAL"] = filter_name
        header['CALIBRAT'] = 'FLAT'
        header['COMBINE'] = 'MEDIAN'
        header['NCOMBINE'] = nfiles
        write_fits_image(master_flat_file, result.astype(np.float32), header)
        master_flat_files.append(str(master_flat_file))
        print(f'Master flat créé et enregistré dans {master_flat_file}')
    return master_flat_files


def make_master_dark(dark_dir, output_dir=MASTER_DIR):
    """Crée un master dark médian par durée d'exposition."""
    files = iter_fits_files_recursive(dark_dir)
    if not files:
        raise FileNotFoundError(f"Aucune image dark trouvée dans {dark_dir}")

    files_by_exposure = {}
    headers_by_exposure = {}
    for file in files:
        _, header = read_raw_image(file, get_header=1)
        exposure = exposure_token(header)
        files_by_exposure.setdefault(exposure, []).append(file)
        headers_by_exposure.setdefault(exposure, header)

    Path(output_dir).mkdir(parents=True, exist_ok=True)
    outputs = []
    for exposure, exposure_files in sorted(files_by_exposure.items()):
        first = read_raw_image(exposure_files[0])
        if first.ndim != 2:
            raise ValueError("Les images dark doivent être en deux dimensions")
        stack = np.empty((len(exposure_files), *first.shape), dtype=np.float32)
        for index, file in enumerate(exposure_files):
            data = np.asarray(read_raw_image(file), dtype=np.float32)
            if data.shape != first.shape:
                raise ValueError(
                    f"Les images dark ont des dimensions incompatibles : {file}"
                )
            stack[index] = data
            print(
                f"Dark {exposure} en cours : "
                f"{index + 1}/{len(exposure_files)}"
            )
        result = np.median(stack, axis=0)
        output = Path(output_dir) / f"master_dark_{exposure}.fits"
        header = headers_by_exposure[exposure]
        header["OBJECT"] = "MASTER_DARK"
        header["CALIBRAT"] = "BIAS+DARK"
        header["COMBINE"] = "MEDIAN"
        header["NCOMBINE"] = len(exposure_files)
        write_fits_image(output, result.astype(np.float32), header)
        outputs.append(output)
        print(f"Master dark créé et enregistré dans {output}")
    return outputs


def main():
    """Crée les masters bias, dark et flat dans l'ordre requis."""
    master_bias_file = make_master_offset()
    make_master_dark(DARK_DIR)
    make_master_flat(
        master_bias_file=master_bias_file,
        filter_keyword=FILTER_KEYWORD,
    )


if __name__ == "__main__":
    main()

