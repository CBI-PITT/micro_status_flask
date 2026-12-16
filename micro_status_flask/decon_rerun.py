"""Helpers for re-running MesoSPIM deconvolution on a dataset copy."""

import os
from datetime import datetime
from pathlib import Path

import settings
from mosaic import MosaicError, dataset_copy_roots, list_acquisitions


DECON_SOURCE_COPIES = {
    'faststore_decon': 'faststore_raw',
    'hive_decon': 'hive_raw',
}


def decon_source_copy(copy):
    return DECON_SOURCE_COPIES.get(copy)


def raw_copy_available(raw_root):
    if raw_root is None or not raw_root.is_dir():
        return False
    if list_acquisitions(raw_root):
        return True
    return any(path.is_file() for path in raw_root.glob('*.btf'))


def decon_rerun_roots(dataset, copy):
    raw_key = decon_source_copy(copy)
    if raw_key is None:
        raise MosaicError('Unknown decon copy.')
    roots = dataset_copy_roots(dataset)
    raw_root = roots.get(raw_key)
    if not raw_copy_available(raw_root):
        raise MosaicError(
            'The corresponding raw copy is not available, so decon cannot be rerun.')
    decon_root = roots.get(copy) or (raw_root / 'decon')
    if decon_root.is_symlink() or not decon_root.resolve().is_relative_to(raw_root):
        raise MosaicError('Invalid decon copy path.')
    return raw_root, decon_root


def rerun_decon_command(raw_root):
    launcher = os.path.join(os.path.dirname(__file__), 'decon_rerun_job.py')
    return [
        settings.MESOSPIM_PROCESSING_UV,
        'run',
        '--project',
        settings.MESOSPIM_PROCESSING_PROJECT,
        'python',
        '-u',
        launcher,
        str(raw_root),
    ]


def _backup_directory(decon_root):
    stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
    base = decon_root / f'_rerun_backup_{stamp}'
    candidate = base
    suffix = 2
    while os.path.lexists(candidate):
        candidate = decon_root / f'_rerun_backup_{stamp}_{suffix}'
        suffix += 1
    return candidate


def move_invalid_decon_aside(decon_root):
    """Rename current decon contents into a timestamped backup directory."""
    decon_root = Path(decon_root)
    if not decon_root.is_dir():
        return None
    if decon_root.is_symlink():
        raise MosaicError('Invalid decon copy path.')
    entries = [entry for entry in decon_root.iterdir()
               if not entry.name.startswith('_rerun_backup_')]
    if not entries:
        return None

    backup_dir = _backup_directory(decon_root)
    backup_dir.mkdir()
    moved = []
    try:
        for entry in entries:
            destination = backup_dir / entry.name
            os.rename(entry, destination)
            moved.append((entry, destination))
    except OSError:
        for original, destination in reversed(moved):
            if os.path.lexists(destination) and not os.path.lexists(original):
                os.rename(destination, original)
        try:
            backup_dir.rmdir()
        except OSError:
            pass
        raise
    return {'decon_root': decon_root, 'backup_dir': backup_dir, 'moved': moved}


def rollback_decon_backup(backup):
    if not backup:
        return
    for original, destination in reversed(backup['moved']):
        if os.path.lexists(destination) and not os.path.lexists(original):
            os.rename(destination, original)
    try:
        backup['backup_dir'].rmdir()
    except OSError:
        pass
