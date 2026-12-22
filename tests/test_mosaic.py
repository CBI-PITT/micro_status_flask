import json
import re
import shutil
import struct
import sys
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import numpy as np
import pytest
import zarr
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'micro_status_flask'))
import mosaic
import bigstitcher_registration


@pytest.fixture
def dataset(tmp_path):
    acquisition = tmp_path / 'scan.ome.zarr'
    acquisition.mkdir()
    for channel in ('488', '561'):
        for number in range(4):
            tile = acquisition / f'Mag8_Tile{number}_Ch{channel}_Sh0.ome.zarr'
            try:
                group = zarr.open_group(str(tile), mode='w', zarr_format=2)
            except TypeError:
                group = zarr.open_group(str(tile), mode='w')
            y, x = -12 * (number % 2), -12 * (number // 2)
            levels = []
            for i, (shape, scale) in enumerate((((5, 16, 16), (1, 1, 1)),
                                                 ((3, 8, 8), (2, 2, 2)))):
                create_array = (group.create_dataset if hasattr(group, 'create_dataset')
                                else group.create_array)
                array = create_array(str(i), shape=shape, dtype='uint16',
                                     chunks=(2, 8, 8))
                for z in range(shape[0]):
                    array[z, :, :] = (number + 1) * 100 + z * 10 * scale[0]
                levels.append({'path': str(i), 'coordinateTransformations': [
                    {'type': 'scale', 'scale': scale},
                    {'type': 'translation', 'translation': [0, y, x]},
                ]})
            group.attrs['multiscales'] = [{
                'version': '0.4',
                'axes': [{'name': axis, 'type': 'space'} for axis in 'zyx'],
                'datasets': levels,
            }]
    return tmp_path


def _collapse_stage_translations(acquisition):
    for path in acquisition.glob('*.ome.zarr/.zattrs'):
        attrs = json.loads(path.read_text())
        for level in attrs['multiscales'][0]['datasets']:
            for transform in level['coordinateTransformations']:
                if transform['type'] == 'translation':
                    transform['translation'] = [0, 0, 0]
        path.write_text(json.dumps(attrs))
    mosaic._cached_group.cache_clear()


def test_stage_geometry_and_shared_channel_manifest(dataset):
    assert len(mosaic.list_acquisitions(dataset)) == 1
    group, saved = mosaic.load_group(dataset, 0)
    assert saved is None
    assert (group['rows'], group['cols']) == (2, 2)
    assert [channel['name'] for channel in group['channels']] == ['Ch488', 'Ch561']
    assert group['stage_positions'] == [
        [0, 0, 0], [0, 12, 0], [0, 0, 12], [0, 12, 12]
    ]

    positions = [p.copy() for p in group['stage_positions']]
    positions[1][2] += 3
    path = mosaic.save_positions(dataset, group, positions)
    data = json.loads(path.read_text())
    assert data['positions_zyx'] == positions
    assert 'tiles' not in data
    assert [entry['name'] for entry in data['channels']] == ['Ch488', 'Ch561']
    assert all(len(entry['tiles']) == 4 for entry in data['channels'])
    assert all((dataset / tile).is_dir() for entry in data['channels'] for tile in entry['tiles'])
    assert mosaic.load_group(dataset, 0)[1]['positions_zyx'] == positions

    with pytest.raises(mosaic.MosaicError, match='z positions'):
        positions[1][0] = 1
        mosaic.save_positions(dataset, group, positions)


def test_saved_tile_flips_preserve_positions_and_settings(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    original = [p.copy() for p in group['stage_positions']]
    path = mosaic.save_positions(dataset, group, original, flip_y=True)
    manifest = json.loads(path.read_text())
    assert manifest['positions_zyx'] == original
    assert manifest['flip_y'] is True and manifest['flip_x'] is False
    assert 'row_direction' not in manifest and 'col_direction' not in manifest
    assert mosaic.view_data(dataset, group, manifest)['flip_y'] is True
    assert mosaic.brightness_data(group, manifest, None)['flip_y'] is True

    manifest['channels'][0]['color'] = 'green'
    manifest['channels'][1]['custom_channel_setting'] = 'kept'
    manifest['custom_setting'] = 'kept'
    manifest['overlap_yx'] = [0.1, 0.2]
    path.write_text(json.dumps(manifest))
    mosaic.save_positions(dataset, group, original)
    saved = json.loads(path.read_text())
    assert saved['flip_y'] is True and saved['flip_x'] is False
    assert saved['channels'][0]['color'] == 'green'
    assert saved['channels'][1]['custom_channel_setting'] == 'kept'
    assert saved['custom_setting'] == 'kept'
    assert saved['overlap_yx'] == [0.1, 0.2]
    assert json.loads(mosaic.save_positions(dataset, group, original, flip_x=True,
                                            flip_y=False).read_text())['flip_x'] is True
    with pytest.raises(mosaic.MosaicError, match='booleans'):
        mosaic.save_positions(dataset, group, original, flip_y=1)


@pytest.mark.parametrize('flip_x, flip_y', [(True, False), (False, True), (True, True)])
def test_render_patch_flips_entire_tile_across_patch_boundaries(dataset, monkeypatch,
                                                                flip_x, flip_y):
    group, _ = mosaic.load_group(dataset, 0)
    monkeypatch.setattr(mosaic, 'TILE_SIZE', 7)
    for level_index, size in ((0, 8), (1, 16)):
        level = group['channels'][0]['tiles'][0]['levels'][-1-level_index]
        array = zarr.open_array(str(group['channels'][0]['tiles'][0]['path'] /
                                    level['path']), mode='r+')
        original = np.arange(size * size, dtype=np.uint16).reshape(size, size)
        array[0, :, :] = original
        mosaic._image_plane.cache_clear()
        patches = []
        for row in range((size + 6) // 7):
            pieces = []
            for col in range((size + 6) // 7):
                image = mosaic.render_patch(group, 0, level_index, col, row, 0,
                                            0, 255, flip_x=flip_x, flip_y=flip_y)
                pieces.append(np.asarray(Image.open(BytesIO(image))))
            patches.append(np.concatenate(pieces, axis=1))
        expected = original
        if flip_y:
            expected = expected[::-1, :]
        if flip_x:
            expected = expected[:, ::-1]
        np.testing.assert_array_equal(np.concatenate(patches, axis=0),
                                      np.minimum(expected, 255).astype('uint8'))


def test_render_coarse_first_and_select_z_and_contrast(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    view = mosaic.view_data(dataset, group, None)
    assert view['z_count'] == 5
    assert view['tiles'][0]['levels'] == [
        {'width': 8, 'height': 8}, {'width': 16, 'height': 16}
    ]
    coarse = Image.open(BytesIO(mosaic.render_patch(group, 0, 0, 0, 0, 2, 0, 200)))
    fine = Image.open(BytesIO(mosaic.render_patch(group, 0, 1, 0, 0, 2, 0, 200)))
    assert coarse.size == (8, 8)
    assert fine.size == (16, 16)
    assert coarse.getpixel((0, 0)) == 153  # z=1 at 2x coarser scale => 120 / 200 * 255
    assert fine.getpixel((0, 0)) == 153
    assert Image.open(BytesIO(mosaic.render_patch(group, 0, 0, 0, 0, 2, 100, 200))).getpixel((0, 0)) == 51
    assert Image.open(BytesIO(mosaic.render_patch(group, 1, 0, 0, 0, 2, 0, 400))).getpixel((0, 0)) == 140
    with pytest.raises(mosaic.MosaicError, match='Z-plane'):
        mosaic.render_patch(group, 0, 0, 0, 0, 10, 0, 200)


@pytest.mark.parametrize(('dtype', 'wire_dtype'), [('>i2', '<i2'), ('>f2', '<f4'), ('<f4', '<f4')])
def test_raw_patch_preserves_signed_and_float_samples(dtype, wire_dtype):
    pixels = np.array([[-123, 300], [10, -20]], dtype=dtype)[:, ::-1]
    raw = mosaic._encode_patch(pixels, None, None, 1.0, raw=True)
    assert struct.unpack_from('<HH4s', raw) == (2, 2, wire_dtype.encode() + b'\0')
    np.testing.assert_array_equal(np.frombuffer(raw, dtype=wire_dtype, offset=8).reshape(2, 2),
                                  pixels)


@pytest.mark.parametrize('zarr_format', [2, 3])
def test_preview_limit_counts_all_chunks_intersecting_the_plane(zarr_format):
    array = {'shape': [64, 4096, 4096]}
    chunks = [1, 256, 256]
    if zarr_format == 2:
        array['chunks'] = chunks
    else:
        array['chunk_grid'] = {'name': 'regular', 'configuration': {'chunk_shape': chunks}}
    # Exactly 32 MiB for a uint16 plane and twice that if each chunk is two planes deep.
    assert mosaic._small_xy_read(array, zarr_format, np.dtype('uint16'))
    chunks[0] = 2
    assert not mosaic._small_xy_read(array, zarr_format, np.dtype('uint16'))


@pytest.mark.parametrize('first_level', [0, 1])
def test_preview_can_load_while_another_plane_is_decoded(dataset, monkeypatch, first_level):
    group, _ = mosaic.load_group(dataset, 0)
    first_started, preview_started = Event(), Event()
    release = Event()
    open_array = zarr.open_array
    first_path = group['channels'][0]['tiles'][0]['path']

    def blocking_open(path, **kwargs):
        started = first_started if Path(path).parent == first_path else preview_started
        started.set()
        assert release.wait(5)
        return open_array(path, **kwargs)

    monkeypatch.setattr(zarr, 'open_array', blocking_open)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(mosaic.render_patch, group, 0, first_level, 0, 0, 0, 0, 255)
            assert first_started.wait(5)
            preview = pool.submit(mosaic.render_patch, group, 1, 0, 0, 0, 0, 0, 255)
            assert preview_started.wait(5)
            limits = [mosaic.IMAGE_READS]
            if first_level == 1:
                limits.append(mosaic.HEAVY_IMAGE_READS)
            for limit in limits:
                if limit.acquire(blocking=False):
                    limit.release()
                    pytest.fail('A saturated read limit allowed another read')
        finally:
            release.set()
        assert Image.open(BytesIO(first.result())).getpixel((0, 0)) == 100
        assert Image.open(BytesIO(preview.result())).getpixel((0, 0)) == 200


@pytest.mark.parametrize('read_fails', [False, True])
def test_concurrent_patches_share_a_plane_decode(dataset, monkeypatch, read_fails):
    group, _ = mosaic.load_group(dataset, 0)
    monkeypatch.setattr(mosaic, 'TILE_SIZE', 4)
    entered, joined, release = Event(), Event(), Event()
    open_array = zarr.open_array
    opened = []

    class ObservedFuture(Future):
        def result(self, timeout=None):
            joined.set()
            return super().result(timeout)

    def blocking_open(path, **kwargs):
        opened.append(path)
        entered.set()
        assert release.wait(5)
        if read_fails and len(opened) == 1:
            raise OSError('temporary read failure')
        return open_array(path, **kwargs)

    monkeypatch.setattr(mosaic, 'Future', ObservedFuture)
    monkeypatch.setattr(zarr, 'open_array', blocking_open)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(mosaic.render_patch, group, 0, 0, 0, 0, 0, 0, 255)
            assert entered.wait(5)
            second = pool.submit(mosaic.render_patch, group, 0, 0, 1, 0, 0, 0, 255, gain=2)
            assert joined.wait(5)
        finally:
            release.set()
        assert len(opened) == 1
        if read_fails:
            for request in (first, second):
                with pytest.raises(OSError, match='temporary read failure'):
                    request.result()
            retry = mosaic.render_patch(group, 0, 0, 1, 0, 0, 0, 255, gain=2)
            assert Image.open(BytesIO(retry)).getpixel((0, 0)) == 200
            assert len(opened) == 2
        else:
            assert Image.open(BytesIO(first.result())).getpixel((0, 0)) == 100
            assert Image.open(BytesIO(second.result())).getpixel((0, 0)) == 200
            assert len(opened) == 1


def test_manifest_is_only_reused_for_matching_acquisition(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    mosaic.save_positions(dataset, group, group['stage_positions'])
    path = dataset / 'mosaic.json'
    manifest = json.loads(path.read_text())
    manifest['channels'][1]['tiles'][0] = '../somewhere-else.ome.zarr'
    path.write_text(json.dumps(manifest))
    assert mosaic.load_group(dataset, 0)[1] is None


def test_saved_manifest_locates_tiles_with_collapsed_stage_positions(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    positions = [position.copy() for position in group['stage_positions']]
    positions[1][2] += 3
    manifest_path = mosaic.save_positions(dataset, group, positions)
    original = manifest_path.read_text()
    _collapse_stage_translations(dataset / 'scan.ome.zarr')

    group, manifest = mosaic.load_group(dataset, 0)
    assert (group['rows'], group['cols']) == (2, 2)
    assert group['stage_positions'] == positions
    assert manifest['positions_zyx'] == positions
    assert mosaic.view_data(dataset, group, manifest)['positions_zyx'] == positions
    assert manifest_path.read_text() == original


@pytest.mark.parametrize('invalid', ('missing', 'wrong_grid', 'wrong_tile', 'wrong_positions'))
def test_collapsed_stage_requires_matching_manifest(dataset, invalid):
    group, _ = mosaic.load_group(dataset, 0)
    if invalid != 'missing':
        path = mosaic.save_positions(dataset, group, group['stage_positions'])
        data = json.loads(path.read_text())
        if invalid == 'wrong_grid':
            data['rows'] = 3
            data['cols'] = 2
        elif invalid == 'wrong_tile':
            data['channels'][0]['tiles'][0] = '../other.ome.zarr'
        else:
            data['positions_zyx'].pop()
        path.write_text(json.dumps(data))
    _collapse_stage_translations(dataset / 'scan.ome.zarr')

    with pytest.raises(mosaic.MosaicError, match='rectangular tile grid'):
        mosaic.load_group(dataset, 0)


def test_collapsed_stage_still_checks_tile_geometry(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    mosaic.save_positions(dataset, group, group['stage_positions'])
    _collapse_stage_translations(dataset / 'scan.ome.zarr')
    path = dataset / 'scan.ome.zarr' / 'Mag8_Tile1_Ch488_Sh0.ome.zarr' / '.zattrs'
    attrs = json.loads(path.read_text())
    attrs['multiscales'][0]['datasets'][0]['coordinateTransformations'][0]['scale'][1] = 2
    path.write_text(json.dumps(attrs))

    with pytest.raises(mosaic.MosaicError, match='Tile sizes'):
        mosaic.load_group(dataset, 0)


def test_single_channel_manifest(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    group = {**group, 'channels': group['channels'][:1]}
    path = mosaic.save_positions(dataset, group, group['stage_positions'])
    manifest = json.loads(path.read_text())
    assert len(manifest['tiles']) == 4
    assert 'channels' not in manifest


def test_reference_manifest_loader_when_available(dataset):
    reference = pytest.importorskip('virtual_mesospim.config')
    group, _ = mosaic.load_group(dataset, 0)
    path = mosaic.save_positions(dataset, group, group['stage_positions'])
    configs = reference.load_mosaic_configs(path)
    assert [config.channel for config in configs] == ['Ch488', 'Ch561']
    assert configs[0].positions_zyx == tuple(map(tuple, group['stage_positions']))


def test_one_manifest_per_dataset_tracks_selected_acquisition(dataset):
    shutil.copytree(dataset / 'scan.ome.zarr', dataset / 'second.ome.zarr')
    first, _ = mosaic.load_group(dataset, 0)
    second, _ = mosaic.load_group(dataset, 1)
    mosaic.save_positions(dataset, first, first['stage_positions'])
    assert mosaic.load_group(dataset, 1)[1] is None
    mosaic.save_positions(dataset, second, second['stage_positions'])
    assert mosaic.load_group(dataset, 0)[1] is None
    assert mosaic.load_group(dataset, 1)[1] is not None


def test_viewer_routes_and_authenticated_save(dataset, monkeypatch):
    pytest.importorskip('flask_sqlalchemy')
    import app as app_module

    monkeypatch.setattr(app_module, 'mosaic_dataset', lambda dataset_id: SimpleNamespace(
        id=dataset_id, name='Test dataset', modality='mesospim',
        path_on_fast_store=str(dataset), path_on_hive=None, moved=False
    ))
    monkeypatch.setitem(app_module.app.config, 'TESTING', True)
    monkeypatch.setitem(app_module.app.config, 'SESSION_COOKIE_SECURE', False)
    client = app_module.app.test_client()
    assert client.get('/datasets/1/mosaic').status_code == 302
    with client.session_transaction() as login_session:
        login_session['_user_id'] = 'CBI_Admin'
        login_session['_fresh'] = True

    response = client.get('/datasets/1/mosaic')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    match = re.search(r'<script id="mosaic-config" type="application/json">(.*?)</script>',
                      html, re.S)
    config = json.loads(match.group(1))
    assert config['data']['rows'] == 2
    assert config['data']['channels'] == ['Ch488', 'Ch561']
    assert 'id="flip-x"' in html and 'id="flip-y"' in html
    assert config['data']['flip_x'] is False and config['data']['flip_y'] is False
    image = client.get('/datasets/1/mosaic/tiles/0/0/0/0/0.png?z=2&lo=0&hi=200')
    assert image.status_code == 200
    assert Image.open(BytesIO(image.data)).size == (8, 8)
    assert client.get('/datasets/1/mosaic/tiles/0/0/0/0/0.png?z=10&lo=0&hi=200').status_code == 400

    save_url = '/datasets/1/mosaic/positions/0'
    positions = config['data']['positions_zyx']
    rejected = client.post(save_url, json={'positions_zyx': positions})
    assert rejected.status_code == 403
    assert rejected.is_json
    assert 'authorization' in rejected.json['error'].lower()
    response = client.post(save_url, json={'positions_zyx': positions},
                           headers={'X-CSRF-Token': config['csrf_token']})
    assert response.status_code == 200
    assert (dataset / 'mosaic.json').exists()
    assert client.get('/datasets/1/mosaic').status_code == 200

    rejected = client.post(save_url, json={'positions_zyx': positions, 'flip_y': 'yes'},
                           headers={'X-CSRF-Token': config['csrf_token']})
    assert rejected.status_code == 400
    response = client.post(save_url, json={'positions_zyx': positions, 'flip_y': True},
                           headers={'X-CSRF-Token': config['csrf_token']})
    assert response.status_code == 200
    assert json.loads((dataset / 'mosaic.json').read_text())['flip_y'] is True
    view = client.get('/datasets/1/mosaic').get_data(as_text=True)
    assert json.loads(re.search(r'<script id="mosaic-config" type="application/json">(.*?)</script>',
                                view, re.S).group(1))['data']['flip_y'] is True
    brightness = client.get('/datasets/1/brightness').get_data(as_text=True)
    assert json.loads(re.search(r'<script id="brightness-config" type="application/json">(.*?)</script>',
                                brightness, re.S).group(1))['data']['flip_y'] is True
    source = dataset / 'scan.ome.zarr' / 'Mag8_Tile0_Ch488_Sh0.ome.zarr' / '1'
    array = zarr.open_array(str(source), mode='r+')
    array[0, :, :] = [[100 + row] * 8 for row in range(8)]
    mosaic._image_plane.cache_clear()
    url = '/datasets/1/mosaic/tiles/0/0/0/0/0.png?z=0&lo=0&hi=200'
    flipped = Image.open(BytesIO(client.get(url).data)).getpixel((0, 0))
    original = Image.open(BytesIO(client.get(url + '&flip_y=0').data)).getpixel((0, 0))
    assert flipped == int(107 * 255 / 200)
    assert original == int(100 * 255 / 200)
    brightness_url = '/datasets/1/brightness/tiles/0/0/0/0/0/0.png?z=0&lo=0&hi=200'
    assert Image.open(BytesIO(client.get(brightness_url).data)).getpixel((0, 0)) == flipped
    for raw_url in (
        '/datasets/1/mosaic/tiles/0/0/0/0/0.png?z=0&format=raw',
        '/datasets/1/brightness/tiles/0/0/0/0/0/0.png?z=0&format=raw',
    ):
        response = client.get(raw_url)
        assert response.mimetype == 'application/octet-stream'
        assert response.headers['Content-Encoding'] == 'deflate'
        raw = zlib.decompress(response.data)
        assert struct.unpack_from('<HH4s', raw) == (8, 8, b'<u2\0')
        pixels = np.frombuffer(raw, dtype='<u2', offset=8).reshape(8, 8)
        np.testing.assert_array_equal(pixels[:, 0], np.arange(107, 99, -1))


def test_http_save_with_remember_cookie_and_no_session_csrf(dataset, monkeypatch):
    pytest.importorskip('flask_sqlalchemy')
    from flask_login.utils import encode_cookie
    import app as app_module

    monkeypatch.setattr(app_module, 'mosaic_dataset', lambda dataset_id: SimpleNamespace(
        id=dataset_id, name='Test dataset', modality='mesospim',
        path_on_fast_store=str(dataset), path_on_hive=None, moved=False
    ))
    monkeypatch.setitem(app_module.app.config, 'TESTING', True)
    monkeypatch.setitem(app_module.app.config, 'SESSION_COOKIE_SECURE', True)
    client = app_module.app.test_client()
    client.set_cookie('remember_token', encode_cookie('CBI_Admin', app_module.app.secret_key))

    response = client.get('/datasets/1/mosaic', base_url='http://localhost')
    assert response.status_code == 200
    match = re.search(r'<script id="mosaic-config" type="application/json">(.*?)</script>',
                      response.get_data(as_text=True), re.S)
    config = json.loads(match.group(1))
    with client.session_transaction() as login_session:
        assert 'mosaic_csrf' not in login_session

    save_url = '/datasets/1/mosaic/positions/0'
    payload = {'positions_zyx': config['data']['positions_zyx']}
    wrong_token = app_module.mosaic_token_serializer().dumps(['CBI_Admin', 2, 0])
    rejected = client.post(save_url, json=payload,
                           headers={'X-CSRF-Token': wrong_token}, base_url='http://localhost')
    assert rejected.status_code == 403
    assert rejected.is_json
    assert not (dataset / 'mosaic.json').exists()

    response = client.post(save_url, json=payload,
                           headers={'X-CSRF-Token': config['csrf_token']},
                           base_url='http://localhost')
    assert response.status_code == 200
    assert (dataset / 'mosaic.json').exists()


def _registered_xml(dataset, group, stitched=True, zarr_path='scan.ome.zarr'):
    root = ET.Element('SpimData')
    sequence = ET.SubElement(root, 'SequenceDescription')
    loader = ET.SubElement(sequence, 'ImageLoader')
    ET.SubElement(loader, 'zarr', type='relative').text = zarr_path
    zgroups = ET.SubElement(loader, 'zgroups')
    setups = ET.SubElement(sequence, 'ViewSetups')
    registrations = ET.SubElement(root, 'ViewRegistrations')
    for channel_index, channel in enumerate(group['channels']):
        for tile_index, tile in enumerate(channel['tiles']):
            setup = channel_index * 4 + tile_index
            ET.SubElement(zgroups, 'zgroup', setup=str(setup), path=tile['path'].name)
            view = ET.SubElement(setups, 'ViewSetup')
            ET.SubElement(view, 'id').text = str(setup)
            ET.SubElement(view, 'size').text = '16 16 5'
            ET.SubElement(ET.SubElement(view, 'voxelSize'), 'size').text = '1 1 1'
            attributes = ET.SubElement(view, 'attributes')
            ET.SubElement(attributes, 'channel').text = str(channel_index)
            ET.SubElement(attributes, 'tile').text = str(tile_index)
            registration = ET.SubElement(registrations, 'ViewRegistration',
                                         setup=str(setup), timepoint='0')
            transform = ET.SubElement(registration, 'ViewTransform')
            ET.SubElement(transform, 'Name').text = ('Stitching Transform' if stitched
                                                      else 'Calibration')
            y, x = tile_index % 2 * 12, tile_index // 2 * 12
            z = channel_index * 2 + (tile_index == 1)
            ET.SubElement(transform, 'affine').text = (
                f'1 0 0 {x} 0 1 0 {y} 0 0 1 {int(z)}')
    path = dataset / 'scan.ome.zarr.xml'
    ET.ElementTree(root).write(path)
    return path


def test_registered_xml_discovers_matching_collection_and_all_channels(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    path = _registered_xml(dataset, group, zarr_path='missing/scan.ome.zarr')
    assert bigstitcher_registration.discover_xmls(dataset, group) == [path.name]
    positions, warnings = bigstitcher_registration.registered_positions(path.name,
                                                                         dataset, group)
    assert positions[0][1] == [1, 12, 0]
    assert positions[1][0] == [2, 0, 0]
    assert 'rounding' in warnings[0]
    assert not (dataset / 'mosaic.json').exists()
    xml = ET.parse(path)
    for size in xml.findall('./SequenceDescription/ViewSetups/ViewSetup/voxelSize/size'):
        size.text = '1 1 2'
    xml.write(path)
    scaled, _ = bigstitcher_registration.registered_positions(path.name, dataset, group)
    assert scaled[1][0] == [1, 0, 0]

    with pytest.raises(mosaic.MosaicError, match='inside the selected dataset copy'):
        bigstitcher_registration.registered_positions('../other.xml', dataset, group)
    _registered_xml(dataset, group, stitched=False)
    with pytest.raises(mosaic.MosaicError, match='Stitching Transform'):
        bigstitcher_registration.registered_positions(path.name, dataset, group)
    shutil.copytree(dataset / 'scan.ome.zarr', dataset / 'second.ome.zarr')
    xml = ET.parse(path)
    xml.find('./SequenceDescription/ImageLoader/zarr').text = 'second.ome.zarr'
    xml.write(path)
    assert bigstitcher_registration.discover_xmls(dataset, group) == []
    with pytest.raises(mosaic.MosaicError, match='different acquisition'):
        bigstitcher_registration.registered_positions(path.name, dataset, group)


def test_per_channel_positions_and_orthogonal_sampling(dataset):
    group, _ = mosaic.load_group(dataset, 0)
    positions = [[point.copy() for point in group['stage_positions']]
                 for _ in group['channels']]
    positions[0][0][0] = 2
    positions[1][0] = [3, 1, 0]
    channels = [{'name': channel['name'], 'positions_zyx': channel_positions}
                for channel, channel_positions in zip(group['channels'], positions)]
    path = mosaic.save_positions(dataset, group, positions[0], channels=channels, allow_z=True)
    saved = json.loads(path.read_text())
    assert saved['positions_zyx'] == positions[0]
    assert saved['channels'][1]['positions_zyx'] == positions[1]
    group, manifest = mosaic.load_group(dataset, 0)
    assert mosaic.channel_positions(group, manifest) == positions
    assert mosaic.view_data(dataset, group, manifest)['positions_by_channel'] == positions
    lighting = mosaic.brightness_data(group, manifest, None)
    assert lighting['positions_by_channel'] == positions
    assert lighting['z_ranges'][1][0] == 0  # the remaining tiles start at stage Z
    from virtual_mesospim.config import load_mosaic_configs
    configs = load_mosaic_configs(path)
    assert configs[1].positions_zyx == tuple(map(tuple, positions[1]))
    assert Image.open(BytesIO(mosaic.render_patch(
        group, 0, 1, 0, 0, 2, 0, 200,
        positions_by_channel=positions))).getpixel((0, 0)) == 127
    assert Image.open(BytesIO(mosaic.render_patch(
        group, 0, 1, 0, 0, 0, 0, 200,
        positions_by_channel=positions))).getpixel((0, 0)) == 0
    assert mosaic.render_patch(group, 0, 1, 0, 0, 0, None, None,
                               positions_by_channel=positions, raw=True) == struct.pack(
                                   '<HH4s', 16, 16, b'')

    source = group['channels'][1]['tiles'][0]['path'] / '0'
    array = zarr.open_array(str(source), mode='r+')
    for z in range(5):
        array[z, :, :] = 20 * z + 2 * np.arange(16)[:, None] + np.arange(16)
    yz = mosaic.render_orthogonal_patch(group, positions, 'yz', 3, 1, 0, 1,
                                        0, 0, 0, 255)
    xz = mosaic.render_orthogonal_patch(group, positions, 'xz', 3, 1, 0, 1,
                                        0, 0, 0, 255)
    assert Image.open(BytesIO(yz)).getpixel((1, 4)) == 85  # local z=4, y=1, x=3
    assert Image.open(BytesIO(xz)).getpixel((3, 4)) == 87  # local z=4, y=2, x=3
    yz_raw = mosaic.render_orthogonal_patch(group, positions, 'yz', 3, 1, 0, 1,
                                            0, 0, None, None, raw=True)
    assert struct.unpack_from('<HH4s', yz_raw) == (16, 5, b'<u2\0')
    assert np.frombuffer(yz_raw, dtype='<u2', offset=8).reshape(5, 16)[4, 1] == 85
    flipped = mosaic.render_orthogonal_patch(group, positions, 'yz', 3, 1, 0, 1,
                                             0, 0, 0, 255, flip_x=True, flip_y=True)
    assert Image.open(BytesIO(flipped)).getpixel((1, 4)) == 120  # z=4, y=14, x=12
    with pytest.raises(mosaic.MosaicError, match='does not intersect'):
        mosaic.render_orthogonal_patch(group, positions, 'yz', 20, 1, 0, 1,
                                       0, 0, 0, 255)
    for channel in group['channels']:
        for tile in channel['tiles']:
            tile['levels'][0]['scale'][0] = 2
            tile['levels'][1]['scale'][0] = 4
    view = mosaic.view_data(dataset, group, manifest)
    assert view['z_aspect_y'] == 2
    assert view['tiles_by_channel'][1][0]['levels'][-1]['yz_height'] == 10
    doubled = mosaic.render_orthogonal_patch(group, positions, 'yz', 3, 1, 0, 1,
                                             0, 0, 0, 255)
    assert Image.open(BytesIO(doubled)).size == (16, 10)
    assert Image.open(BytesIO(doubled)).getpixel((1, 4)) == 45
    saved['channels'][1]['positions_zyx'].pop()
    path.write_text(json.dumps(saved))
    assert mosaic.load_group(dataset, 0)[1] is None


def test_bigstitcher_preview_route_then_save_tuned_channels(dataset, monkeypatch):
    pytest.importorskip('flask_sqlalchemy')
    import app as app_module

    group, _ = mosaic.load_group(dataset, 0)
    _registered_xml(dataset, group)
    monkeypatch.setattr(app_module, 'mosaic_dataset', lambda dataset_id: SimpleNamespace(
        id=dataset_id, name='Test dataset', modality='mesospim',
        path_on_fast_store=str(dataset), path_on_hive=None, moved=False))
    monkeypatch.setitem(app_module.app.config, 'TESTING', True)
    monkeypatch.setitem(app_module.app.config, 'SESSION_COOKIE_SECURE', False)
    client = app_module.app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = 'CBI_Admin'
        session['_fresh'] = True
    page = client.get('/datasets/1/mosaic').get_data(as_text=True)
    config = json.loads(re.search(r'<script id="mosaic-config" type="application/json">(.*?)</script>',
                                  page, re.S).group(1))
    assert 'id="plane"' in page and 'id="channel"' in page
    assert 'id="load-bigstitcher"' in page
    assert client.get(config['xmls_url']).json['xmls'] == ['scan.ome.zarr.xml']
    assert client.post(config['preview_url'], json={'xml': 'scan.ome.zarr.xml'}).status_code == 403
    assert client.post(config['preview_url'], json={'xml': '../outside.xml'},
                       headers={'X-CSRF-Token': config['csrf_token']}).status_code == 400
    preview = client.post(config['preview_url'], json={'xml': 'scan.ome.zarr.xml'},
                          headers={'X-CSRF-Token': config['csrf_token']})
    assert preview.status_code == 200
    assert not (dataset / 'mosaic.json').exists()
    positions = preview.json['positions_by_channel']
    positions[0][1][0] += 1
    positions[1][0][1] += 1
    payload = {'positions_zyx': positions[0], 'channels': [
        {'name': name, 'positions_zyx': channel}
        for name, channel in zip(config['data']['channels'], positions)]}
    saved = client.post(config['save_url'], json=payload,
                        headers={'X-CSRF-Token': config['csrf_token']})
    assert saved.status_code == 200
    assert mosaic.channel_positions(*mosaic.load_group(dataset, 0)) == positions
    lighting_url = '/datasets/1/brightness/tiles/0/1/0/1/0/0.png?lo=0&hi=200'
    assert client.get(lighting_url + '&z=0').status_code == 400
    assert client.get(lighting_url + '&z=2').status_code == 200
    yz_url = '/datasets/1/mosaic/tiles/0/0/1/0/0.png?plane=yz&section=1&channel=1&lo=0&hi=200'
    assert Image.open(BytesIO(client.get(yz_url).data)).size == (16, 5)
    assert client.get(yz_url + '&p_z=3&p_y=0&p_x=9').status_code == 400
    assert client.get(yz_url + '&p_z=3&p_y=0&p_x=0').status_code == 200
