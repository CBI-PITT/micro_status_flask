"""Preview registered BigStitcher XML tile origins without changing the mosaic."""

import math
import os
from pathlib import Path
from xml.etree import ElementTree as ET

import numpy as np

from mosaic import MosaicError, _round


def _xml_root(path):
    if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
        raise MosaicError('BigStitcher XML is missing or too large.')
    try:
        return ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise MosaicError(f'Invalid BigStitcher XML: {exc}') from exc


def _collection(xml, xml_path, dataset_root):
    zarr = xml.find('./SequenceDescription/ImageLoader/zarr')
    if zarr is None or not zarr.text or zarr.get('type') not in ('relative', 'absolute'):
        raise MosaicError('BigStitcher XML has no supported ImageLoader/zarr path.')
    collection = Path(zarr.text)
    if not collection.is_absolute():
        collection = xml_path.parent / collection
    collection = collection.resolve()
    if collection.is_dir():
        return collection
    fallback = (dataset_root / collection.name).resolve()
    if fallback.is_dir():
        return fallback
    raise MosaicError(f'BigStitcher tile collection not found: {collection}')


def discover_xmls(root, group):
    """List XMLs for this acquisition, without descending into Zarr stores."""
    root = Path(root).resolve()
    matches = []
    for folder, dirs, files in os.walk(root):
        path = Path(folder)
        depth = len(path.relative_to(root).parts)
        dirs[:] = [name for name in dirs if depth < 3 and not name.endswith('.ome.zarr')
                   and not (path / name).is_symlink()]
        for name in files:
            if not name.endswith('.xml'):
                continue
            xml_path = path / name
            if not xml_path.resolve().is_relative_to(root):
                continue
            try:
                if _collection(_xml_root(xml_path), xml_path, root) == group['folder'].resolve():
                    matches.append(str(xml_path.relative_to(root)))
            except (MosaicError, OSError):
                continue
    return sorted(matches)


def _affine(transform):
    try:
        values = [float(value) for value in (transform.findtext('affine') or '').split()]
    except ValueError as exc:
        raise MosaicError('BigStitcher transform has invalid affine values.') from exc
    if len(values) != 12 or not all(math.isfinite(value) for value in values):
        raise MosaicError('BigStitcher transform must contain 12 finite affine values.')
    matrix = np.eye(4)
    matrix[:3, :] = np.asarray(values).reshape((3, 4))
    return matrix


def registered_positions(xml_path, root, group, original=None):
    """Return channel-ordered positions and warnings, following BigStitcher's XML order."""
    root = Path(root).resolve()
    xml_path = (root / xml_path).resolve()
    if not xml_path.is_relative_to(root):
        raise MosaicError('BigStitcher XML must be inside the selected dataset copy.')
    xml = _xml_root(xml_path)
    collection = _collection(xml, xml_path, root)
    if collection != group['folder'].resolve():
        raise MosaicError('BigStitcher XML belongs to a different acquisition.')
    try:
        entries = xml.findall('./SequenceDescription/ImageLoader/zgroups/zgroup')
        zgroups = {int(entry.get('setup')): entry.get('path') for entry in entries}
        if len(zgroups) != len(entries):
            raise MosaicError('Duplicate BigStitcher Zarr view setup.')
        setups = {}
        for entry in xml.findall('./SequenceDescription/ViewSetups/ViewSetup'):
            setup = int(entry.findtext('id'))
            voxel = [float(value) for value in (entry.findtext('voxelSize/size') or '').split()]
            size = [int(value) for value in (entry.findtext('size') or '').split()]
            if (setup in setups or len(voxel) != 3 or len(size) != 3
                    or any(not math.isfinite(value) or value <= 0 for value in voxel)
                    or any(value <= 0 for value in size)):
                raise MosaicError('Invalid BigStitcher ViewSetup geometry.')
            setups[setup] = (int(entry.findtext('attributes/channel')),
                             int(entry.findtext('attributes/tile')), voxel, size)
        views = {}
        for entry in xml.findall('./ViewRegistrations/ViewRegistration'):
            setup = int(entry.get('setup'))
            if (entry.get('timepoint') != '0' or setup not in setups
                    or setup not in zgroups or setup in views):
                raise MosaicError('Incomplete or duplicate BigStitcher view registration.')
            channel, tile, voxel, size = setups[setup]
            matrix = np.eye(4)
            stitched = False
            for transform in entry.findall('ViewTransform'):
                if (transform.findtext('Name') or transform.findtext('name')) == 'Stitching Transform':
                    stitched = True
                matrix = matrix @ _affine(transform)
            if not np.all(np.isfinite(matrix)):
                raise MosaicError('BigStitcher transforms produce non-finite coordinates.')
            if not stitched:
                raise MosaicError(f'Setup {setup} has no Stitching Transform.')
            tile_path = (collection / zgroups[setup]).resolve()
            if (not tile_path.is_relative_to(collection) or not tile_path.is_dir()
                    or not ((tile_path / '.zgroup').is_file()
                            or (tile_path / 'zarr.json').is_file())):
                raise MosaicError(f'BigStitcher tile not found: {tile_path}')
            ratio = voxel[2] / voxel[0]
            origin = np.array([matrix[2, 3] / ratio, matrix[1, 3], matrix[0, 3]])
            corners = np.array([[x, y, z] for x in (0, size[0]) for y in (0, size[1])
                                for z in (0, size[2])], dtype=float)
            error = (matrix[:3, :3] - np.diag([1., 1., ratio])) @ corners.T
            error[2] /= ratio
            distortion = float(np.max(np.linalg.norm(error, axis=0)))
            if not np.all(np.isfinite(origin)) or not math.isfinite(distortion):
                raise MosaicError('BigStitcher transforms produce non-finite coordinates.')
            views[setup] = (channel, tile, tile_path, origin, distortion, voxel)
    except (TypeError, ValueError, KeyError, AttributeError, ZeroDivisionError,
            OverflowError) as exc:
        raise MosaicError(f'Invalid BigStitcher view metadata: {exc}') from exc

    if not views or len(views) != len(zgroups) or len(views) != len(setups):
        raise MosaicError('Incomplete BigStitcher registered view set.')
    reference_voxel = next(iter(views.values()))[5]
    if any(not np.allclose(view[5], reference_voxel, rtol=1e-7, atol=1e-9)
           for view in views.values()):
        raise MosaicError('Incompatible voxel sizes between registered views.')
    by_name = {tuple(tile['path'].resolve() for tile in channel['tiles']): index
               for index, channel in enumerate(group['channels'])}
    count = len(group['channels'][0]['tiles'])
    xml_channels = sorted({view[0] for view in views.values()})
    mapped = {}
    for xml_channel in xml_channels:
        channel_entries = [view for view in views.values() if view[0] == xml_channel]
        channel_views = {view[1]: view for view in channel_entries}
        if (len(channel_entries) != count or set(channel_views) != set(range(count))
                or group['rows'] * group['cols'] != count):
            raise MosaicError('BigStitcher tile grid does not match the selected acquisition.')
        names = tuple(channel_views[tile][2] for tile in range(count))
        if names not in by_name or by_name[names] in mapped:
            raise MosaicError('BigStitcher tiles do not match the selected acquisition channels.')
        mapped[by_name[names]] = channel_views
    if set(mapped) != set(range(len(group['channels']))):
        raise MosaicError('BigStitcher registration is missing acquisition channels.')
    reference = next(view[3] for view in views.values()
                     if view[0] == xml_channels[0] and view[1] == 0)
    positions = []
    rounding = 0
    for index in range(len(group['channels'])):
        channel_positions = []
        for tile in range(count):
            origin = mapped[index][tile][3] - reference
            position = [_round(float(value)) for value in origin]
            rounding = max(rounding, float(np.max(np.abs(origin - position))))
            if any(abs(value) > 100_000_000 for value in position):
                raise MosaicError('Registered tile positions are out of range.')
            channel_positions.append(position)
        positions.append(channel_positions)
    distortion = max(view[4] for view in views.values())
    warnings = [f'Max ignored affine displacement: {distortion:.3f} voxels; '
                f'max subpixel rounding: {rounding:.3f} voxels.']
    if original and (original.get('flip_x') or original.get('flip_y')):
        warnings.append('Tile flips are preserved; check overlap seams after registration.')
    return positions, warnings
