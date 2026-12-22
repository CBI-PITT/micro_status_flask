"""Read-only MesoSPIM tile discovery and on-demand 2-D image rendering.

The only disk writes in this module are explicitly requested mosaic.json and
gain.json saves. All paths used for image requests come from the dataset
directory, never a URL.
"""

import json
import math
import os
import re
import struct
import tempfile
import time
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from statistics import median
from threading import BoundedSemaphore, Lock

import settings

TILE_SIZE = 512
TILE_NAME = re.compile(r"(?:^|_)Tile(\d+)(?:_|\.)", re.IGNORECASE)
CHANNEL_NAME = re.compile(r"(?:^|_)Ch([A-Za-z0-9]+)(?:_|\.)", re.IGNORECASE)
PREVIEW_DECODE_LIMIT = 32 * 1024 ** 2
IMAGE_READS = BoundedSemaphore(2)
HEAVY_IMAGE_READS = BoundedSemaphore(1)
_pending_planes = {}
_pending_planes_lock = Lock()
GAIN_MIN = 0.01
GAIN_MAX = 100.0
PROFILE_POINTS = 5
PROFILE_SAMPLES = 513
PROFILE_OFFSET_LIMIT = 3.4028234663852886e38  # Largest finite float32.
_gain_write_lock = Lock()


class MosaicError(ValueError):
    """A dataset cannot be used as a MesoSPIM tile mosaic."""


def dataset_copy_roots(dataset):
    """The four fixed locations a dataset can occupy; never accept a client path."""
    fast_base = Path(settings.FASTSTORE_ACQUISITION_FOLDER).resolve()
    hive_base = Path(settings.HIVE_ACQUISITION_FOLDER).resolve()
    fast = Path(dataset.path_on_fast_store or '')
    hive = Path(dataset.path_on_hive or '')
    roots = {}
    if (fast.is_absolute() and fast.resolve() != fast_base
            and fast.resolve().is_relative_to(fast_base)):
        roots['faststore_raw'] = fast.resolve()
        roots['faststore_decon'] = fast.resolve() / 'decon'
        if not hive.is_absolute():
            hive = hive_base / fast.resolve().relative_to(fast_base)
    if (hive.is_absolute() and hive.resolve() != hive_base
            and hive.resolve().is_relative_to(hive_base)):
        roots['hive_raw'] = hive.resolve()
        roots['hive_decon'] = hive.resolve() / 'decon'
    return roots


def dataset_directory(dataset, copy=None):
    if copy is not None:
        roots = dataset_copy_roots(dataset)
        if copy not in roots:
            raise MosaicError('Unknown or invalid dataset copy.')
        path = roots[copy]
        base = Path(settings.FASTSTORE_ACQUISITION_FOLDER if copy.startswith('faststore_')
                    else settings.HIVE_ACQUISITION_FOLDER).resolve()
        if path.is_dir() and path.resolve().is_relative_to(base):
            return path.resolve()
        raise MosaicError('The selected dataset copy is no longer accessible.')

    paths = (dataset.path_on_hive, dataset.path_on_fast_store) if dataset.moved else (
        dataset.path_on_fast_store, dataset.path_on_hive
    )
    # Some older records retain only the original FastStore path after a move.
    fast_path = dataset.path_on_fast_store or ''
    if fast_path.startswith(settings.FASTSTORE_ACQUISITION_FOLDER):
        inferred_hive = fast_path.replace(settings.FASTSTORE_ACQUISITION_FOLDER,
                                          settings.HIVE_ACQUISITION_FOLDER, 1)
        paths += (inferred_hive,)
    for path in paths:
        if path and Path(path).is_absolute() and Path(path).is_dir():
            return Path(path).resolve()
    raise MosaicError("Neither the FastStore nor the Hive dataset folder is accessible.")


def _is_tile_store(path):
    """Zarr v2 (.zgroup + .zattrs) or Zarr v3 (zarr.json) tile store marker."""
    return ((path / '.zgroup').is_file() and (path / '.zattrs').is_file()
            or (path / 'zarr.json').is_file())


def _tile_paths(folder):
    return [path for path in folder.iterdir() if path.is_dir()
            and path.name.endswith('.ome.zarr') and TILE_NAME.search(path.name)
            and _is_tile_store(path)]


def list_acquisitions(root):
    """Look in the dataset directory and one nested acquisition directory."""
    root = Path(root)
    candidates = [root] if root.name.endswith('.ome.zarr') else []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        if child.name.endswith('.ome.zarr'):
            candidates.append(child)
        elif (child.name not in ('decon', 'bigstitcher', 'logs_mesospim_utils')
              and not child.name.startswith('_rerun_backup_')):
            candidates.extend(path for path in child.iterdir()
                              if path.is_dir() and path.name.endswith('.ome.zarr'))
    return sorted((path for path in candidates if _tile_paths(path)),
                  key=lambda path: str(path.relative_to(root)))


def _round(value):
    return int(math.copysign(math.floor(abs(value) + 0.5), value))


def _small_xy_read(array, zarr_format, dtype):
    """Check the decoded size of all storage chunks touched by a full XY plane."""
    if zarr_format == 2:
        chunks = array.get('chunks')
    else:
        grid = array.get('chunk_grid')
        if not isinstance(grid, dict) or grid.get('name') != 'regular':
            return False
        # For sharded arrays the grid describes whole shards. Count them at
        # their full decoded size so they cannot be mistaken for small reads.
        configuration = grid.get('configuration')
        chunks = configuration.get('chunk_shape') if isinstance(configuration, dict) else None
    shape = array['shape']
    if (not isinstance(chunks, list) or len(chunks) != len(shape)
            or any(type(size) is not int or size < 1 for size in chunks)):
        return False
    rows = (shape[-2] + chunks[-2] - 1) // chunks[-2]
    cols = (shape[-1] + chunks[-1] - 1) // chunks[-1]
    return rows * cols * math.prod(chunks) * dtype.itemsize <= PREVIEW_DECODE_LIMIT


def _metadata(path):
    import numpy as np

    try:
        if (path / '.zattrs').is_file():
            attrs = json.loads((path / '.zattrs').read_text(encoding='utf-8'))
            multiscales = attrs['multiscales']
            if len(multiscales) != 1 or multiscales[0].get('version') != '0.4':
                raise MosaicError(f'{path.name}: expected one OME-Zarr 0.4 multiscale image')
            zarr_format, dtype_key = 2, 'dtype'
        else:
            store = json.loads((path / 'zarr.json').read_text(encoding='utf-8'))
            if store.get('zarr_format') != 3:
                raise MosaicError(f'{path.name}: unsupported tile store metadata')
            attrs = store.get('attributes', {}).get('ome')
            if not isinstance(attrs, dict) or attrs.get('version') != '0.5':
                raise MosaicError(f'{path.name}: expected OME-Zarr 0.5 group metadata')
            multiscales = attrs['multiscales']
            if len(multiscales) != 1 or multiscales[0].get('version', '0.5') != '0.5':
                raise MosaicError(f'{path.name}: expected one OME-Zarr 0.5 multiscale image')
            zarr_format, dtype_key = 3, 'data_type'
        ms = multiscales[0]
        axes = [axis['name'] if isinstance(axis, dict) else axis for axis in ms['axes']]
        if axes[-3:] != ['z', 'y', 'x'] or axes[:-3] not in (
            [], ['c'], ['t'], ['t', 'c']
        ):
            raise MosaicError(f'{path.name}: unsupported axes {axes}')
        levels = []
        dtype = None
        for level in ms['datasets']:
            name = level['path']
            if not re.fullmatch(r'\d+', name):
                raise MosaicError(f'{path.name}: invalid pyramid level path')
            array_file = '.zarray' if zarr_format == 2 else 'zarr.json'
            array = json.loads((path / name / array_file).read_text(encoding='utf-8'))
            if array.get('zarr_format') != zarr_format:
                raise MosaicError(f'{path.name}: expected Zarr v{zarr_format} tile arrays')
            level_dtype = np.dtype(array[dtype_key])
            if dtype is not None and dtype != level_dtype:
                raise MosaicError(f'{path.name}: pyramid levels have different pixel types')
            dtype = level_dtype
            transforms = level['coordinateTransformations']
            scale = next(item['scale'] for item in transforms if item['type'] == 'scale')
            translation = next((item['translation'] for item in transforms
                                if item['type'] == 'translation'), None)
            if translation is None or len(scale) != len(axes) or len(translation) != len(axes):
                raise MosaicError(f'{path.name}: missing stage translation or voxel scale')
            if any(not math.isfinite(float(v)) or float(v) <= 0 for v in scale):
                raise MosaicError(f'{path.name}: invalid voxel scale')
            if any(not math.isfinite(float(v)) for v in translation):
                raise MosaicError(f'{path.name}: invalid stage translation')
            shape = array['shape']
            if len(shape) != len(axes) or any(type(size) is not int or size < 1 for size in shape):
                raise MosaicError(f'{path.name}: invalid pyramid shape')
            levels.append({'path': name, 'shape': shape,
                           'preview_read': bool(levels) and _small_xy_read(
                               array, zarr_format, level_dtype),
                           'scale': [float(v) for v in scale[-3:]],
                           'translation': [float(v) for v in translation[-3:]]})
        if not levels:
            raise MosaicError(f'{path.name}: invalid pyramid shape')
        if dtype.kind not in 'iuf' or dtype.itemsize > 4:
            raise MosaicError(f'{path.name}: unsupported pixel type {dtype}')
        return {'path': path, 'axes': axes, 'levels': levels, 'dtype': dtype.name}
    except (OSError, KeyError, IndexError, TypeError, StopIteration,
            json.JSONDecodeError) as exc:
        raise MosaicError(f'{path.name}: invalid OME-Zarr metadata: {exc}') from exc


@lru_cache(maxsize=1024)
def _shutter(meta_path):
    """Read the [Shutter] line from a tile's _meta.txt sidecar."""
    try:
        text = Path(meta_path).read_text(encoding='utf-8')
    except OSError:
        return None
    match = re.search(r'^\[Shutter\]\s*(.+?)\s*$', text, re.MULTILINE)
    if not match:
        return None
    value = match.group(1).lower()
    if value.startswith('left'):
        return 'L'
    if value.startswith('right'):
        return 'R'
    return '?'


def _tile_arm(tile):
    """Arm used to acquire a tile, from its _meta.txt sidecar next to the
    acquisition folder, named {acquisition}_{tile}_meta.txt."""
    acquisition = tile['path'].parent
    meta = acquisition.parent / f"{acquisition.name}_{tile['path'].name}_meta.txt"
    return _shutter(meta) or '?'


def _clusters(values, tolerance):
    groups = []
    for value in sorted(values):
        if not groups or value - groups[-1][-1] > tolerance:
            groups.append([value])
        else:
            groups[-1].append(value)
    return [sum(group) / len(group) for group in groups]


def _closest(value, centers):
    return min(range(len(centers)), key=lambda i: abs(value - centers[i]))


def _layout(tiles):
    first = tiles[0]['levels'][0]
    scale = first['scale']
    x_centers = _clusters((tile['levels'][0]['translation'][2] for tile in tiles),
                          scale[2] * 5)
    y_centers = _clusters((tile['levels'][0]['translation'][1] for tile in tiles),
                          scale[1] * 5)
    rows, cols = len(y_centers), len(x_centers)
    if rows * cols != len(tiles):
        raise MosaicError('Stage positions do not form a rectangular tile grid.')
    if rows > 1 and tiles[1]['levels'][0]['translation'][1] < first['translation'][1]:
        y_centers.reverse()
    if cols > 1 and tiles[rows]['levels'][0]['translation'][2] < first['translation'][2]:
        x_centers.reverse()
    cells = set()
    for i, tile in enumerate(tiles):
        translation = tile['levels'][0]['translation']
        cell = (_closest(translation[1], y_centers), _closest(translation[2], x_centers))
        if cell in cells or cell != (i % rows, i // rows):
            raise MosaicError('Tiles must be numbered in column-major stage order.')
        cells.add(cell)
    ref = first['translation']
    positions = [[_round((tile['levels'][0]['translation'][j] - ref[j]) / scale[j])
                  for j in range(3)] for tile in tiles]
    # Canonicalize orientation: tile 0 top-left, rows down, columns right,
    # following the column-major tile numbering (as validate_tiles.py does),
    # regardless of the stage sweep direction along y and x.
    if rows > 1 and tiles[1]['levels'][0]['translation'][1] < first['translation'][1]:
        for position in positions:
            position[1] = -position[1]
    if cols > 1 and tiles[rows]['levels'][0]['translation'][2] < first['translation'][2]:
        for position in positions:
            position[2] = -position[2]
    return rows, cols, positions


def _collapsed_stage_positions(tiles):
    """All tiles have the same XY translation, so stage data cannot locate them."""
    first = tiles[0]['levels'][0]['translation'][1:]
    return len(tiles) > 1 and all(
        tile['levels'][0]['translation'][1:] == first for tile in tiles[1:]
    )


def _manifest_tiles(root, group):
    channels = group['channels']
    if len(channels) == 1:
        return {'tiles': [os.path.relpath(tile['path'], root)
                          for tile in channels[0]['tiles']]}
    return {'channels': [
        {'name': channel['name'], 'tiles': [os.path.relpath(tile['path'], root)
                                           for tile in channel['tiles']]}
        for channel in channels
    ]}


def _matching_manifest(root, group):
    path = root / 'mosaic.json'
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return None
        rows, cols = data.get('rows'), data.get('cols')
        if (type(rows) is not int or type(cols) is not int or rows < 1 or cols < 1
                or rows * cols != len(group['channels'][0]['tiles'])):
            return None
        if group['rows'] is not None and (rows != group['rows'] or cols != group['cols']):
            return None
        expected = _manifest_tiles(root, group)
        if 'tiles' in expected:
            actual = [data['tiles']]
            wanted = [expected['tiles']]
        else:
            channels = data['channels']
            if [channel['name'] for channel in channels] != [
                channel['name'] for channel in expected['channels']
            ]:
                return None
            actual = [channel['tiles'] for channel in channels]
            wanted = [channel['tiles'] for channel in expected['channels']]
        for paths, tiles in zip(actual, wanted):
            if len(paths) != len(tiles) or any(
                (root / path).resolve() != (root / tile).resolve()
                for path, tile in zip(paths, tiles)
            ):
                return None
        if len(actual) != len(wanted):
            return None
        positions = data['positions_zyx']
        if not _valid_positions(positions, len(group['channels'][0]['tiles'])):
            return None
        if 'channels' in data and any(
            'positions_zyx' in entry and not _valid_positions(entry['positions_zyx'],
                                                               len(group['channels'][0]['tiles']))
            for entry in data['channels']
        ):
            return None
        if any(type(data.get(key, False)) is not bool for key in ('flip_x', 'flip_y')):
            return None
        return data
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def _valid_positions(positions, count):
    return (isinstance(positions, list) and len(positions) == count
            and all(isinstance(p, list) and len(p) == 3
                    and all(type(v) is int and abs(v) <= 100_000_000 for v in p)
                    for p in positions))


def channel_positions(group, manifest):
    """Return independent positions for every channel (legacy manifests share one list)."""
    common = manifest['positions_zyx'] if manifest else group['stage_positions']
    if manifest and 'channels' in manifest:
        return [entry.get('positions_zyx', common) for entry in manifest['channels']]
    return [common for _ in group['channels']]


def _group(root, acquisition):
    paths = list_acquisitions(root)
    if not 0 <= acquisition < len(paths):
        raise MosaicError('Acquisition not found in the dataset folder.')
    folder = paths[acquisition]
    by_channel = {}
    for path in _tile_paths(folder):
        match = TILE_NAME.search(path.name)
        channel = CHANNEL_NAME.search(path.name)
        name = f'Ch{channel.group(1)}' if channel else 'default'
        number = int(match.group(1))
        if number in by_channel.setdefault(name, {}):
            raise MosaicError(f'Duplicate tile {number} in {name}.')
        by_channel[name][number] = _metadata(path)
    channels = []
    for name, numbered in sorted(by_channel.items()):
        if sorted(numbered) != list(range(len(numbered))):
            raise MosaicError(f'{name}: tile numbers must start at zero with no gaps.')
        channels.append({'name': name, 'tiles': [numbered[i] for i in sorted(numbered)]})
    if not channels:
        raise MosaicError('No MesoSPIM OME-Zarr tiles found.')
    tiles = channels[0]['tiles']
    collapsed = _collapsed_stage_positions(tiles)
    if collapsed:
        rows = cols = stage_positions = None
    else:
        rows, cols, stage_positions = _layout(tiles)
    # Tiles may differ in z-plane count (acquisitions stopped and resumed);
    # y/x sizes, axes, pixel type and level-0 voxel scale must still match.
    signature = [(tile['levels'][0]['shape'][-2:], tile['axes'], tile['dtype'],
                  tile['levels'][0]['scale']) for tile in tiles]
    if any(entry != signature[0] for entry in signature):
        raise MosaicError('Tile sizes (z depth may differ), axes, types and '
                          'level-0 voxel sizes must match.')
    for channel in channels[1:]:
        if len(channel['tiles']) != len(tiles) or any(
            (other['levels'][0]['shape'][-2:], other['axes'], other['dtype'],
             other['levels'][0]['scale']) != signature[0]
            for other in channel['tiles']
        ):
            raise MosaicError('All channels must have matching tiles and voxel geometry.')
        if collapsed:
            if not _collapsed_stage_positions(channel['tiles']):
                raise MosaicError('Channel tile numbers must share the same stage grid.')
        else:
            other_rows, other_cols, other_positions = _layout(channel['tiles'])
            if (other_rows, other_cols) != (rows, cols) or any(
                abs(other_positions[i][axis] - stage_positions[i][axis]) > 5
                for i in range(len(tiles)) for axis in (1, 2)
            ):
                raise MosaicError('Channel tile numbers must share the same stage grid.')
    result = {'folder': folder, 'name': str(folder.relative_to(root)), 'channels': channels,
              'rows': rows, 'cols': cols, 'stage_positions': stage_positions}
    return result


@lru_cache(maxsize=32)
def _cached_group(root_string, acquisition, minute):
    return _group(Path(root_string), acquisition)


def load_group(root, acquisition):
    root = Path(root)
    group = _cached_group(str(root), acquisition, int(time.time() // 60))
    manifest = _matching_manifest(root, group)
    if group['rows'] is None:
        if manifest is None:
            raise MosaicError('Stage positions do not form a rectangular tile grid.')
        group = {**group, 'rows': manifest['rows'], 'cols': manifest['cols'],
                 'stage_positions': manifest['positions_zyx']}
    return group, manifest


@contextmanager
def _image_read_slot(preview):
    # A queued expensive read must leave the shared slot available for previews.
    with (nullcontext() if preview else HEAVY_IMAGE_READS), IMAGE_READS:
        yield


def _contrast(tiles):
    """Estimate a useful common starting window from coarse, nonzero pixels."""
    import numpy as np
    import zarr

    dtype = np.dtype(tiles[0]['dtype'])
    samples = []
    for tile in tiles[:4]:
        level = tile['levels'][-1]
        z = level['shape'][-3] // 2
        with _image_read_slot(level['preview_read']):
            array = zarr.open_array(str(tile['path'] / level['path']), mode='r')
            plane = np.asarray(array[(0,) * (array.ndim - 3) + (z, slice(None), slice(None))])
        sample = plane[::4, ::4].ravel()
        samples.append(sample[np.isfinite(sample) & (sample != 0)])
    nonzero = np.concatenate(samples) if samples else np.array([])
    if dtype.kind in 'iu':
        limits = np.iinfo(dtype)
        minimum, maximum = int(limits.min), int(limits.max)
    elif nonzero.size:
        minimum, maximum = float(np.min(nonzero)), float(np.max(nonzero))
    else:
        minimum, maximum = 0, 1
    if maximum <= minimum:
        maximum = minimum + 1
    if nonzero.size:
        low = max(minimum, float(np.percentile(nonzero, 1)) * 0.5)
        high = min(maximum, float(np.percentile(nonzero, 99.8)))
    else:
        low, high = minimum, maximum
    if high <= low:
        low, high = minimum, maximum
    return {'min': minimum, 'max': maximum, 'low': low, 'high': high}


def view_data(root, group, manifest):
    tiles = group['channels'][0]['tiles']
    positions = manifest['positions_zyx'] if manifest else group['stage_positions']
    by_channel = channel_positions(group, manifest)
    tiles_by_channel = []
    for channel in group['channels']:
        tiles_by_channel.append([{'number': i, 'levels': [
            {'width': level['shape'][-1], 'height': level['shape'][-2],
             'depth': level['shape'][-3],
             'yz_height': math.ceil(level['shape'][-3] * level['scale'][0] /
                                    level['scale'][1]),
             'xz_height': math.ceil(level['shape'][-3] * level['scale'][0] /
                                    level['scale'][2])}
            for level in reversed(tile['levels'])]
        } for i, tile in enumerate(channel['tiles'])])
    return {
        'name': group['name'], 'rows': group['rows'], 'cols': group['cols'],
        'channels': [channel['name'] for channel in group['channels']],
        'saved': manifest is not None, 'positions_zyx': positions,
        'positions_by_channel': by_channel, 'tiles_by_channel': tiles_by_channel,
        'z_aspect_y': tiles[0]['levels'][0]['scale'][0] / tiles[0]['levels'][0]['scale'][1],
        'z_aspect_x': tiles[0]['levels'][0]['scale'][0] / tiles[0]['levels'][0]['scale'][2],
        'flip_x': manifest.get('flip_x', False) if manifest else False,
        'flip_y': manifest.get('flip_y', False) if manifest else False,
        'z_count': max(tile['levels'][0]['shape'][-3] for tile in tiles),
        'tile_size': TILE_SIZE,
        'contrast': _contrast(tiles),
        'tiles': [{'number': i, 'levels': [
            {'width': level['shape'][-1], 'height': level['shape'][-2]}
            for level in reversed(tile['levels'])
        ]} for i, tile in enumerate(tiles)],
    }


def _profile_row(tiles, positions, row, rows):
    indices = list(range(row, len(tiles), rows))
    row_origins = [positions[index][1] for index in indices]
    height = tiles[0]['levels'][0]['shape'][-2]
    # A common Y lets overlapping tiles be compared at the same mosaic coordinates.
    y = (min(row_origins) + max(row_origins) + height) // 2
    return {'tiles': indices, 'y': y}


def brightness_data(group, manifest, saved):
    """Assemble viewer context for the lighting adjustment page."""
    tiles = group['channels'][0]['tiles']
    positions = manifest['positions_zyx'] if manifest else group['stage_positions']
    by_channel = channel_positions(group, manifest)
    saved_by_name = {channel['name']: channel
                     for channel in (saved or {}).get('channels', [])}
    adjustments = [saved_by_name.get(channel['name'], {}) for channel in group['channels']]
    return {
        'name': group['name'], 'rows': group['rows'], 'cols': group['cols'],
        'channels': [channel['name'] for channel in group['channels']],
        'gains': [channel.get('gains', [1.0] * len(tiles)) for channel in adjustments],
        'curves': [channel.get('curves', [None] * len(tiles)) for channel in adjustments],
        'profile_points': PROFILE_POINTS,
        'profile_offset_limit': PROFILE_OFFSET_LIMIT,
        'profile_rows': [[_profile_row(tiles, positions, row, group['rows'])
                          for row in range(group['rows'])] for positions in by_channel],
        'arms': [_tile_arm(tile) for tile in tiles],
        'gain_limits': [GAIN_MIN, GAIN_MAX],
        'saved': saved is not None, 'positions_zyx': positions,
        'positions_by_channel': by_channel,
        'z_ranges': [[min(position[0] for position in channel_positions_zyx),
                      max(position[0] + tile['levels'][0]['shape'][-3] - 1
                          for position, tile in zip(channel_positions_zyx, channel['tiles']))]
                     for channel_positions_zyx, channel in zip(by_channel, group['channels'])],
        'flip_x': manifest.get('flip_x', False) if manifest else False,
        'flip_y': manifest.get('flip_y', False) if manifest else False,
        'z_count': max(tile['levels'][0]['shape'][-3] for channel in group['channels']
                       for tile in channel['tiles']),
        'tile_size': TILE_SIZE,
        'contrast': _contrast(tiles),
        'tiles': [{'number': i, 'levels': [
            {'width': level['shape'][-1], 'height': level['shape'][-2]}
            for level in reversed(tile['levels'])
        ]} for i, tile in enumerate(tiles)],
    }


def _valid_gains(gains, count):
    return (isinstance(gains, list) and len(gains) == count
            and all(type(v) in (int, float) and GAIN_MIN <= v <= GAIN_MAX for v in gains))


def _valid_curves(curves, count):
    return (isinstance(curves, list) and len(curves) == count
            and all(curve is None or (
                isinstance(curve, list) and len(curve) == PROFILE_POINTS
                and all(type(v) in (int, float) and -PROFILE_OFFSET_LIMIT <= v <= PROFILE_OFFSET_LIMIT
                        for v in curve)
            ) for curve in curves))


def _gain_channels(group, channels):
    if not isinstance(channels, list) or len(channels) != len(group['channels']):
        raise MosaicError('Expected one gain list per channel.')
    validated = []
    for channel, expected in zip(channels, group['channels']):
        count = len(expected['tiles'])
        if (not isinstance(channel, dict)
                or channel.get('name') != expected['name']
                or not _valid_gains(channel.get('gains'), count)):
            raise MosaicError(f'Expected one positive gain per tile for {expected["name"]}.')
        entry = {'name': expected['name'], 'gains': [float(v) for v in channel['gains']]}
        if 'curves' in channel:
            curves = channel['curves']
            if not _valid_curves(curves, count):
                raise MosaicError(f'Invalid lighting curves for {expected["name"]}.')
            entry['curves'] = [[float(v) for v in curve] if curve else None for curve in curves]
        validated.append(entry)
    return validated


def _read_gain_file(root):
    try:
        data = json.loads((root / 'gain.json').read_text(encoding='utf-8'))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _archived_gains(data):
    archive = data.get('other_acquisitions')
    return archive if isinstance(archive, dict) else {}


def load_gains(root, group, *, include_archived=False):
    """Load brightness adjustments; other tools use only the active gains."""
    try:
        data = _read_gain_file(root)
        name = group['name']
        if name == data.get('acquisition'):
            channels = data.get('channels')
        elif include_archived:
            channels = _archived_gains(data).get(name)
        else:
            return None
        return {'acquisition': name, 'channels': _gain_channels(group, channels)}
    except (MosaicError, OSError):
        return None


def save_gains(root, group, channels):
    """Save the active gains and keep other acquisitions' lighting edits."""
    name = group['name']
    channels = _gain_channels(group, channels)
    with _gain_write_lock:
        existing = _read_gain_file(root)
        archive = _archived_gains(existing)
        previous_name = existing.get('acquisition')
        previous_channels = existing.get('channels')
        if previous_name != name and isinstance(previous_name, str) and isinstance(previous_channels, list):
            archive[previous_name] = previous_channels
        previous = archive.pop(name, None) if previous_name != name else previous_channels
        if isinstance(previous, list) and len(previous) == len(channels):
            for channel, old in zip(channels, previous):
                if (isinstance(old, dict) and old.get('name') == channel['name']
                        and 'curves' not in channel
                        and _valid_curves(old.get('curves'), len(channel['gains']))):
                    channel['curves'] = old['curves']
        data = {'acquisition': name, 'channels': channels}
        if archive:
            data['other_acquisitions'] = archive
        temp = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=root,
                                             prefix='.gain-', suffix='.json',
                                             delete=False) as output:
                temp = output.name
                json.dump(data, output, indent=2, allow_nan=False)
                output.write('\n')
            os.replace(temp, root / 'gain.json')
        finally:
            if temp and os.path.exists(temp):
                os.unlink(temp)
    return root / 'gain.json'


@lru_cache(maxsize=4)
def _image_plane(path, level, z, preview):
    import numpy as np
    import zarr

    with _image_read_slot(preview):
        array = zarr.open_array(str(path / level), mode='r')
        return np.asarray(array[(0,) * (array.ndim - 3) + (z, slice(None), slice(None))])


def _shared_image_plane(path, level, z):
    # lru_cache alone allows simultaneous misses to decode the same plane.
    key = (path, level['path'], z, level['preview_read'])
    with _pending_planes_lock:
        pending = _pending_planes.get(key)
        first_request = pending is None
        if first_request:
            pending = Future()
            _pending_planes[key] = pending
    if not first_request:
        return pending.result()

    try:
        plane = _image_plane(*key)
    except BaseException as exc:
        pending.set_exception(exc)
        raise
    else:
        pending.set_result(plane)
        return plane
    finally:
        with _pending_planes_lock:
            del _pending_planes[key]


def _positioned_level_z(tile, level, base_z, origin_z):
    base = tile['levels'][0]
    local_z = base_z - origin_z
    if not 0 <= local_z < base['shape'][-3]:
        return None
    physical_z = base['translation'][0] + local_z * base['scale'][0]
    z = _round((physical_z - level['translation'][0]) / level['scale'][0])
    return z if 0 <= z < level['shape'][-3] else None


def brightness_profile(group, manifest, channel_index, row, base_z):
    """Read the unadjusted horizontal intensity trace for each tile in a row."""
    import numpy as np

    if not 0 <= channel_index < len(group['channels']) or not 0 <= row < group['rows']:
        raise MosaicError('Channel or tile row out of range.')
    tiles = group['channels'][channel_index]['tiles']
    positions = channel_positions(group, manifest)[channel_index]
    if not min(p[0] for p in positions) <= base_z < max(
        p[0] + tile['levels'][0]['shape'][-3] for p, tile in zip(positions, tiles)
    ):
        raise MosaicError('Z-plane out of range.')
    row_layout = _profile_row(tiles, positions, row, group['rows'])
    flip_x = manifest.get('flip_x', False) if manifest else False
    flip_y = manifest.get('flip_y', False) if manifest else False
    profiles = []
    for index in row_layout['tiles']:
        tile = tiles[index]
        origin_z, origin_y, _ = positions[index]
        base = tile['levels'][0]
        height = base['shape'][-2]
        y = row_layout['y'] - origin_y
        values = None
        if 0 <= y < height and 0 <= base_z - origin_z < base['shape'][-3]:
            # Prefer the finest inexpensive preview. Some pyramid levels end
            # before the final base plane, where a finer level is needed.
            levels = tile['levels']
            candidates = [level for level in levels if level['preview_read']] or [levels[-1]]
            for level in [*candidates, base]:
                z = _positioned_level_z(tile, level, base_z, origin_z)
                if z is not None:
                    break
            level_height, width = level['shape'][-2:]
            sample_y = min(level_height - 1, int((y + 0.5) * level_height / height))
            if flip_y:
                sample_y = level_height - 1 - sample_y
            pixels = _shared_image_plane(tile['path'], level, z)[sample_y]
            if flip_x:
                pixels = pixels[::-1]
            if width > PROFILE_SAMPLES:
                pixels = np.interp(np.linspace(0, width - 1, PROFILE_SAMPLES),
                                   np.arange(width), pixels)
            values = [float(v) if np.isfinite(v) else None for v in pixels]
        profiles.append({'tile': index, 'values': values})
    return profiles


def _encode_patch(pixels, low, high, gain, raw):
    import numpy as np
    from PIL import Image

    if raw:
        # Width, height and NumPy dtype precede the little-endian, row-major samples.
        dtype = pixels.dtype.newbyteorder('<')
        if dtype == np.dtype('<f2'):
            dtype = np.dtype('<f4')
        height, width = pixels.shape
        header = struct.pack('<HH4s', width, height, dtype.str.encode('ascii'))
        return header + pixels.astype(dtype, copy=False).tobytes()

    pixels = np.nan_to_num(pixels, nan=low, posinf=high, neginf=low)
    pixels = (np.clip((pixels.astype('float32') * gain - low) * (255 / (high - low)), 0, 255)
              .astype('uint8'))
    output = BytesIO()
    Image.fromarray(pixels, mode='L').save(output, format='PNG')
    return output.getvalue()


def _validate_contrast(dtype, low, high):
    import numpy as np

    if not all(math.isfinite(v) for v in (low, high)) or high <= low:
        raise MosaicError('Invalid contrast limits.')
    dtype = np.dtype(dtype)
    if dtype.kind in 'iu':
        limits = np.iinfo(dtype)
        if low < limits.min or high > limits.max:
            raise MosaicError('Contrast limits out of pixel range.')


def render_patch(group, tile_index, level_index, col, row, base_z, low, high,
                 channel_index=0, gain=1.0, flip_x=False, flip_y=False,
                 positions_by_channel=None, *, raw=False):
    channels = group['channels']
    if not 0 <= channel_index < len(channels):
        raise MosaicError('Channel index out of range.')
    tiles = channels[channel_index]['tiles']
    if not 0 <= tile_index < len(tiles):
        raise MosaicError('Tile index out of range.')
    tile = tiles[tile_index]
    levels = tile['levels']
    if not 0 <= level_index < len(levels) or col < 0 or row < 0:
        raise MosaicError('Pyramid level or image patch out of range.')
    level = levels[-1 - level_index]
    width, height = level['shape'][-1], level['shape'][-2]
    x, y = col * TILE_SIZE, row * TILE_SIZE
    reference = group['channels'][0]['tiles'][0]['levels'][0]
    z_count = max(tile['levels'][0]['shape'][-3] for channel in group['channels']
                  for tile in channel['tiles'])
    if positions_by_channel is not None:
        channel_positions_zyx = positions_by_channel[channel_index]
        first_z = min(position[0] for position in channel_positions_zyx)
        last_z = max(position[0] + candidate['levels'][0]['shape'][-3]
                     for position, candidate in zip(channel_positions_zyx, tiles))
        if not first_z <= base_z < last_z:
            raise MosaicError('Z-plane or image patch out of range.')
    if (positions_by_channel is None and not 0 <= base_z < z_count
            or x >= width or y >= height):
        raise MosaicError('Z-plane or image patch out of range.')
    if not raw:
        _validate_contrast(tile['dtype'], low, high)
    if not math.isfinite(gain) or not GAIN_MIN <= gain <= GAIN_MAX:
        raise MosaicError('Invalid brightness gain.')
    if type(flip_x) is not bool or type(flip_y) is not bool:
        raise MosaicError('Tile flips must be booleans.')
    if positions_by_channel is None:
        physical_z = reference['translation'][0] + base_z * reference['scale'][0]
        z = _round((physical_z - level['translation'][0]) / level['scale'][0])
    else:
        z = _positioned_level_z(tile, level, base_z, channel_positions_zyx[tile_index][0])
    patch_height, patch_width = min(TILE_SIZE, height - y), min(TILE_SIZE, width - x)
    if z is None or not 0 <= z < level['shape'][-3]:
        if raw:
            # An empty dtype marks a tile outside the section, always drawn black.
            return struct.pack('<HH4s', patch_width, patch_height, b'')
        from PIL import Image

        output = BytesIO()
        Image.new('L', (patch_width, patch_height)).save(output, format='PNG')
        return output.getvalue()

    read_y = height - y - patch_height if flip_y else y
    read_x = width - x - patch_width if flip_x else x
    pixels = _shared_image_plane(tile['path'], level, z)[
        read_y:read_y + patch_height, read_x:read_x + patch_width
    ]
    if flip_y:
        pixels = pixels[::-1, :]
    if flip_x:
        pixels = pixels[:, ::-1]
    return _encode_patch(pixels, low, high, gain, raw)


def render_orthogonal_patch(group, positions_by_channel, plane, slice_index,
                            channel_index, tile_index, level_index, col, row,
                            low, high, flip_x=False, flip_y=False, *, raw=False):
    """Read a bounded YZ/XZ slab and rasterize its Z axis at physical aspect."""
    import numpy as np
    import zarr

    if plane not in ('yz', 'xz') or not 0 <= channel_index < len(group['channels']):
        raise MosaicError('Invalid plane or channel.')
    tiles = group['channels'][channel_index]['tiles']
    if not 0 <= tile_index < len(tiles):
        raise MosaicError('Tile index out of range.')
    tile = tiles[tile_index]
    if not 0 <= level_index < len(tile['levels']) or col < 0 or row < 0:
        raise MosaicError('Pyramid level or image patch out of range.')
    if not raw:
        _validate_contrast(tile['dtype'], low, high)
    if type(flip_x) is not bool or type(flip_y) is not bool:
        raise MosaicError('Tile flips must be booleans.')
    level = tile['levels'][-1 - level_index]
    shape = level['shape'][-3:]
    base = tile['levels'][0]['shape'][-3:]
    position = positions_by_channel[channel_index][tile_index]
    fixed_axis = 2 if plane == 'yz' else 1
    horizontal_axis = 1 if plane == 'yz' else 2
    local_slice = slice_index - position[fixed_axis]
    if not 0 <= local_slice < base[fixed_axis]:
        raise MosaicError('The tile does not intersect this section.')
    fixed = min(shape[fixed_axis] - 1,
                int(local_slice * shape[fixed_axis] / base[fixed_axis]))
    if (flip_x if fixed_axis == 2 else flip_y):
        fixed = shape[fixed_axis] - 1 - fixed
    ratio = level['scale'][0] / level['scale'][horizontal_axis]
    width = shape[horizontal_axis]
    height = math.ceil(shape[0] * ratio)
    left, top = col * TILE_SIZE, row * TILE_SIZE
    if left >= width or top >= height:
        raise MosaicError('Image patch out of range.')
    output_width = min(TILE_SIZE, width - left)
    output_height = min(TILE_SIZE, height - top)
    horizontal = np.arange(left, left + output_width)
    if (flip_y if horizontal_axis == 1 else flip_x):
        horizontal = width - 1 - horizontal
    zs = np.minimum(shape[0] - 1, np.floor(
        (np.arange(top, top + output_height) + .5) / ratio).astype(int))
    h_min, h_max = int(horizontal.min()), int(horizontal.max())
    z_min, z_max = int(zs.min()), int(zs.max())
    prefix = (0,) * (len(tile['axes']) - 3)
    selection = (slice(z_min, z_max + 1), slice(h_min, h_max + 1), fixed) if plane == 'yz' else (
        slice(z_min, z_max + 1), fixed, slice(h_min, h_max + 1))
    with _image_read_slot(preview=False):
        array = zarr.open_array(str(tile['path'] / level['path']), mode='r')
        slab = np.asarray(array[prefix + selection])
    pixels = slab[np.ix_(zs - z_min, horizontal - h_min)]
    return _encode_patch(pixels, low, high, 1.0, raw)


def save_positions(root, group, positions, flip_x=None, flip_y=None,
                   channels=None, allow_z=False):
    count = len(group['channels'][0]['tiles'])
    if not _valid_positions(positions, count):
        raise MosaicError('Expected one integer [z, y, x] position per tile.')
    existing = _matching_manifest(root, group)
    if flip_x is None:
        flip_x = existing.get('flip_x', False) if existing else False
    if flip_y is None:
        flip_y = existing.get('flip_y', False) if existing else False
    if type(flip_x) is not bool or type(flip_y) is not bool:
        raise MosaicError('Tile flips must be booleans.')
    baseline = channel_positions(group, existing)
    if channels is None:
        all_positions = [positions] + baseline[1:]
        if not existing:
            all_positions = [positions for _ in group['channels']]
    else:
        if (not isinstance(channels, list) or len(channels) != len(group['channels'])
                or any(not isinstance(entry, dict) or entry.get('name') != channel['name']
                       or not _valid_positions(entry.get('positions_zyx'), count)
                       for entry, channel in zip(channels, group['channels']))
                or channels[0]['positions_zyx'] != positions):
            raise MosaicError('Expected one [z, y, x] position list per channel.')
        all_positions = [entry['positions_zyx'] for entry in channels]
    if not allow_z and any(position[0] != old[i][0]
                           for current, old in zip(all_positions, baseline)
                           for i, position in enumerate(current)):
        raise MosaicError('Tile z positions require per-channel XYZ positions.')
    tiles = group['channels'][0]['tiles']
    rows, cols = group['rows'], group['cols']
    sy, sx = tiles[0]['levels'][0]['shape'][-2:]
    dy = median(abs(positions[i + 1][1] - positions[i][1])
                for i in range(count) if i % rows < rows - 1) if rows > 1 else sy * .9
    dx = median(abs(positions[i + rows][2] - positions[i][2])
                for i in range(count - rows)) if cols > 1 else sx * .9
    data = {
        **_manifest_tiles(root, group), 'rows': rows, 'cols': cols,
        'overlap_yx': [max(0, min(.99, 1 - dy / sy)),
                       max(0, min(.99, 1 - dx / sx))],
        'chunk_shape_zyx': [32, 256, 256], 'blend': 'feather',
        'positions_zyx': positions, 'flip_x': flip_x, 'flip_y': flip_y,
        'gzip_level': 0, 'cache_chunks': 8, 'max_concurrent_chunks': 4,
        'name': group['folder'].stem, 'mount_path': 'stitched.ome.zarr',
    }
    if existing:
        data.update({key: value for key, value in existing.items()
                     if key not in data and key not in ('row_direction', 'col_direction')})
        for key in ('overlap_yx', 'chunk_shape_zyx', 'blend', 'gzip_level',
                    'cache_chunks', 'max_concurrent_chunks', 'name', 'mount_path'):
            if key in existing:
                data[key] = existing[key]
        if 'channels' in data:
            for channel, old in zip(data['channels'], existing['channels']):
                channel.update({key: value for key, value in old.items()
                                if key not in ('name', 'tiles', 'positions_zyx')})
    if 'channels' in data:
        for index, entry in enumerate(data['channels']):
            if index:
                entry['positions_zyx'] = all_positions[index]
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=root,
                                         prefix='.mosaic-', suffix='.json',
                                         delete=False) as output:
            temp = output.name
            json.dump(data, output, indent=2, allow_nan=False)
            output.write('\n')
        os.chmod(temp, 0o660)
        os.replace(temp, root / 'mosaic.json')
    finally:
        if temp and os.path.exists(temp):
            os.unlink(temp)
    return root / 'mosaic.json'
