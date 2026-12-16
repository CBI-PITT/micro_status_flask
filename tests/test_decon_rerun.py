import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'micro_status_flask'))


class _FakeQuery:
    def __init__(self, item):
        self._item = item

    def get_or_404(self, dataset_id):
        return self._item

    def order_by(self, *args, **kwargs):
        return self

    def all(self):
        return [SimpleNamespace(id=3, name='Doe')]


def _write_tiles(root, acquisition='scan.ome.zarr', count=2):
    acq = root / acquisition
    acq.mkdir(parents=True, exist_ok=True)
    for number in range(count):
        tile = acq / f'Mag8_Tile{number}_Ch488_Sh0.ome.zarr'
        tile.mkdir()
        (tile / 'zarr.json').write_text('{}')
    return root


def _write_invalid_decon(decon_root):
    decon_root.mkdir(parents=True, exist_ok=True)
    collection = decon_root / 'scan.ome.zarr'
    (collection / 'Mag8_Tile0_Ch488_Sh0.ome.zarr').mkdir(parents=True)
    (collection.parent / 'scan.ome.zarr.xml').write_text('<xml />')


def _app_client(monkeypatch, tmp_path, dataset):
    pytest.importorskip('flask_sqlalchemy')
    import app as app_module

    fast_base = dataset.path_on_fast_store and Path(dataset.path_on_fast_store).parent
    hive_base = tmp_path / 'hive_base'
    hive_base.mkdir(exist_ok=True)
    trash_base = tmp_path / 'trash'
    monkeypatch.setattr(app_module, 'mosaic_dataset', lambda dataset_id: dataset)
    monkeypatch.setattr(app_module, 'Dataset',
                        SimpleNamespace(query=_FakeQuery(dataset)))
    monkeypatch.setattr(app_module, 'PI',
                        SimpleNamespace(query=_FakeQuery(None), name='name'))
    monkeypatch.setattr(app_module, 'CLNumber',
                        SimpleNamespace(query=_FakeQuery(None), name='name'))
    monkeypatch.setattr(app_module.settings, 'FASTSTORE_ACQUISITION_FOLDER',
                        str(fast_base) + '/')
    monkeypatch.setattr(app_module.settings, 'HIVE_ACQUISITION_FOLDER',
                        str(hive_base) + '/')
    monkeypatch.setattr(app_module.settings, 'DECON_TRASH_LOCATION',
                        str(trash_base))
    monkeypatch.setitem(app_module.app.config, 'TESTING', True)
    monkeypatch.setitem(app_module.app.config, 'SESSION_COOKIE_SECURE', False)
    return app_module, app_module.app.test_client()


def _dataset(path_on_fast_store, path_on_hive=None, moved=False):
    return SimpleNamespace(id=1, name='Test dataset', modality='mesospim',
                           path_on_fast_store=str(path_on_fast_store),
                           path_on_hive=str(path_on_hive) if path_on_hive else None,
                           moved=moved)


def _login(client):
    with client.session_transaction() as login_session:
        login_session['_user_id'] = 'CBI_Admin'
        login_session['_fresh'] = True


def test_missing_decon_panel_offers_rerun_from_raw(tmp_path, monkeypatch):
    fast = tmp_path / 'fast' / 'dataset'
    _write_tiles(fast)
    app_module, client = _app_client(monkeypatch, tmp_path, _dataset(fast))
    _login(client)
    html = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'data-dataset-copy="faststore_decon"' in html
    assert 'Decon copy is not available at this location.' in html
    assert 'Rerun decon' in html
    assert 'disabled' not in html


def test_valid_decon_hides_rerun_button(tmp_path, monkeypatch):
    fast = tmp_path / 'fast' / 'dataset'
    _write_tiles(fast)
    _write_tiles(fast / 'decon')
    app_module, client = _app_client(monkeypatch, tmp_path, _dataset(fast))
    _login(client)
    html = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'data-dataset-copy="faststore_decon"' in html
    assert 'Rerun decon' not in html


def test_invalid_decon_without_raw_tiles_disables_rerun(tmp_path, monkeypatch):
    fast = tmp_path / 'fast' / 'dataset'
    _write_invalid_decon(fast / 'decon')
    app_module, client = _app_client(monkeypatch, tmp_path, _dataset(fast))
    _login(client)
    html = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'data-dataset-copy="faststore_decon"' in html
    assert 'Rerun decon' in html
    assert 'disabled' in html
    assert 'corresponding raw copy is unavailable' in html


def test_rerun_moves_invalid_decon_aside_and_submits_command(tmp_path, monkeypatch):
    fast = tmp_path / 'fast' / 'dataset'
    _write_tiles(fast)
    _write_invalid_decon(fast / 'decon')
    app_module, client = _app_client(monkeypatch, tmp_path, _dataset(fast))
    calls = []

    def submit(args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, 'Decon rerun submitted as SLURM job 42.\n', '')

    monkeypatch.setattr(app_module.subprocess, 'run', submit)
    _login(client)
    token = app_module.rerun_decon_token_serializer().dumps(
        ['CBI_Admin', 1, 'faststore_decon'])
    response = client.post('/datasets/1/rerun_decon', follow_redirects=True,
                           data={'copy': 'faststore_decon', 'token': token})
    text = response.get_data(as_text=True)
    assert 'Decon rerun submitted for dataset 1.' in text
    assert 'SLURM job 42' in text
    assert 'copy=faststore_decon' in response.request.url
    launcher = str(Path(app_module.__file__).resolve().parent / 'decon_rerun_job.py')
    assert calls == [([
        app_module.settings.MESOSPIM_PROCESSING_UV,
        'run', '--project', app_module.settings.MESOSPIM_PROCESSING_PROJECT,
        'python', '-u', launcher, str(fast.resolve()),
    ], {'capture_output': True, 'text': True, 'check': True})]

    decon = fast / 'decon'
    backups = [path for path in decon.iterdir() if path.name.startswith('_rerun_backup_')]
    assert len(backups) == 1
    backup = backups[0]
    assert (backup / 'scan.ome.zarr').is_dir()
    assert (backup / 'scan.ome.zarr.xml').is_file()
    assert not (decon / 'scan.ome.zarr').exists()
    assert not (decon / 'scan.ome.zarr.xml').exists()

    html = client.get('/datasets/1/edit').get_data(as_text=True)
    assert 'Rerun decon' in html


def test_rerun_submission_failure_restores_decon_backup(tmp_path, monkeypatch):
    fast = tmp_path / 'fast' / 'dataset'
    _write_tiles(fast)
    _write_invalid_decon(fast / 'decon')
    app_module, client = _app_client(monkeypatch, tmp_path, _dataset(fast))

    def fail(args, **kwargs):
        raise subprocess.CalledProcessError(2, args, stderr='uv failed')

    monkeypatch.setattr(app_module.subprocess, 'run', fail)
    _login(client)
    token = app_module.rerun_decon_token_serializer().dumps(
        ['CBI_Admin', 1, 'faststore_decon'])
    response = client.post('/datasets/1/rerun_decon', follow_redirects=True,
                           data={'copy': 'faststore_decon', 'token': token})
    assert 'Failed to rerun decon: uv failed' in response.get_data(as_text=True)
    decon = fast / 'decon'
    assert (decon / 'scan.ome.zarr').is_dir()
    assert (decon / 'scan.ome.zarr.xml').is_file()
    assert not any(path.name.startswith('_rerun_backup_')
                   for path in decon.iterdir())


def test_rerun_requires_matching_token_and_rejects_valid_decon(tmp_path, monkeypatch):
    fast = tmp_path / 'fast' / 'dataset'
    _write_tiles(fast)
    app_module, client = _app_client(monkeypatch, tmp_path, _dataset(fast))
    _login(client)
    monkeypatch.setattr(app_module.subprocess, 'run',
                        lambda *args, **kwargs: pytest.fail('No command should run'))
    assert client.post('/datasets/1/rerun_decon',
                       data={'copy': 'faststore_decon'}).status_code == 403
    wrong = app_module.rerun_decon_token_serializer().dumps(
        ['CBI_Admin', 1, 'hive_decon'])
    assert client.post('/datasets/1/rerun_decon',
                       data={'copy': 'faststore_decon', 'token': wrong}).status_code == 403
    wrong_copy = app_module.rerun_decon_token_serializer().dumps(
        ['CBI_Admin', 1, 'faststore_decon'])
    assert client.post('/datasets/1/rerun_decon',
                       data={'copy': 'hive_decon', 'token': wrong_copy}).status_code == 403

    _write_tiles(fast / 'decon')
    token = app_module.rerun_decon_token_serializer().dumps(
        ['CBI_Admin', 1, 'faststore_decon'])
    response = client.post('/datasets/1/rerun_decon', follow_redirects=True,
                           data={'copy': 'faststore_decon', 'token': token})
    assert 'usable decon copy already exists' in response.get_data(as_text=True)
    assert not any(path.name.startswith('_rerun_backup_')
                   for path in (fast / 'decon').iterdir())
