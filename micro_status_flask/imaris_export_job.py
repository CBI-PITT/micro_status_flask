"""Preload PyImarisWriter before NumPy and Zarr for a SLURM export job."""

import argparse
import ctypes
from dataclasses import replace
import math
import os
import sys
from pathlib import Path


def selected_indices(value, count, label, allow_empty=False):
    if not value and allow_empty:
        return []
    try:
        indices = [int(part) for part in value.split(',')]
    except ValueError as exc:
        raise ValueError(f'Invalid {label} indices.') from exc
    if (not indices or len(set(indices)) != len(indices)
            or any(not 0 <= index < count for index in indices)):
        raise ValueError(f'Invalid {label} indices.')
    return indices


def align_mosaic_levels(mosaics, level_index):
    """Pad selected channels onto one grid without changing their tile positions.

    VirtualMosaic normalizes each channel to its own minimum tile origin. A
    channel-specific registration can therefore give channels different shapes
    or make equal-sized arrays start at different physical coordinates. Rebase
    only the exported level onto the union of their original coordinates.
    """
    if not mosaics:
        raise ValueError('At least one channel is required for Imaris export.')
    if level_index < 0 or any(level_index >= len(mosaic.levels) for mosaic in mosaics):
        raise ValueError(f'Resolution level {level_index} is unavailable for a selected channel.')
    if len(mosaics) == 1:
        return

    reference = mosaics[0]
    first_level = reference.levels[level_index]
    for mosaic in mosaics[1:]:
        other = mosaic.levels[level_index]
        if (mosaic.dtype != reference.dtype
                or any(not math.isclose(a, b, rel_tol=1e-7, abs_tol=1e-9)
                       for a, b in zip(other.scale[-3:], first_level.scale[-3:]))):
            raise ValueError('Selected channels must have matching pixel types and voxel scales.')
        if mosaic.config.chunk_shape_zyx != reference.config.chunk_shape_zyx:
            raise ValueError('Selected channels must have matching output chunk shapes.')

    levels = [mosaic.levels[level_index] for mosaic in mosaics]
    minimum = tuple(min(lev.min_raw_zyx[axis] for lev in levels) for axis in range(3))
    maximum = tuple(max(lev.min_raw_zyx[axis] + lev.shape[-3 + axis]
                        for lev in levels) for axis in range(3))
    shape_zyx = tuple(maximum[axis] - minimum[axis] for axis in range(3))
    chunks_zyx = tuple(min(reference.config.chunk_shape_zyx[axis], shape_zyx[axis])
                       for axis in range(3))

    for mosaic, lev in zip(mosaics, levels):
        offset = tuple(lev.min_raw_zyx[axis] - minimum[axis] for axis in range(3))
        origins = tuple(tuple(origin[axis] + offset[axis] for axis in range(3))
                        for origin in lev.origins_zyx)
        mosaic.levels[level_index] = replace(
            lev, min_raw_zyx=minimum, origins_zyx=origins,
            shape=lev.shape[:-3] + shape_zyx,
            chunk_shape=lev.chunk_shape[:-3] + chunks_zyx)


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

    if '--channel-indices' not in sys.argv and '--zero-tile-indices' not in sys.argv:
        export_main()
        return

    # The selections are job-specific. Keep the shared mosaic.json and gain.json
    # unchanged so Neuroglancer and other exports still use the original tiles.
    parser = argparse.ArgumentParser(description='Export selected MesoSPIM tiles to Imaris')
    parser.add_argument('manifest', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--level', type=int, default=0)
    parser.add_argument('--channel-indices', required=True)
    parser.add_argument('--zero-tile-indices', default='')
    parser.add_argument('--reader-threads', type=int, default=16)
    parser.add_argument('--writer-threads', type=int, default=16)
    parser.add_argument('--max-prefetched-blocks', type=int, default=32)
    parser.add_argument('--source-cache-gib', type=float, default=4.0)
    args = parser.parse_args()

    import numpy as np
    from virtual_mesospim import VirtualMosaic
    from virtual_mesospim.config import load_mosaic_configs
    from virtual_mesospim.export_ims import export_mosaics_to_ims

    configs = load_mosaic_configs(args.manifest)
    channels = selected_indices(args.channel_indices, len(configs), 'channel')
    zero_tiles = selected_indices(args.zero_tile_indices, len(configs[channels[0]].tiles),
                                  'zero tile', allow_empty=True)

    class ZeroedMosaic(VirtualMosaic):
        """Replace selected source reads with zero arrays before compositing."""

        def compose_chunk(self, level_index, coords, *, read_patch=None):
            excluded = {id(self.levels[level_index].sources[index]) for index in zero_tiles}

            def read_or_zero(source, slices):
                if id(source) in excluded:
                    shape = tuple(part.stop - part.start for part in slices)
                    return np.zeros(shape, dtype=source.dtype)
                return read_patch(source, slices) if read_patch else source[slices]

            return super().compose_chunk(level_index, coords, read_patch=read_or_zero)

    mosaics = [ZeroedMosaic(configs[index]) if zero_tiles else VirtualMosaic(configs[index])
               for index in channels]
    align_mosaic_levels(mosaics, args.level)
    export_mosaics_to_ims(
        mosaics, args.output, level=args.level,
        reader_threads=args.reader_threads, writer_threads=args.writer_threads,
        max_prefetched_blocks=args.max_prefetched_blocks, source_cache_gib=args.source_cache_gib)


if __name__ == '__main__':
    main()
