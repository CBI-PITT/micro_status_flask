"""Discover and restore MesoSPIM decon acquisitions from FastStore trash."""

import os
from pathlib import Path

import settings
from mosaic import MosaicError, dataset_copy_roots


def trashed_decon_directory(dataset):
    fast = dataset_copy_roots(dataset).get('faststore_raw')
    if fast is None or (dataset.modality or '').lower() != 'mesospim':
        return None
    relative = fast.relative_to(Path(settings.FASTSTORE_ACQUISITION_FOLDER).resolve())
    return Path(settings.DECON_TRASH_LOCATION).resolve() / relative / 'decon'


def list_trashed_decon(dataset):
    folder = trashed_decon_directory(dataset)
    if folder is None or not folder.is_dir():
        return []
    trash_root = Path(settings.DECON_TRASH_LOCATION).resolve()
    if folder.resolve() != folder or not folder.resolve().is_relative_to(trash_root):
        return []
    return sorted(path.name for path in folder.iterdir()
                  if path.name.endswith('.ome.zarr') and path.is_dir()
                  and not path.is_symlink() and path.resolve().is_relative_to(trash_root))


def restore_decon(dataset, acquisition):
    """Rename one acquisition back within FastStore, without replacing a copy."""
    if not dataset.moved or dataset.moving:
        raise MosaicError('Wait for the dataset move to Hive to complete before restoring decon.')
    if (not acquisition or Path(acquisition).name != acquisition
            or acquisition not in list_trashed_decon(dataset)):
        raise MosaicError('This decon acquisition is no longer in FastStore trash.')

    fast = dataset_copy_roots(dataset)['faststore_raw']
    decon = fast / 'decon'
    fast_base = Path(settings.FASTSTORE_ACQUISITION_FOLDER).resolve()
    if not decon.resolve().is_relative_to(fast_base):
        raise MosaicError('Invalid FastStore restore destination.')
    destination = decon / acquisition
    if os.path.lexists(destination):
        raise MosaicError(f'Decon acquisition already exists at {destination}.')

    source = trashed_decon_directory(dataset) / acquisition
    trash_base = Path(settings.DECON_TRASH_LOCATION).resolve()
    if (source.is_symlink() or not source.is_dir()
            or not source.resolve().is_relative_to(trash_base)):
        raise MosaicError('This decon acquisition is no longer in FastStore trash.')
    decon.mkdir(parents=True, exist_ok=True)
    if not decon.resolve().is_relative_to(fast_base):
        raise MosaicError('Invalid FastStore restore destination.')
    if os.stat(source).st_dev != os.stat(decon).st_dev:
        raise MosaicError('Trash and destination are on different filesystems; restore was not started.')
    if os.path.lexists(destination):
        raise MosaicError(f'Decon acquisition already exists at {destination}.')
    os.rename(source, destination)
    return destination
