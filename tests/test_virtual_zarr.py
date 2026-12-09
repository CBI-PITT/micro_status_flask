import asyncio
import base64
import json
import re
import shutil
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote, urlparse

import httpx
import pytest
import zarr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'micro_status_flask'))
import mosaic


def _zarr_supports_v3():
    try:
        zarr.open_group(zarr.storage.MemoryStore(), mode='w', zarr_format=3)
    except TypeError:
        return False
    return True


needs_zarr_v3 = pytest.mark.skipif(not _zarr_supports_v3(),
                                   reason='OME-Zarr 0.5 tiles need zarr-python 3')


def _write_tiles(tmp_path, zarr_format):
    """Two-channel four-tile acquisitions with identical geometry per format."""
    acquisition = tmp_path / 'scan.ome.zarr'
    acquisition.mkdir()
    for channel in ('488', '561'):
        for number in range(4):
            tile = acquisition / f'Mag8_Tile{number}_Ch{channel}_Sh0.ome.zarr'
            try:
                group = zarr.open_group(str(tile), mode='w', zarr_format=zarr_format)
            except TypeError:
                group = zarr.open_group(str(tile), mode='w')
            y, x = -12 * (number % 2), -12 * (number // 2)
            levels = []
            for i, (shape, scale) in enumerate((((5, 16, 16), (1, 1, 1)),
                                                 ((3, 8, 8), (2, 2, 2)))):
                create_array = (group.create_dataset if hasattr(group, 'create_dataset')
                                else group.create_array)
                extra = {'dimension_names': list('zyx')} if zarr_format == 3 else {}
                array = create_array(str(i), shape=shape, dtype='uint16',
                                     chunks=(2, 8, 8), **extra)
                for z in range(shape[0]):
                    array[z, :, :] = (number + 1) * 100 + z * 10 * scale[0]
                levels.append({'path': str(i), 'coordinateTransformations': [
                    {'type': 'scale', 'scale': list(scale)},
                    {'type': 'translation', 'translation': [0, y, x]},
                ]})
            if zarr_format == 3:
                group.attrs['ome'] = {
                    'version': '0.5',
                    'multiscales': [{
                        'axes': [{'name': axis, 'type': 'space'} for axis in 'zyx'],
                        'datasets': levels,
                    }],
                }
            else:
                group.attrs['multiscales'] = [{
                    'version': '0.4',
                    'axes': [{'name': axis, 'type': 'space'} for axis in 'zyx'],
                    'datasets': levels,
                }]
    return tmp_path


def _zero_stage_translations(acquisition):
    for tile in acquisition.glob('*.ome.zarr/.zattrs'):
        attrs = json.loads(tile.read_text())
        for level in attrs['multiscales'][0]['datasets']:
            for transform in level['coordinateTransformations']:
                if transform['type'] == 'translation':
                    transform['translation'] = [0, 0, 0]
        tile.write_text(json.dumps(attrs))
    mosaic._cached_group.cache_clear()


@pytest.fixture
def dataset(tmp_path):
    return _write_tiles(tmp_path, 2)


@pytest.fixture
def v3_dataset(tmp_path):
    return _write_tiles(tmp_path, 3)


class _FakeQuery:
    def __init__(self, item):
        self._item = item

    def get_or_404(self, dataset_id):
        return self._item

    def order_by(self, *args, **kwargs):
        return self

    def all(self):
        return [SimpleNamespace(id=3, name='Doe')]


def _app_client(dataset, monkeypatch):
    pytest.importorskip('flask_sqlalchemy')
    import app as app_module

    stub = SimpleNamespace(id=1, name='Test dataset', modality='mesospim',
                           path_on_fast_store=str(dataset), path_on_hive=None,
                           moved=False)
    monkeypatch.setattr(app_module, 'mosaic_dataset', lambda dataset_id: stub)
    monkeypatch.setattr(app_module, 'Dataset', SimpleNamespace(query=_FakeQuery(stub)))
    monkeypatch.setattr(app_module, 'PI',
                        SimpleNamespace(query=_FakeQuery(None), name='name'))
    monkeypatch.setattr(app_module, 'CLNumber',
                        SimpleNamespace(query=_FakeQuery(None), name='name'))
    monkeypatch.setattr(app_module.settings, 'VIRTUAL_ZARR_SERVICE_PATH', '/virtual-zarr')
    monkeypatch.setattr(app_module.settings, 'FASTSTORE_ACQUISITION_FOLDER',
                        str(dataset.parent) + '/')
    monkeypatch.setitem(app_module.app.config, 'TESTING', True)
    monkeypatch.setitem(app_module.app.config, 'SESSION_COOKIE_SECURE', False)
    return app_module, app_module.app.test_client()


@pytest.fixture
def app_client(dataset, monkeypatch):
    return _app_client(dataset, monkeypatch)


@pytest.fixture
def v3_app_client(v3_dataset, monkeypatch):
    return _app_client(v3_dataset, monkeypatch)


def _login(client):
    with client.session_transaction() as login_session:
        login_session['_user_id'] = 'CBI_Admin'
        login_session['_fresh'] = True


def test_edit_page_shows_button(app_client):
    app_module, client = app_client
    _login(client)
    html = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'View virtually stitched tiles' in html
    match = re.search(r'name="token" value="([^"]+)"', html)
    assert match
    assert app_module.virtual_zarr_token_serializer().loads(match.group(1)) == [
        'CBI_Admin', 1, 'faststore_raw']


def test_open_requires_valid_token(app_client):
    app_module, client = app_client
    _login(client)
    url = '/datasets/1/virtual_stitched'
    assert client.post(url).status_code == 403
    assert client.post(url, data={'token': 'not-a-token'}).status_code == 403
    wrong_dataset = app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 2])
    assert client.post(url, data={'token': wrong_dataset}).status_code == 403
    wrong_user = app_module.virtual_zarr_token_serializer().dumps(['Someone', 1])
    assert client.post(url, data={'token': wrong_user}).status_code == 403


def test_open_creates_manifest_and_redirects(app_client, dataset):
    app_module, client = app_client
    _login(client)
    response = client.post(
        '/datasets/1/virtual_stitched',
        data={'token': app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])})
    assert response.status_code == 302
    location = response.headers['Location']
    parsed = urlparse(location)
    assert parsed.path == '/virtual-zarr/datasets/1/viewer'
    assert not parsed.netloc
    token = parse_qs(parsed.query)['token'][0]
    encoded, _ = token.split('.', 1)
    dataset_id, expiry, path = base64.urlsafe_b64decode(encoded.encode()).decode().split('|', 2)
    assert dataset_id == '1'
    assert path == str(dataset)
    assert int(expiry) > time.time()

    group, _ = mosaic.load_group(dataset, 0)
    manifest = json.loads((dataset / 'mosaic.json').read_text())
    assert manifest['positions_zyx'] == group['stage_positions']
    assert [entry['name'] for entry in manifest['channels']] == ['Ch488', 'Ch561']


def test_open_does_not_replace_mismatched_manifest(app_client, dataset):
    app_module, client = app_client
    group, _ = mosaic.load_group(dataset, 0)
    path = mosaic.save_positions(dataset, group, group['stage_positions'])
    data = json.loads(path.read_text())
    data['channels'][0]['tiles'][0] = '../somewhere-else.ome.zarr'
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    _login(client)
    response = client.post(
        '/datasets/1/virtual_stitched',
        data={'token': app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])},
        follow_redirects=True)
    assert response.status_code == 200
    assert 'left unchanged' in response.get_data(as_text=True)
    assert path.read_bytes() == before


def test_prepare_virtual_mosaic_rejects_mismatched_manifest(dataset):
    import app as app_module

    group, _ = mosaic.load_group(dataset, 0)
    path = mosaic.save_positions(dataset, group, group['stage_positions'])
    data = json.loads(path.read_text())
    data['channels'][0]['tiles'][0] = '../somewhere-else.ome.zarr'
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    stub = SimpleNamespace(path_on_fast_store=str(dataset), path_on_hive=None, moved=False)
    with pytest.raises(mosaic.MosaicError, match='left unchanged'):
        app_module.prepare_virtual_mosaic(stub)
    assert path.read_bytes() == before


def test_imaris_export_does_not_overwrite_mismatched_manifest(
        app_client, dataset, monkeypatch):
    app_module, client = app_client
    group, _ = mosaic.load_group(dataset, 0)
    path = mosaic.save_positions(dataset, group, group['stage_positions'])
    data = json.loads(path.read_text())
    data['channels'][0]['tiles'][0] = '../somewhere-else.ome.zarr'
    path.write_text(json.dumps(data))
    before = path.read_bytes()

    def fail(*args, **kwargs):
        pytest.fail('A mismatched manifest must not submit an Imaris export')

    monkeypatch.setattr(app_module.subprocess, 'run', fail)
    _login(client)
    token = app_module.imaris_export_token_serializer().dumps(['CBI_Admin', 1])
    response = client.post('/datasets/1/export_imaris', data={'token': token},
                           follow_redirects=True)
    assert response.status_code == 200
    assert 'left unchanged' in response.get_data(as_text=True)
    assert path.read_bytes() == before


def test_saved_flip_y_changes_virtual_pixels_without_moving_tiles(dataset):
    from virtual_mesospim import VirtualMosaic
    from virtual_mesospim.config import load_mosaic_configs

    group, _ = mosaic.load_group(dataset, 0)
    source = group['channels'][0]['tiles'][0]['path'] / '0'
    tile = zarr.open_array(str(source), mode='r+')
    tile[0, :, :] = [[row] * 16 for row in range(16)]
    positions = group['stage_positions']
    path = mosaic.save_positions(dataset, group, positions)
    before = VirtualMosaic(load_mosaic_configs(path)[0])
    first = before.compose_chunk(0, (0, 0, 0))

    mosaic.save_positions(dataset, group, positions, flip_y=True)
    after = VirtualMosaic(load_mosaic_configs(path)[0])
    flipped = after.compose_chunk(0, (0, 0, 0))
    assert after.levels[0].origins_zyx == before.levels[0].origins_zyx
    assert first[0, 0, 0] == 0
    assert flipped[0, 0, 0] == 15
    assert tile[0, 0, 0] == 0


def test_flask_link_opens_mounted_viewer_and_serves_chunks(app_client):
    from server import create_asgi_app

    app_module, flask_client = app_client
    _login(flask_client)
    form_token = app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])
    launched = flask_client.post('/datasets/1/virtual_stitched',
                                 data={'token': form_token})
    assert launched.status_code == 302

    async def check():
        transport = httpx.ASGITransport(app=create_asgi_app(app_module.app))
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            viewer = await client.get(launched.headers['Location'])
            assert viewer.status_code == 302
            assert viewer.headers['location'].startswith('/virtual-zarr/v/viewer/')
            state = json.loads(unquote(viewer.headers['location'].split('#!', 1)[1]))
            source = state['layers'][0]['source']
            assert source.startswith('http://test/virtual-zarr/t/')
            store = source.removesuffix('/|zarr3:')
            metadata = await client.get(f'{store}/zarr.json')
            assert metadata.status_code == 200
            assert metadata.json()['zarr_format'] == 3
            assert (await client.get(f'{store}/0/c/0/0/0')).status_code == 200

    asyncio.run(check())


@needs_zarr_v3
def test_edit_page_shows_button_v3(v3_app_client):
    app_module, client = v3_app_client
    _login(client)
    html = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'View virtually stitched tiles' in html
    match = re.search(r'name="token" value="([^"]+)"', html)
    assert match
    assert app_module.virtual_zarr_token_serializer().loads(match.group(1)) == [
        'CBI_Admin', 1, 'faststore_raw']


@needs_zarr_v3
def test_open_v3_creates_manifest_and_redirects(v3_app_client, v3_dataset):
    app_module, client = v3_app_client
    _login(client)
    response = client.post(
        '/datasets/1/virtual_stitched',
        data={'token': app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])})
    assert response.status_code == 302
    location = response.headers['Location']
    parsed = urlparse(location)
    assert parsed.path == '/virtual-zarr/datasets/1/viewer'
    assert not parsed.netloc

    group, _ = mosaic.load_group(v3_dataset, 0)
    manifest = json.loads((v3_dataset / 'mosaic.json').read_text())
    assert manifest['positions_zyx'] == group['stage_positions']
    assert [entry['name'] for entry in manifest['channels']] == ['Ch488', 'Ch561']


@needs_zarr_v3
def test_v3_link_serves_chunks_from_v3_sources(v3_app_client):
    from server import create_asgi_app

    app_module, flask_client = v3_app_client
    _login(flask_client)
    form_token = app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])
    launched = flask_client.post('/datasets/1/virtual_stitched',
                                 data={'token': form_token})
    assert launched.status_code == 302

    async def check():
        transport = httpx.ASGITransport(app=create_asgi_app(app_module.app))
        async with httpx.AsyncClient(transport=transport, base_url='http://test') as client:
            viewer = await client.get(launched.headers['Location'])
            assert viewer.status_code == 302
            assert viewer.headers['location'].startswith('/virtual-zarr/v/viewer/')
            state = json.loads(unquote(viewer.headers['location'].split('#!', 1)[1]))
            source = state['layers'][0]['source']
            store = source.removesuffix('/|zarr3:')
            metadata = await client.get(f'{store}/zarr.json')
            assert metadata.status_code == 200
            assert metadata.json()['zarr_format'] == 3
            assert (await client.get(f'{store}/0/c/0/0/0')).status_code == 200

    asyncio.run(check())


def test_open_reuses_matching_manifest(app_client, dataset):
    app_module, client = app_client
    group, _ = mosaic.load_group(dataset, 0)
    positions = [position.copy() for position in group['stage_positions']]
    positions[1][1] += 5
    mosaic.save_positions(dataset, group, positions)
    before = (dataset / 'mosaic.json').read_text()
    _login(client)
    client.post('/datasets/1/virtual_stitched',
                data={'token': app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])})
    assert (dataset / 'mosaic.json').read_text() == before


def test_decon_virtual_view_reuses_manifest_with_zeroed_stage(tmp_path, monkeypatch):
    fast = tmp_path / 'fast' / 'dataset'
    decon = fast / 'decon'
    decon.mkdir(parents=True)
    _write_tiles(decon, 2)
    group, _ = mosaic.load_group(decon, 0)
    positions = [position.copy() for position in group['stage_positions']]
    positions[1][2] += 3
    path = mosaic.save_positions(decon, group, positions)
    original = path.read_text()
    _zero_stage_translations(decon / 'scan.ome.zarr')

    app_module, client = _app_client(fast, monkeypatch)
    _login(client)
    response = client.post('/datasets/1/virtual_stitched', data={
        'copy': 'faststore_decon',
        'token': app_module.virtual_zarr_token_serializer().dumps(
            ['CBI_Admin', 1, 'faststore_decon']),
    })
    assert response.status_code == 302
    assert urlparse(response.headers['Location']).path == '/virtual-zarr/datasets/1/viewer'
    assert path.read_text() == original
    assert not (fast / 'mosaic.json').exists()
    aligned = client.get('/datasets/1/mosaic?copy=faststore_decon')
    assert aligned.status_code == 200
    config = json.loads(re.search(
        r'<script id="mosaic-config" type="application/json">(.*?)</script>',
        aligned.get_data(as_text=True), re.S).group(1))
    assert config['data']['saved'] is True
    assert config['data']['positions_zyx'] == positions


def test_open_uses_manifest_acquisition(app_client, dataset):
    app_module, client = app_client
    shutil.copytree(dataset / 'scan.ome.zarr', dataset / 'second.ome.zarr')
    second, _ = mosaic.load_group(dataset, 1)
    second_positions = [position.copy() for position in second['stage_positions']]
    second_positions[2][2] += 7
    mosaic.save_positions(dataset, second, second_positions)
    _login(client)
    client.post('/datasets/1/virtual_stitched',
                data={'token': app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])})
    manifest = json.loads((dataset / 'mosaic.json').read_text())
    assert manifest['positions_zyx'] == second_positions


def test_imaris_manifest_preparation_reuses_saved_acquisition(dataset):
    import app as app_module

    shutil.copytree(dataset / 'scan.ome.zarr', dataset / 'second.ome.zarr')
    group, _ = mosaic.load_group(dataset, 1)
    positions = [position.copy() for position in group['stage_positions']]
    positions[2][2] += 7
    mosaic.save_positions(dataset, group, positions)
    before = (dataset / 'mosaic.json').read_text()
    stub = SimpleNamespace(path_on_fast_store=str(dataset), path_on_hive=None, moved=False)
    root, selected = app_module.prepare_virtual_mosaic(stub)
    assert root == dataset
    assert selected['name'] == 'second.ome.zarr'
    assert (dataset / 'mosaic.json').read_text() == before


def test_manifest_acquisition_is_selected_after_unusable_stage_grid(dataset):
    import app as app_module

    group, _ = mosaic.load_group(dataset, 0)
    path = mosaic.save_positions(dataset, group, group['stage_positions'])
    original = path.read_text()
    other = dataset / 'earlier.ome.zarr'
    shutil.copytree(dataset / 'scan.ome.zarr', other)
    _zero_stage_translations(other)

    stub = SimpleNamespace(path_on_fast_store=str(dataset), path_on_hive=None, moved=False)
    root, selected = app_module.prepare_virtual_mosaic(stub)
    assert root == dataset
    assert selected['name'] == 'scan.ome.zarr'
    assert path.read_text() == original


def test_imaris_manifest_preparation_creates_stage_positions(dataset):
    import app as app_module

    stub = SimpleNamespace(path_on_fast_store=str(dataset), path_on_hive=None, moved=False)
    root, group = app_module.prepare_virtual_mosaic(stub)
    assert root == dataset
    assert json.loads((dataset / 'mosaic.json').read_text())['positions_zyx'] == group['stage_positions']


def test_open_without_tiles_redirects_with_flash(tmp_path, monkeypatch):
    pytest.importorskip('flask_sqlalchemy')
    import app as app_module

    empty = tmp_path / 'empty'
    empty.mkdir()
    stub = SimpleNamespace(id=1, name='Test dataset', modality='mesospim',
                           path_on_fast_store=str(empty), path_on_hive=None, moved=False)
    monkeypatch.setattr(app_module, 'mosaic_dataset', lambda dataset_id: stub)
    monkeypatch.setattr(app_module, 'Dataset', SimpleNamespace(query=_FakeQuery(stub)))
    monkeypatch.setattr(app_module, 'PI',
                        SimpleNamespace(query=_FakeQuery(None), name='name'))
    monkeypatch.setattr(app_module.settings, 'VIRTUAL_ZARR_SERVICE_PATH', '/virtual-zarr')
    monkeypatch.setitem(app_module.app.config, 'TESTING', True)
    monkeypatch.setitem(app_module.app.config, 'SESSION_COOKIE_SECURE', False)
    client = app_module.app.test_client()
    _login(client)
    response = client.post(
        '/datasets/1/virtual_stitched',
        data={'token': app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])})
    assert response.status_code == 302
    assert '/datasets/1/edit' in response.headers['Location']
    html = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'No MesoSPIM OME-Zarr' in html


def test_open_non_mesospim_404(dataset, monkeypatch):
    pytest.importorskip('flask_sqlalchemy')
    import app as app_module

    def not_found(dataset_id):
        from werkzeug.exceptions import abort
        abort(404)

    stub = SimpleNamespace(id=1, name='Test dataset', modality='rscm',
                           path_on_fast_store=str(dataset), path_on_hive=None, moved=False)
    monkeypatch.setattr(app_module, 'mosaic_dataset', not_found)
    monkeypatch.setattr(app_module.settings, 'VIRTUAL_ZARR_SERVICE_PATH', '/virtual-zarr')
    monkeypatch.setitem(app_module.app.config, 'TESTING', True)
    monkeypatch.setitem(app_module.app.config, 'SESSION_COOKIE_SECURE', False)
    client = app_module.app.test_client()
    _login(client)
    response = client.post(
        '/datasets/1/virtual_stitched',
        data={'token': app_module.virtual_zarr_token_serializer().dumps(['CBI_Admin', 1])})
    assert response.status_code == 404


def test_copy_tools_use_only_the_selected_root(tmp_path, monkeypatch):
    fast_base = tmp_path / 'fast'
    hive_base = tmp_path / 'hive'
    fast = fast_base / 'dataset'
    hive = hive_base / 'dataset'
    for root in (fast, hive, fast / 'decon', hive / 'decon'):
        root.mkdir(parents=True)
        _write_tiles(root, 2)

    app_module, client = _app_client(fast, monkeypatch)
    monkeypatch.setattr(app_module.settings, 'HIVE_ACQUISITION_FOLDER', str(hive_base) + '/')
    stub = app_module.Dataset.query._item
    stub.path_on_hive = str(hive)
    stub.moved = True
    stub.moving = False
    _login(client)

    edit = client.get('/datasets/1/edit').get_data(as_text=True)
    for key in ('faststore_raw', 'hive_raw', 'faststore_decon', 'hive_decon'):
        assert f'data-dataset-copy="{key}"' in edit
        assert f'copy={key}' in edit
    assert re.search(r'id="tab-hive_raw"[^>]+aria-selected="true"', edit)
    assert edit.count('View virtually stitched tiles') == 4
    assert edit.count('Restart Processing') == 1
    assert edit.count('Move To Hive') == 1

    response = client.get('/datasets/1/mosaic?copy=faststore_decon')
    config = json.loads(re.search(
        r'<script id="mosaic-config" type="application/json">(.*?)</script>',
        response.get_data(as_text=True), re.S).group(1))
    assert config['copy'] == 'faststore_decon'
    assert config['save_url'].endswith('?copy=faststore_decon')
    positions = config['data']['positions_zyx']
    wrong_copy = client.post('/datasets/1/mosaic/positions/0?copy=hive_decon',
                             json={'positions_zyx': positions},
                             headers={'X-CSRF-Token': config['csrf_token']})
    assert wrong_copy.status_code == 403
    assert client.get('/datasets/1/mosaic/tiles/0/0/0/0/0.png'
                      '?z=2&lo=0&hi=200&copy=faststore_decon').status_code == 200
    assert client.post(config['save_url'], json={'positions_zyx': positions},
                       headers={'X-CSRF-Token': config['csrf_token']}).status_code == 200
    assert (fast / 'decon' / 'mosaic.json').exists()
    assert not (fast / 'mosaic.json').exists()
    assert not (hive / 'decon' / 'mosaic.json').exists()

    response = client.get('/datasets/1/brightness?copy=hive_raw')
    config = json.loads(re.search(
        r'<script id="brightness-config" type="application/json">(.*?)</script>',
        response.get_data(as_text=True), re.S).group(1))
    assert config['copy'] == 'hive_raw'
    assert client.get('/datasets/1/brightness/tiles/0/0/0/0/0/0.png'
                      '?z=2&lo=0&hi=200&copy=hive_raw').status_code == 200
    channels = [{'name': name, 'gains': [1.0] * 4} for name in config['data']['channels']]
    assert client.post(config['save_url'], json={'channels': channels},
                       headers={'X-CSRF-Token': config['csrf_token']}).status_code == 200
    assert (hive / 'gain.json').exists()
    assert not (fast / 'gain.json').exists()

    token = app_module.virtual_zarr_token_serializer().dumps(
        ['CBI_Admin', 1, 'hive_decon'])
    assert client.post('/datasets/1/virtual_stitched',
                       data={'token': token, 'copy': 'faststore_decon'}).status_code == 403
    opened = client.post('/datasets/1/virtual_stitched',
                         data={'token': token, 'copy': 'hive_decon'})
    encoded = parse_qs(urlparse(opened.headers['Location']).query)['token'][0].split('.', 1)[0]
    assert base64.urlsafe_b64decode(encoded).decode().split('|', 2)[2] == str(hive / 'decon')
    assert (hive / 'decon' / 'mosaic.json').exists()
    assert not (hive / 'mosaic.json').exists()


def test_restore_faststore_decon_after_move(tmp_path, monkeypatch):
    fast_base = tmp_path / 'fast'
    fast_base.mkdir()
    fast = fast_base / 'dataset'
    trash_base = tmp_path / 'trash'
    trashed_decon = trash_base / 'dataset' / 'decon'
    trashed_decon.mkdir(parents=True)
    _write_tiles(trashed_decon, 2)

    app_module, client = _app_client(fast, monkeypatch)
    monkeypatch.setattr(app_module.settings, 'DECON_TRASH_LOCATION', str(trash_base))
    stub = app_module.Dataset.query._item
    stub.moving = False
    _login(client)
    token = app_module.restore_decon_token_serializer().dumps(
        ['CBI_Admin', 1, 'scan.ome.zarr'])
    route = '/datasets/1/restore_decon'
    data = {'token': token, 'acquisition': 'scan.ome.zarr'}
    assert client.post(route, data={'acquisition': 'scan.ome.zarr'}).status_code == 403

    edit = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'Decon in FastStore trash' in edit
    assert 'Restore to FastStore' in edit
    assert 'disabled' in edit
    assert 'Wait for the dataset move' in client.post(
        route, data=data, follow_redirects=True).get_data(as_text=True)
    assert not fast.exists()

    stub.moved = True
    stub.moving = True
    assert 'Wait for the dataset move' in client.post(
        route, data=data, follow_redirects=True).get_data(as_text=True)
    stub.moving = False
    assert client.post(route, data={'token': token, 'acquisition': 'other.ome.zarr'}).status_code == 403
    traversal = '../scan.ome.zarr'
    traversal_token = app_module.restore_decon_token_serializer().dumps(
        ['CBI_Admin', 1, traversal])
    assert 'no longer in FastStore trash' in client.post(
        route, data={'token': traversal_token, 'acquisition': traversal},
        follow_redirects=True).get_data(as_text=True)
    response = client.post(route, data=data, follow_redirects=True)
    assert 'Restored decon acquisition' in response.get_data(as_text=True)
    assert (fast / 'decon' / 'scan.ome.zarr').is_dir()
    assert not (trashed_decon / 'scan.ome.zarr').exists()
    assert stub.moved is True
    assert 'data-dataset-copy="faststore_decon"' in response.get_data(as_text=True)
    assert 'data-dataset-copy="faststore_raw"' not in response.get_data(as_text=True)
    assert 'View virtually stitched tiles' in response.get_data(as_text=True)

    _write_tiles(trashed_decon, 2)
    conflict = client.post(route, data=data, follow_redirects=True).get_data(as_text=True)
    assert 'already exists' in conflict
    assert (trashed_decon / 'scan.ome.zarr').is_dir()


def test_imaris_export_scopes_job_to_selected_copy(tmp_path, monkeypatch):
    fast_base = tmp_path / 'fast'
    fast = fast_base / 'dataset'
    decon = fast / 'decon'
    decon.mkdir(parents=True)
    _write_tiles(decon, 2)
    app_module, client = _app_client(fast, monkeypatch)
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return __import__('subprocess').CompletedProcess(
            args, 0, '' if args[0] == 'squeue' else '12345\n', '')

    monkeypatch.setattr(app_module.subprocess, 'run', run)
    _login(client)
    token = app_module.imaris_export_token_serializer().dumps(
        ['CBI_Admin', 1, 'faststore_decon'])
    assert client.post('/datasets/1/export_imaris',
                       data={'copy': 'faststore_raw', 'token': token}).status_code == 403
    result = client.post('/datasets/1/export_imaris',
                         data={'copy': 'faststore_decon', 'token': token},
                         follow_redirects=True)
    assert 'SLURM job 12345' in result.get_data(as_text=True)
    assert '--name=imaris_00001_faststore_decon' in calls[0]
    assert '--job-name=imaris_00001_faststore_decon' in calls[1]
    log_pattern = decon / 'virtual_ims' / 'imaris_00001_faststore_decon_%j.log'
    assert f'--output={log_pattern}' in calls[1]
    assert f'--error={log_pattern}' in calls[1]
    assert log_pattern.parent.is_dir()
    assert Path(calls[1][-1]).parent == decon / 'virtual_ims'
    script = Path(calls[1][-1]).read_text()
    assert str(decon / 'mosaic.json') in script
    assert str(decon / 'virtual_ims' / 'scan__Ch488-Ch561__L0.ims') in script
    assert '--level 0 --channel-indices 0,1' in script
    assert "--zero-tile-indices ''" in script
    assert not (fast / 'mosaic.json').exists()


def test_imaris_settings_page_defaults_and_submits_selected_export(
        app_client, dataset, monkeypatch):
    app_module, client = app_client
    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return __import__('subprocess').CompletedProcess(
            args, 0, '' if args[0] == 'squeue' else '12345\n', '')

    monkeypatch.setattr(app_module.subprocess, 'run', run)
    _login(client)
    response = client.get('/datasets/1/imaris_export?copy=faststore_raw')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'imaris_export.js' in html
    assert 'value="0" selected' in html and 'value="1"' in html
    assert html.count('name="channels"') == 2
    assert html.count('name="channels" value=') == 2
    assert 'name="zero_tiles"' in html
    assert not (dataset / 'mosaic.json').exists()
    config = json.loads(re.search(
        r'<script id="imaris-config" type="application/json">(.*?)</script>',
        html, re.S).group(1))
    assert config['data']['channels'] == ['Ch488', 'Ch561']
    assert config['data']['z_count'] == 5
    assert config['copy'] == 'faststore_raw'
    assert client.get('/datasets/1/brightness/tiles/0/1/0/0/0/0.png'
                      '?z=2&lo=0&hi=500&copy=faststore_raw').status_code == 200

    token = re.search(r'name="token" value="([^"]+)"', html).group(1)
    assert app_module.imaris_export_token_serializer().loads(token) == [
        'CBI_Admin', 1, 'faststore_raw', 0]
    form = {'copy': 'faststore_raw', 'acquisition': '0', 'token': token,
            'settings': '1', 'channels': ['1'], 'level': '1', 'zero_tiles': '[0, 2]'}
    assert client.post('/datasets/1/export_imaris', data={**form, 'copy': 'hive_raw'}).status_code == 403
    result = client.post('/datasets/1/export_imaris', data=form, follow_redirects=True)
    assert 'SLURM job 12345' in result.get_data(as_text=True)
    script = Path(calls[1][-1]).read_text()
    assert str(dataset / 'virtual_ims' / 'scan__Ch561__L1.ims') in script
    assert '--level 1 --channel-indices 1' in script
    assert '--zero-tile-indices 0,2' in script
    assert (dataset / 'mosaic.json').is_file()
    assert not (dataset / 'imaris_export_settings.json').exists()
    assert 'checked' in client.get('/datasets/1/imaris_export?copy=faststore_raw').get_data(as_text=True)


def test_imaris_page_uses_matching_manifest_and_binds_acquisition(
        app_client, dataset, monkeypatch):
    app_module, client = app_client
    shutil.copytree(dataset / 'scan.ome.zarr', dataset / 'second.ome.zarr')
    group, _ = mosaic.load_group(dataset, 1)
    manifest = mosaic.save_positions(dataset, group, group['stage_positions'])
    original = manifest.read_bytes()
    monkeypatch.setattr(app_module.subprocess, 'run',
                        lambda *args, **kwargs: pytest.fail('Mismatched acquisition queued a job'))
    _login(client)
    response = client.get('/datasets/1/imaris_export?copy=faststore_raw')
    html = response.get_data(as_text=True)
    config = json.loads(re.search(
        r'<script id="imaris-config" type="application/json">(.*?)</script>',
        html, re.S).group(1))
    assert config['acquisition'] == 1
    token = re.search(r'name="token" value="([^"]+)"', html).group(1)
    form = {'copy': 'faststore_raw', 'acquisition': '0', 'token': token,
            'settings': '1', 'channels': ['0'], 'level': '0', 'zero_tiles': '[]'}
    assert client.post('/datasets/1/export_imaris', data=form).status_code == 403

    wrong = client.get('/datasets/1/imaris_export?copy=faststore_raw&acquisition=0')
    assert 'does not match this acquisition' in wrong.get_data(as_text=True)
    wrong_token = re.search(r'name="token" value="([^"]+)"', wrong.get_data(as_text=True)).group(1)
    result = client.post('/datasets/1/export_imaris',
                         data={**form, 'token': wrong_token}, follow_redirects=True)
    assert 'left unchanged' in result.get_data(as_text=True)
    assert manifest.read_bytes() == original


@pytest.mark.parametrize('invalid', [
    {'channels': []}, {'channels': ['0', '0']}, {'channels': ['2']},
    {'level': '2'}, {'level': '-1'}, {'zero_tiles': '[4]'},
    {'zero_tiles': '[true]'}, {'zero_tiles': '[1, 1]'},
    {'zero_tiles': 'not-json'},
])
def test_imaris_rejects_invalid_settings_before_writing_manifest(
        app_client, dataset, monkeypatch, invalid):
    app_module, client = app_client
    _login(client)
    token = app_module.imaris_export_token_serializer().dumps(
        ['CBI_Admin', 1, 'faststore_raw', 0])
    form = {'copy': 'faststore_raw', 'acquisition': '0', 'token': token,
            'settings': '1', 'channels': ['0'], 'level': '0', 'zero_tiles': '[]'}
    form.update(invalid)
    monkeypatch.setattr(app_module.subprocess, 'run',
                        lambda *args, **kwargs: pytest.fail('Invalid settings queued a job'))
    response = client.post('/datasets/1/export_imaris', data=form, follow_redirects=True)
    assert ('Invalid Imaris export selections' in response.get_data(as_text=True)
            or 'selected resolution level is unavailable' in response.get_data(as_text=True))
    assert not (dataset / 'mosaic.json').exists()


@pytest.mark.parametrize('fixture_name', ['dataset', 'v3_dataset'])
def test_imaris_job_zeroes_all_selected_channels_at_selected_level(
        fixture_name, request, tmp_path, monkeypatch):
    if fixture_name == 'v3_dataset' and not _zarr_supports_v3():
        pytest.skip('OME-Zarr 0.5 tiles need zarr-python 3')
    dataset = request.getfixturevalue(fixture_name)
    import imaris_export_job
    from virtual_mesospim import export_ims

    group, _ = mosaic.load_group(dataset, 0)
    manifest = mosaic.save_positions(dataset, group, group['stage_positions'])
    data = json.loads(manifest.read_text())
    data['channels'][1]['positions_zyx'] = [
        [position[0], position[1] - 2, position[2] + 3]
        for position in data['positions_zyx']]
    data['channels'][1]['positions_zyx'][-1][2] += 2
    manifest.write_text(json.dumps(data))
    original_manifest = manifest.read_bytes()
    original = [zarr.open_array(str(channel['tiles'][0]['path'] / '1'), mode='r')[0, 0, 0]
                for channel in group['channels']]
    library = tmp_path / 'site' / 'PyImarisWriter' / 'libbpImarisWriter96.so'
    library.parent.mkdir(parents=True)
    library.touch()
    monkeypatch.setenv('MESOSPIM_PYIW_SITE_PACKAGES', str(library.parent.parent))
    monkeypatch.setattr(imaris_export_job.ctypes, 'CDLL', lambda path: None)
    captures = []

    def export(mosaics, output, **kwargs):
        from virtual_mesospim.export_ims import _prepare_channels

        captures.append((mosaics, output, kwargs))
        assert len(mosaics) == 2 and kwargs['level'] == 1
        prepared = _prepare_channels(mosaics, 1, 0, None, None, (1, 1, 1))
        assert prepared[1] == (3, 15, 17)
        assert mosaics[0].levels[1].origins_zyx[0] == (0, 1, 0)
        assert mosaics[1].levels[1].origins_zyx[0] == (0, 0, 2)
        for channel in mosaics:
            reads = []

            def read_patch(source, slices):
                reads.append(source)
                return source[slices]

            block = channel.compose_chunk(1, (0, 0, 0), read_patch=read_patch)
            zero_origin = channel.levels[1].origins_zyx[0]
            assert block[zero_origin] == 0
            last_origin = channel.levels[1].origins_zyx[-1]
            assert block[0, last_origin[1] + 7, last_origin[2] + 7] == 400
            assert all(source is not channel.levels[1].sources[0] for source in reads)
            assert reads

    monkeypatch.setattr(export_ims, 'export_mosaics_to_ims', export)
    monkeypatch.setattr(sys, 'argv', ['imaris_export_job.py', str(manifest),
                                    str(dataset / 'chosen.ims'), '--level', '1',
                                    '--channel-indices', '0,1', '--zero-tile-indices', '0'])
    imaris_export_job.main()
    assert captures[0][1] == dataset / 'chosen.ims'
    assert manifest.read_bytes() == original_manifest
    assert [zarr.open_array(str(channel['tiles'][0]['path'] / '1'), mode='r')[0, 0, 0]
            for channel in group['channels']] == original


@pytest.mark.parametrize('fixture_name', ['dataset', 'v3_dataset'])
@pytest.mark.parametrize('level', [0, 1])
@pytest.mark.parametrize('unequal_extents', [False, True])
def test_imaris_common_grid_preserves_channel_registration(
        fixture_name, level, unequal_extents, request):
    if fixture_name == 'v3_dataset' and not _zarr_supports_v3():
        pytest.skip('OME-Zarr 0.5 tiles need zarr-python 3')
    import imaris_export_job
    from virtual_mesospim import VirtualMosaic
    from virtual_mesospim.config import load_mosaic_configs
    from virtual_mesospim.export_ims import _prepare_channels

    dataset = request.getfixturevalue(fixture_name)
    group, _ = mosaic.load_group(dataset, 0)
    manifest = mosaic.save_positions(dataset, group, group['stage_positions'])
    data = json.loads(manifest.read_text())
    data['channels'][1]['positions_zyx'] = [
        [position[0], position[1] - 2, position[2] + 3]
        for position in data['positions_zyx']]
    if unequal_extents:
        data['channels'][1]['positions_zyx'][-1][1] += 1
        data['channels'][1]['positions_zyx'][-1][2] += 2
    manifest.write_text(json.dumps(data))
    original_manifest = manifest.read_bytes()
    mosaics = [VirtualMosaic(config) for config in load_mosaic_configs(manifest)]
    before = [channel.levels[level] for channel in mosaics]
    other_level = 1 - level
    untouched = [channel.levels[other_level] for channel in mosaics]
    assert before[0].min_raw_zyx != before[1].min_raw_zyx
    if unequal_extents:
        with pytest.raises(ValueError, match='matching dtype, spatial shape'):
            _prepare_channels(mosaics, level, 0, None, None, (1, 1, 1))
    else:
        assert before[0].shape[-3:] == before[1].shape[-3:]

    imaris_export_job.align_mosaic_levels(mosaics, level)
    union_min = tuple(min(lev.min_raw_zyx[axis] for lev in before) for axis in range(3))
    union_max = tuple(max(lev.min_raw_zyx[axis] + lev.shape[-3 + axis]
                          for lev in before) for axis in range(3))
    expected_shape = tuple(union_max[axis] - union_min[axis] for axis in range(3))
    expected_dimensions = ((5, 30, 33) if unequal_extents else (5, 30, 31)
                           ) if level == 0 else (
        (3, 15, 17) if unequal_extents else (3, 15, 16))
    assert expected_shape == expected_dimensions
    assert _prepare_channels(mosaics, level, 0, None, None, (1, 1, 1))[1] == expected_shape

    for channel, old, original_other in zip(mosaics, before, untouched):
        new = channel.levels[level]
        assert channel.levels[other_level] is original_other
        assert new.min_raw_zyx == union_min
        assert new.shape[-3:] == expected_shape
        for old_origin, new_origin in zip(old.origins_zyx, new.origins_zyx):
            assert tuple(old_origin[axis] + old.min_raw_zyx[axis] for axis in range(3)) == (
                tuple(new_origin[axis] + new.min_raw_zyx[axis] for axis in range(3)))
        block = channel.compose_chunk(level, (0, 0, 0))
        first_origin = new.origins_zyx[0]
        assert block[first_origin] == 100
        last_origin = new.origins_zyx[-1]
        last_shape = new.tile_shapes[-1][-3:]
        assert block[0, last_origin[1] + last_shape[1] - 1,
                     last_origin[2] + last_shape[2] - 1] == 400
        assert block[0, 0, 0] == (100 if first_origin == (0, 0, 0) else 0)
    assert manifest.read_bytes() == original_manifest
