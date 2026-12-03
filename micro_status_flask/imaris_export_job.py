"""Preload PyImarisWriter before NumPy and Zarr for a SLURM export job."""

import ctypes
import os
import sys
from pathlib import Path


def main():
    site_packages = os.environ.get('MESOSPIM_PYIW_SITE_PACKAGES')
    if not site_packages:
        raise RuntimeError('MESOSPIM_PYIW_SITE_PACKAGES is required for Imaris export')
    library = Path(site_packages) / 'PyImarisWriter' / 'libbpImarisWriter96.so'
    if not library.is_file():
        raise FileNotFoundError(f'PyImarisWriter library not found: {library}')
    ctypes.CDLL(str(library))
    # Append so the selected interpreter keeps its own Zarr/NumPy versions.
    sys.path.append(site_packages)

    from virtual_mesospim.export_ims import main as export_main

    export_main()


if __name__ == '__main__':
    main()
