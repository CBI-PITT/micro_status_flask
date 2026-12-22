import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import shlex
import sqlite3
import subprocess
import tempfile
import time
import zlib
from datetime import datetime, timedelta

from flask import (Flask, Response, abort, flash, jsonify, redirect,
                   render_template, request, url_for)
from flask_login import login_required, current_user
from itsdangerous import BadSignature, URLSafeTimedSerializer

import settings
from auth import setup_auth
from bigstitcher_registration import discover_xmls, registered_positions
from dataset_copies import list_trashed_decon, restore_decon
from decon_rerun import (decon_rerun_roots, decon_source_copy, move_invalid_decon_aside,
                         raw_copy_available, rerun_decon_command, rollback_decon_backup)
from forms import DatasetForm, EditDatasetForm, RSCMEditDatasetForm
from mosaic import (MosaicError, brightness_data, brightness_profile, channel_positions,
                     dataset_copy_roots, dataset_directory, list_acquisitions, load_gains,
                     load_group, render_orthogonal_patch, render_patch, save_gains,
                     save_positions, view_data)
from models import CLNumber, db, Dataset, PI

app = Flask(__name__)

app, login_manager = setup_auth(app)

app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:////CBI_FastStore/Iana/RSCM_MesoSPIM_datasets.db'
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

db.init_app(app)

MOSAIC_TOKEN_SALT = 'mosaic-positions'
MOSAIC_TOKEN_MAX_AGE = 24 * 60 * 60
BRIGHTNESS_TOKEN_SALT = 'mosaic-brightness'
VIRTUAL_ZARR_TOKEN_SALT = 'virtual-zarr-viewer'
VIRTUAL_ZARR_TOKEN_MAX_AGE = 24 * 60 * 60
IMARIS_EXPORT_TOKEN_SALT = 'imaris-export'
RESTORE_DECON_TOKEN_SALT = 'restore-decon'
RERUN_DECON_TOKEN_SALT = 'rerun-decon'


def mosaic_token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt=MOSAIC_TOKEN_SALT)


def brightness_token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt=BRIGHTNESS_TOKEN_SALT)


def virtual_zarr_token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt=VIRTUAL_ZARR_TOKEN_SALT)


def imaris_export_token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt=IMARIS_EXPORT_TOKEN_SALT)


def restore_decon_token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt=RESTORE_DECON_TOKEN_SALT)


def rerun_decon_token_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt=RERUN_DECON_TOKEN_SALT)


def copy_token_data(dataset_id, copy, acquisition=None):
    data = [current_user.get_id(), dataset_id]
    if copy is not None:
        data.append(copy)
    if acquisition is not None:
        data.append(acquisition)
    return data


def edit_copy_url(dataset_id, copy):
    return url_for('edit_dataset', dataset_id=dataset_id, **({'copy': copy} if copy else {}))


def virtual_zarr_data_token(dataset_id, path):
    """Expiring per-dataset access token for the virtual Zarr service.

    HMAC format shared with mesospim_virtual_zarr.service.verify_token; the
    service must be started with the same secret as this app's secret key.
    """
    expiry = int(time.time()) + VIRTUAL_ZARR_TOKEN_MAX_AGE
    payload = f"{dataset_id}|{expiry}|{path}"
    signature = hmac.new(app.secret_key.encode('utf-8'), payload.encode('utf-8'),
                         hashlib.sha256).hexdigest()
    encoded = base64.urlsafe_b64encode(payload.encode('utf-8')).decode('ascii')
    return f"{encoded}.{signature}"


def move_job_base_name(dataset):
    pi_name = dataset.pi_obj.name if dataset.pi_obj else "unknown_pi"
    cl_name = dataset.cl_obj.name if dataset.cl_obj else "unknown_cl"
    raw_name = f"{str(dataset.id).zfill(5)}_{pi_name}_{cl_name}_{dataset.name}"
    return re.sub(r'[^A-Za-z0-9._-]+', '_', raw_name)


def ensure_move_job_dirs():
    move_dirs = {
        'scripts': os.path.join(settings.MOVE_JOBS_DIR, 'scripts'),
        'logs': os.path.join(settings.MOVE_JOBS_DIR, 'logs'),
        'complete': os.path.join(settings.MOVE_JOBS_DIR, 'complete'),
        'error': os.path.join(settings.MOVE_JOBS_DIR, 'error'),
    }
    for path in move_dirs.values():
        os.makedirs(path, exist_ok=True)
    return move_dirs

# def get_data():
#     conn = sqlite3.connect(settings.DB_LOCATION)
#     cursor = conn.cursor()
#     cursor.execute("SELECT id, path_on_fast_store, imaging_status, processing_status, moved, moving, paused FROM dataset")
#     columns = [description[0] for description in cursor.description]
#     rows = cursor.fetchall()
#     conn.close()
#     return columns, rows


# Connect to database and fetch data
def get_data(date_filter, name_filter):
    conn = sqlite3.connect(settings.DB_LOCATION)
    cursor = conn.cursor()

    base_query = "SELECT id, path_on_fast_store, imaging_status, processing_status, moved, moving, paused FROM dataset"
    conditions = []
    params = []

    if date_filter == 'week':
        since = datetime.now() - timedelta(weeks=1)
    elif date_filter == 'month':
        since = datetime.now() - timedelta(days=30)
    elif date_filter == 'year':
        since = datetime.now() - timedelta(days=365)
    else:
        since = None

    if since:
        since_str = since.strftime("%Y-%m-%d_%H-%M-%S")
        conditions.append(f'created > "{since_str}"')

    if name_filter:
        # conditions.append(f'pi = {name_filter}')
        conditions.append(f'pi = {name_filter}')

    if conditions:
        base_query += ' WHERE ' + ' AND '.join(conditions)

    print("base_query", base_query)
    cursor.execute(base_query)
    rows = cursor.fetchall()
    columns = [description[0] for description in cursor.description]
    conn.close()
    return columns, rows


DATASET_LIST_TITLES = {
    'mesospim': 'MesoSPIM Acquisition Data',
    'rscm': 'RSCM Acquisition Data',
}


def modality_list_endpoint(modality):
    return 'rscm_datasets' if (modality or '').lower() == 'rscm' else 'index'


def render_dataset_list(modality):
    # Get filters from query parameters
    date_filter = request.args.get('time', 'week')
    pi_id_filter = request.args.get('name', '')

    # Fetch all PIs for filter dropdown
    pi_options = [(pi.id, pi.name) for pi in PI.query.order_by(PI.name).all()]

    # Build base query, restricted to this page's modality
    query = Dataset.query.filter(Dataset.modality == modality)

    # Date filtering
    now = datetime.now()
    if date_filter == 'week':
        since = now - timedelta(weeks=1)
    elif date_filter == 'month':
        since = now - timedelta(days=30)
    elif date_filter == 'year':
        since = now - timedelta(days=365)
    else:
        since = None

    if since:
        query = query.filter(Dataset.created != None)  # Skip NULLs
        query = query.filter(Dataset.created >= since.strftime('%Y-%m-%d'))

    # Most recent first; NULL created rows sort last, id breaks same-second ties
    query = query.order_by(Dataset.created.desc(), Dataset.id.desc())

    # PI-based filtering
    if current_user.get_id() == "CBI_Admin":
        if pi_id_filter:
            query = query.filter(Dataset.pi == int(pi_id_filter))
    else:
        user_pi = PI.query.filter_by(name=current_user.get_id()).first()
        if user_pi:
            query = query.filter(Dataset.pi == user_pi.id)
            pi_id_filter = user_pi.id  # Persist this to highlight in UI
        else:
            query = query.filter(False)  # Return empty result set

    datasets = query.all()

    nav_query = {'time': date_filter}
    if pi_id_filter:
        nav_query['name'] = str(pi_id_filter)

    return render_template(
        'index.html',
        datasets=datasets,
        modality=modality,
        page_title=DATASET_LIST_TITLES[modality],
        selected_filter=date_filter,
        selected_name=pi_id_filter,
        pi_options=pi_options,
        nav_query=nav_query,
        current_user=current_user
    )


@app.route('/')
@login_required
def index():
    return render_dataset_list('mesospim')


@app.route('/rscm')
@login_required
def rscm_datasets():
    return render_dataset_list('rscm')


@app.route('/datasets/<int:dataset_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_dataset(dataset_id):
    dataset = Dataset.query.get_or_404(dataset_id)
    if (dataset.modality or '').lower() == 'rscm':
        form = RSCMEditDatasetForm(obj=dataset)
    else:
        form = EditDatasetForm(obj=dataset)

    # Populate PI choices
    form.pi.choices = [(pi.id, pi.name) for pi in PI.query.order_by(PI.name).all()]
    # Actual CL numbers as labels, database ids as values
    form.cl_number.choices = ([('', '-- None --')] +
                              [(cl.id, cl.name) for cl in CLNumber.query.order_by(CLNumber.name).all()])

    if form.validate_on_submit():
        form.populate_obj(dataset)
        db.session.commit()
        flash("Dataset updated successfully.", "success")
        return redirect(url_for(modality_list_endpoint(dataset.modality)))

    labels = {'faststore_raw': 'FastStore - raw', 'hive_raw': 'Hive - raw',
              'faststore_decon': 'FastStore - decon', 'hive_decon': 'Hive - decon'}
    copies = []
    roots = dataset_copy_roots(dataset)
    is_mesospim = (dataset.modality or '').lower() == 'mesospim'
    for key in ('hive_raw', 'faststore_raw', 'hive_decon', 'faststore_decon'):
        if key not in roots:
            continue
        path = roots[key]
        copy_is_decon = key.endswith('_decon')
        raw_key = decon_source_copy(key)
        raw_available = bool(copy_is_decon and raw_copy_available(roots.get(raw_key)))
        if not path.is_dir() and not (copy_is_decon and is_mesospim and raw_available):
            continue
        try:
            root = dataset_directory(dataset, key) if path.is_dir() else path
            has_tiles = (is_mesospim and path.is_dir()
                         and bool(list_acquisitions(root)))
            if (not copy_is_decon and is_mesospim
                    and not has_tiles and not any(
                        child.is_dir() and child.name.endswith('.ome.zarr')
                        for child in root.iterdir())):
                # A restored decon acquisition may be the only content in a
                # recreated FastStore dataset folder; it is not a raw copy.
                continue
        except (MosaicError, OSError):
            continue
        copies.append({'key': key, 'label': labels[key], 'path': root,
                       'has_tiles': has_tiles,
                       'is_decon': copy_is_decon,
                       'decon_missing': copy_is_decon and not path.is_dir(),
                       'can_rerun_decon': (is_mesospim and copy_is_decon
                                           and raw_available),
                       'raw_available': raw_available,
                       'raw_key': raw_key,
                       'rerun_token': (rerun_decon_token_serializer().dumps(
                           copy_token_data(dataset_id, key)) if copy_is_decon else None),
                       'virtual_token': virtual_zarr_token_serializer().dumps(
                           copy_token_data(dataset_id, key))})
    requested = request.args.get('copy')
    preference = (('hive_raw', 'faststore_raw', 'hive_decon', 'faststore_decon')
                  if dataset.moved else
                  ('faststore_raw', 'hive_raw', 'faststore_decon', 'hive_decon'))
    selected_copy = (requested if any(item['key'] == requested for item in copies)
                     else next((key for key in preference if any(
                         item['key'] == key and item['has_tiles'] for item in copies)),
                               copies[0]['key'] if copies else None))
    try:
        trashed_names = list_trashed_decon(dataset)
    except OSError as exc:
        flash(f'Could not check FastStore trash: {exc}', 'warning')
        trashed_names = []
    trashed = [{'name': name, 'token': restore_decon_token_serializer().dumps(
        [current_user.get_id(), dataset_id, name])} for name in trashed_names]
    return render_template('edit_dataset.html', form=form, dataset=dataset,
                           copies=copies, selected_copy=selected_copy, trashed=trashed)


@app.route('/datasets/<int:dataset_id>/rerun_decon', methods=['POST'])
@login_required
def rerun_dataset_decon(dataset_id):
    dataset = mosaic_dataset(dataset_id)
    copy = request.form.get('copy', '')
    try:
        token_data = rerun_decon_token_serializer().loads(
            request.form.get('token', ''), max_age=VIRTUAL_ZARR_TOKEN_MAX_AGE)
    except BadSignature:
        abort(403, description='Decon authorization expired or invalid. Reload the edit page.')
    if token_data != copy_token_data(dataset_id, copy):
        abort(403, description='Decon authorization does not match this dataset copy.')

    try:
        raw_root, decon_root = decon_rerun_roots(dataset, copy)
        if decon_root.is_dir() and list_acquisitions(decon_root):
            flash('A usable decon copy already exists; rerun was not started.', 'warning')
            return redirect(edit_copy_url(dataset_id, copy))
        backup = move_invalid_decon_aside(decon_root)
    except (MosaicError, OSError) as exc:
        flash(f'Could not prepare decon rerun: {exc}', 'danger')
        return redirect(edit_copy_url(dataset_id, copy))

    try:
        result = subprocess.run(rerun_decon_command(raw_root),
                                capture_output=True, text=True, check=True)
        detail = (result.stdout or '').strip().splitlines()
        suffix = f' {detail[-1]}' if detail else ''
        flash(f'Decon rerun submitted for dataset {dataset.id}.{suffix}', 'success')
    except subprocess.CalledProcessError as exc:
        try:
            rollback_decon_backup(backup)
        except OSError as rollback_exc:
            flash(f'Could not restore backed-up decon copy: {rollback_exc}', 'warning')
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        flash(f'Failed to rerun decon: {detail}', 'danger')
    except OSError as exc:
        try:
            rollback_decon_backup(backup)
        except OSError as rollback_exc:
            flash(f'Could not restore backed-up decon copy: {rollback_exc}', 'warning')
        flash(f'Failed to rerun decon: {exc}', 'danger')
    return redirect(edit_copy_url(dataset_id, copy))


@app.route('/datasets/<int:dataset_id>/restore_decon', methods=['POST'])
@login_required
def restore_dataset_decon(dataset_id):
    dataset = mosaic_dataset(dataset_id)
    acquisition = request.form.get('acquisition', '')
    try:
        data = restore_decon_token_serializer().loads(
            request.form.get('token', ''), max_age=VIRTUAL_ZARR_TOKEN_MAX_AGE)
    except BadSignature:
        abort(403, description='Restore authorization expired or invalid. Reload the edit page.')
    if data != [current_user.get_id(), dataset_id, acquisition]:
        abort(403, description='Restore authorization does not match this acquisition.')
    try:
        destination = restore_decon(dataset, acquisition)
        flash(f'Restored decon acquisition to {destination}.', 'success')
    except MosaicError as exc:
        flash(str(exc), 'danger')
    except OSError as exc:
        flash(f'Could not restore decon acquisition: {exc}', 'danger')
    return redirect(edit_copy_url(dataset_id, 'faststore_decon'))


def mosaic_dataset(dataset_id):
    dataset = Dataset.query.get_or_404(dataset_id)
    if (dataset.modality or '').lower() != 'mesospim':
        abort(404)
    return dataset


def prepare_virtual_mosaic(dataset, copy=None, acquisition=None):
    """Reuse an aligned manifest, creating stage positions only when none exists."""
    root = dataset_directory(dataset, copy)
    acquisitions = list_acquisitions(root)
    if not acquisitions:
        raise MosaicError('No MesoSPIM OME-Zarr acquisitions were found.')
    first_group = None
    first_error = None
    indices = range(len(acquisitions)) if acquisition is None else (acquisition,)
    for index in indices:
        try:
            group, manifest = load_group(root, index)
        except MosaicError as exc:
            # A different acquisition may have the saved manifest.
            if first_error is None:
                first_error = exc
            continue
        if manifest is not None:
            return root, group
        if first_group is None:
            first_group = group
    manifest_path = root / 'mosaic.json'
    if manifest_path.exists():
        raise MosaicError(
            f'{manifest_path} already exists but does not match any acquisition in '
            f'{root}. It was left unchanged. Select the copy/acquisition it references, '
            'correct its tile paths, or remove/rename it to regenerate positions from '
            'stage positions.')
    if first_group is None:
        raise first_error or MosaicError('No usable MesoSPIM OME-Zarr acquisition was found.')
    save_positions(root, first_group, first_group['stage_positions'])
    return root, first_group


@app.route('/datasets/<int:dataset_id>/mosaic')
@login_required
def mosaic_view(dataset_id):
    dataset = mosaic_dataset(dataset_id)
    copy = request.args.get('copy')
    try:
        root = dataset_directory(dataset, copy)
        acquisitions = list_acquisitions(root)
        if not acquisitions:
            raise MosaicError('No MesoSPIM OME-Zarr acquisitions were found.')
        acquisition = request.args.get('acquisition', default=0, type=int)
        group, manifest = load_group(root, acquisition)
        data = view_data(root, group, manifest)
    except MosaicError as exc:
        flash(str(exc), 'danger')
        return redirect(edit_copy_url(dataset_id, copy))
    token = mosaic_token_serializer().dumps(
        copy_token_data(dataset_id, copy, acquisition)
    )
    return render_template('mosaic_view.html', dataset=dataset, data=data,
                            acquisitions=[str(p.relative_to(root)) for p in acquisitions],
                            acquisition=acquisition, csrf_token=token, copy=copy,
                            copy_path=root)


def patch_flips(manifest):
    defaults = manifest or {}
    flips = [request.args.get(axis, str(int(defaults.get(axis, False))))
             for axis in ('flip_x', 'flip_y')]
    if any(value not in ('0', '1') for value in flips):
        raise MosaicError('Invalid tile flip setting.')
    return flips[0] == '1', flips[1] == '1'


def patch_response(image, raw):
    headers = {'Cache-Control': 'private, max-age=60'}
    if raw:
        headers['Content-Encoding'] = 'deflate'
        return Response(zlib.compress(image, level=1), mimetype='application/octet-stream',
                        headers=headers)
    return Response(image, mimetype='image/png', headers=headers)


@app.route('/datasets/<int:dataset_id>/mosaic/tiles/<int:acquisition>/<int:tile_index>/<int:level_index>/<int:col>/<int:row>.png')
@login_required
def mosaic_patch(dataset_id, acquisition, tile_index, level_index, col, row):
    dataset = mosaic_dataset(dataset_id)
    raw = request.args.get('format') == 'raw'
    try:
        root = dataset_directory(dataset, request.args.get('copy'))
        group, manifest = load_group(root, acquisition)
        section = int(request.args['section'] if 'section' in request.args
                      else request.args['z'])
        plane = request.args.get('plane', 'xy')
        channel_index = int(request.args.get('channel', 0))
        low, high = (None, None) if raw else (float(request.args['lo']), float(request.args['hi']))
        flip_x, flip_y = patch_flips(manifest)
        positions = channel_positions(group, manifest)
        supplied = [request.args.get(key) for key in ('p_z', 'p_y', 'p_x')]
        if any(value is not None for value in supplied):
            if any(value is None for value in supplied):
                raise MosaicError('Incomplete tile position.')
            origin = [int(value) for value in supplied]
            if any(abs(value) > 100_000_000 for value in origin):
                raise MosaicError('Tile position out of range.')
            if not 0 <= channel_index < len(positions) or not 0 <= tile_index < len(positions[0]):
                raise MosaicError('Tile index out of range.')
            positions = [list(channel) for channel in positions]
            positions[channel_index][tile_index] = origin
        if plane == 'xy':
            image = render_patch(group, tile_index, level_index, col, row,
                                 section, low, high, channel_index=channel_index,
                                 flip_x=flip_x, flip_y=flip_y,
                                 positions_by_channel=positions, raw=raw)
        else:
            image = render_orthogonal_patch(
                group, positions, plane, section, channel_index, tile_index,
                level_index, col, row, low, high,
                flip_x=flip_x, flip_y=flip_y, raw=raw)
    except (MosaicError, ValueError, KeyError) as exc:
        abort(400, description=str(exc))
    return patch_response(image, raw)


@app.route('/datasets/<int:dataset_id>/mosaic/bigstitcher/<int:acquisition>/xmls')
@login_required
def mosaic_bigstitcher_xmls(dataset_id, acquisition):
    dataset = mosaic_dataset(dataset_id)
    try:
        root = dataset_directory(dataset, request.args.get('copy'))
        group, _ = load_group(root, acquisition)
        return jsonify(xmls=discover_xmls(root, group))
    except MosaicError as exc:
        return jsonify(error=str(exc)), 400
    except OSError as exc:
        return jsonify(error=f'Could not search for BigStitcher XMLs: {exc}'), 500


@app.route('/datasets/<int:dataset_id>/mosaic/bigstitcher/<int:acquisition>/preview',
           methods=['POST'])
@login_required
def preview_bigstitcher_positions(dataset_id, acquisition):
    dataset = mosaic_dataset(dataset_id)
    copy = request.args.get('copy')
    try:
        token_data = mosaic_token_serializer().loads(
            request.headers.get('X-CSRF-Token', ''), max_age=MOSAIC_TOKEN_MAX_AGE)
    except BadSignature:
        return jsonify(error='Load authorization expired or invalid. Reopen the viewer.'), 403
    if token_data != copy_token_data(dataset_id, copy, acquisition):
        return jsonify(error='Load authorization does not match this dataset.'), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get('xml'), str):
        return jsonify(error='Select a BigStitcher XML for this acquisition.'), 400
    try:
        root = dataset_directory(dataset, copy)
        group, manifest = load_group(root, acquisition)
        if body['xml'] not in discover_xmls(root, group):
            raise MosaicError('BigStitcher XML not found for this acquisition.')
        positions, warnings = registered_positions(body['xml'], root, group, manifest)
    except MosaicError as exc:
        return jsonify(error=str(exc)), 400
    except OSError as exc:
        return jsonify(error=f'Could not load BigStitcher XML: {exc}'), 500
    return jsonify(positions_by_channel=positions, warnings=warnings)


@app.route('/datasets/<int:dataset_id>/mosaic/positions/<int:acquisition>', methods=['POST'])
@login_required
def save_mosaic_positions(dataset_id, acquisition):
    dataset = mosaic_dataset(dataset_id)
    copy = request.args.get('copy')
    try:
        token_data = mosaic_token_serializer().loads(
            request.headers.get('X-CSRF-Token', ''),
            max_age=MOSAIC_TOKEN_MAX_AGE,
        )
    except BadSignature:
        return jsonify(error='Save authorization expired or invalid. Reopen the viewer.'), 403
    if token_data != copy_token_data(dataset_id, copy, acquisition):
        return jsonify(error='Save authorization does not match this dataset.'), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description='Expected JSON with positions_zyx.')
    try:
        root = dataset_directory(dataset, copy)
        group, _ = load_group(root, acquisition)
        if any(key in body and type(body[key]) is not bool for key in ('flip_x', 'flip_y')):
            raise MosaicError('Tile flips must be booleans.')
        path = save_positions(root, group, body.get('positions_zyx'),
                              flip_x=body.get('flip_x'), flip_y=body.get('flip_y'),
                              channels=body.get('channels'),
                              allow_z='channels' in body)
    except MosaicError as exc:
        return jsonify(error=str(exc)), 400
    except OSError as exc:
        return jsonify(error=f'Could not save mosaic.json: {exc}'), 500
    return jsonify(message=f'Saved positions to {path}.')


@app.route('/datasets/<int:dataset_id>/brightness')
@login_required
def brightness_view(dataset_id):
    dataset = mosaic_dataset(dataset_id)
    copy = request.args.get('copy')
    try:
        root = dataset_directory(dataset, copy)
        acquisitions = list_acquisitions(root)
        if not acquisitions:
            raise MosaicError('No MesoSPIM OME-Zarr acquisitions were found.')
        acquisition = request.args.get('acquisition', default=0, type=int)
        group, manifest = load_group(root, acquisition)
        data = brightness_data(group, manifest, load_gains(root, group, include_archived=True))
    except MosaicError as exc:
        flash(str(exc), 'danger')
        return redirect(edit_copy_url(dataset_id, copy))
    token = brightness_token_serializer().dumps(
        copy_token_data(dataset_id, copy, acquisition)
    )
    return render_template('brightness_view.html', dataset=dataset, data=data,
                            acquisitions=[str(p.relative_to(root)) for p in acquisitions],
                            acquisition=acquisition, csrf_token=token, copy=copy,
                            copy_path=root)


@app.route('/datasets/<int:dataset_id>/brightness/tiles/<int:acquisition>/'
           '<int:channel_index>/<int:tile_index>/<int:level_index>/<int:col>/<int:row>.png')
@login_required
def brightness_patch(dataset_id, acquisition, channel_index, tile_index, level_index, col, row):
    dataset = mosaic_dataset(dataset_id)
    raw = request.args.get('format') == 'raw'
    try:
        root = dataset_directory(dataset, request.args.get('copy'))
        group, manifest = load_group(root, acquisition)
        z = int(request.args['z'])
        low, high = (None, None) if raw else (float(request.args['lo']), float(request.args['hi']))
        gain = 1.0 if raw else float(request.args.get('gain', 1.0))
        if raw:
            flip_x, flip_y = patch_flips(manifest)
        else:
            defaults = manifest or {}
            flip_x, flip_y = defaults.get('flip_x', False), defaults.get('flip_y', False)
        image = render_patch(group, tile_index, level_index, col, row, z, low, high,
                              channel_index=channel_index, gain=gain,
                              flip_x=flip_x, flip_y=flip_y,
                              positions_by_channel=channel_positions(group, manifest), raw=raw)
    except (MosaicError, ValueError, KeyError) as exc:
        abort(400, description=str(exc))
    return patch_response(image, raw)


@app.route('/datasets/<int:dataset_id>/brightness/profiles/<int:acquisition>')
@login_required
def brightness_row_profile(dataset_id, acquisition):
    dataset = mosaic_dataset(dataset_id)
    try:
        root = dataset_directory(dataset, request.args.get('copy'))
        group, manifest = load_group(root, acquisition)
        channel = int(request.args['channel'])
        row = int(request.args['row'])
        z = int(request.args['z'])
        profiles = brightness_profile(group, manifest, channel, row, z)
    except (ValueError, KeyError) as exc:
        return jsonify(error=str(exc)), 400
    return jsonify(profiles=profiles)


@app.route('/datasets/<int:dataset_id>/brightness/<int:acquisition>', methods=['POST'])
@login_required
def save_brightness(dataset_id, acquisition):
    dataset = mosaic_dataset(dataset_id)
    copy = request.args.get('copy')
    try:
        token_data = brightness_token_serializer().loads(
            request.headers.get('X-CSRF-Token', ''),
            max_age=MOSAIC_TOKEN_MAX_AGE,
        )
    except BadSignature:
        return jsonify(error='Save authorization expired or invalid. Reopen the viewer.'), 403
    if token_data != copy_token_data(dataset_id, copy, acquisition):
        return jsonify(error='Save authorization does not match this dataset.'), 403
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description='Expected JSON with channels.')
    try:
        root = dataset_directory(dataset, copy)
        group, _ = load_group(root, acquisition)
        path = save_gains(root, group, body.get('channels'))
    except MosaicError as exc:
        return jsonify(error=str(exc)), 400
    except OSError as exc:
        return jsonify(error=f'Could not save gain.json: {exc}'), 500
    return jsonify(message=f'Saved brightness adjustments to {path}.')


@app.route('/datasets/<int:dataset_id>/virtual_stitched', methods=['POST'])
@login_required
def open_virtual_stitched(dataset_id):
    dataset = mosaic_dataset(dataset_id)
    copy = request.form.get('copy')
    try:
        token_data = virtual_zarr_token_serializer().loads(
            request.form.get('token', ''), max_age=VIRTUAL_ZARR_TOKEN_MAX_AGE)
    except BadSignature:
        abort(403, description='View authorization expired or invalid. Reload the edit page.')
    if token_data != copy_token_data(dataset_id, copy):
        abort(403, description='View authorization does not match this dataset.')
    try:
        root, _ = (prepare_virtual_mosaic(dataset, copy) if copy is not None
                   else prepare_virtual_mosaic(dataset))
    except MosaicError as exc:
        flash(str(exc), 'danger')
        return redirect(edit_copy_url(dataset_id, copy))
    except OSError as exc:
        flash(f'Could not prepare the virtual stitched store: {exc}', 'danger')
        return redirect(edit_copy_url(dataset_id, copy))
    token = virtual_zarr_data_token(dataset_id, str(root))
    return redirect(f"{settings.VIRTUAL_ZARR_SERVICE_PATH.rstrip('/')}/"
                    f"datasets/{dataset_id}/viewer?token={token}")


def imaris_export_python(group, selected_channels=None):
    """Use Zarr 3 for any v3 tile; preserve the fast Zarr 2 path otherwise."""
    channels = (group['channels'][index] for index in selected_channels
                ) if selected_channels is not None else group['channels']
    for channel in channels:
        for tile in channel['tiles']:
            if (tile['path'] / 'zarr.json').is_file():
                return settings.IMARIS_EXPORT_ZARR3_PYTHON, settings.IMARIS_EXPORT_V3_CACHE_GIB
    return settings.IMARIS_EXPORT_PYTHON, settings.IMARIS_EXPORT_V2_CACHE_GIB


@app.route('/datasets/<int:dataset_id>/imaris_export')
@login_required
def imaris_export_view(dataset_id):
    dataset = mosaic_dataset(dataset_id)
    copy = request.args.get('copy')
    try:
        root = dataset_directory(dataset, copy)
        acquisitions = list_acquisitions(root)
        if not acquisitions:
            raise MosaicError('No MesoSPIM OME-Zarr acquisitions were found.')
        acquisition = request.args.get('acquisition', type=int)
        if acquisition is None:
            # Show the acquisition the current export route would use.
            for index in range(len(acquisitions)):
                try:
                    _, manifest = load_group(root, index)
                except MosaicError:
                    continue
                if manifest is not None:
                    acquisition = index
                    break
            if acquisition is None:
                acquisition = 0
        group, manifest = load_group(root, acquisition)
        data = brightness_data(group, manifest, load_gains(root, group))
        channel_levels = [min(len(tile['levels']) for tile in channel['tiles'])
                          for channel in group['channels']]
        levels = range(max(channel_levels))
        manifest_mismatch = (root / 'mosaic.json').exists() and manifest is None
    except MosaicError as exc:
        flash(str(exc), 'danger')
        return redirect(edit_copy_url(dataset_id, copy))
    token = imaris_export_token_serializer().dumps(
        copy_token_data(dataset_id, copy, acquisition))
    return render_template('imaris_export_view.html', dataset=dataset, data=data,
                           levels=levels, acquisitions=[str(p.relative_to(root))
                                                          for p in acquisitions],
                           acquisition=acquisition, token=token, copy=copy,
                           copy_path=root, manifest_mismatch=manifest_mismatch,
                           channel_levels=channel_levels)


def imaris_export_selections(form, group):
    """Validate selections against tile metadata, not browser-provided labels."""
    channel_count = len(group['channels'])
    tile_count = len(group['channels'][0]['tiles'])
    if 'settings' not in form:
        # Accept existing direct-submit clients with their original defaults.
        return list(range(channel_count)), 0, []
    try:
        channels = [int(value) for value in form.getlist('channels')]
        level = int(form['level'])
        zero_tiles = json.loads(form.get('zero_tiles', '[]'))
    except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise MosaicError('Invalid Imaris export selections.') from exc
    if (not channels or len(set(channels)) != len(channels)
            or any(not 0 <= index < channel_count for index in channels)
            or level < 0 or not isinstance(zero_tiles, list)
            or any(type(value) is not int or not 0 <= value < tile_count
                   for value in zero_tiles)
            or len(set(zero_tiles)) != len(zero_tiles)):
        raise MosaicError('Invalid Imaris export selections.')
    if any(level >= len(tile['levels']) for index in channels
           for tile in group['channels'][index]['tiles']):
        raise MosaicError('The selected resolution level is unavailable for a channel.')
    return sorted(channels), level, sorted(zero_tiles)


@app.route('/datasets/<int:dataset_id>/export_imaris', methods=['POST'])
@login_required
def export_dataset_to_imaris(dataset_id):
    dataset = mosaic_dataset(dataset_id)
    copy = request.form.get('copy')
    raw_acquisition = request.form.get('acquisition')
    try:
        acquisition = int(raw_acquisition) if raw_acquisition is not None else None
    except ValueError:
        abort(400, description='Invalid acquisition index.')
    try:
        token_data = imaris_export_token_serializer().loads(
            request.form.get('token', ''), max_age=VIRTUAL_ZARR_TOKEN_MAX_AGE)
    except BadSignature:
        abort(403, description='Export authorization expired or invalid. Reopen the export page.')
    if token_data != copy_token_data(dataset_id, copy, acquisition):
        abort(403, description='Export authorization does not match this dataset.')

    try:
        if acquisition is not None:
            # Reject malformed settings before creating a stage-position manifest.
            preview_root = dataset_directory(dataset, copy)
            preview_group, _ = load_group(preview_root, acquisition)
            imaris_export_selections(request.form, preview_group)
        root, group = prepare_virtual_mosaic(dataset, copy, acquisition)
        channels, level, zero_tiles = imaris_export_selections(request.form, group)
        acquisition_name = group['name'] if group['name'] != '.' else root.name
        base_name = re.sub(r'[^A-Za-z0-9._-]+', '_',
                           acquisition_name.removesuffix('.ome.zarr'))
        channel_names = '-'.join(group['channels'][index]['name'] for index in channels)
        output = root / 'virtual_ims' / f'{base_name}__{channel_names}__L{level}.ims'
        if output.exists():
            flash(f'Imaris export already exists: {output}', 'warning')
            return redirect(edit_copy_url(dataset_id, copy))

        job_name = f'imaris_{dataset_id:05d}' + (f'_{copy}' if copy else '')
        queued = subprocess.run(
            ['squeue', '--noheader', f'--user={getpass.getuser()}',
             f'--name={job_name}', '--format=%i'], capture_output=True, text=True)
        if queued.returncode != 0:
            flash(f'Could not check Imaris export jobs: {queued.stderr.strip()}', 'danger')
            return redirect(edit_copy_url(dataset_id, copy))
        if queued.stdout.strip():
            flash(f'Imaris export already queued or running for dataset {dataset_id}.', 'warning')
            return redirect(edit_copy_url(dataset_id, copy))

        os.makedirs(output.parent, exist_ok=True)
        manifest_path = root / 'mosaic.json'
        export_python, source_cache_gib = imaris_export_python(group, channels)
        launcher = os.path.join(os.path.dirname(__file__), 'imaris_export_job.py')
        script = f'''#!/bin/bash
set -euo pipefail

PYIW_PYTHON={shlex.quote(settings.IMARIS_EXPORT_PYTHON)}
PYIW_ENV_ROOT="$(dirname "$(dirname "$PYIW_PYTHON")")"
PYIW_SITE_PACKAGES="$("$PYIW_PYTHON" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
export MESOSPIM_PYIW_SITE_PACKAGES="$PYIW_SITE_PACKAGES"
export LD_LIBRARY_PATH="$PYIW_SITE_PACKAGES/PyImarisWriter:$PYIW_ENV_ROOT/lib:${{LD_LIBRARY_PATH:-}}"
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
exec {shlex.quote(export_python)} -u {shlex.quote(launcher)} \\
    {shlex.quote(str(manifest_path))} {shlex.quote(str(output))} \\
    --level {level} --channel-indices {shlex.quote(','.join(map(str, channels)))} \\
    --zero-tile-indices {shlex.quote(','.join(map(str, zero_tiles)))} \\
    --reader-threads {settings.IMARIS_EXPORT_READER_THREADS} \\
    --writer-threads {settings.IMARIS_EXPORT_WRITER_THREADS} \\
    --max-prefetched-blocks {settings.IMARIS_EXPORT_PREFETCHED_BLOCKS} \\
    --source-cache-gib {source_cache_gib}
'''
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=output.parent,
                                         prefix=f'{job_name}_', suffix='.sbatch.sh',
                                         delete=False) as handle:
            handle.write(script)
            script_path = handle.name
        log_pattern = str(output.parent / f'{job_name}_%j.log')
        submitted = subprocess.run(
            ['sbatch', '--parsable', '--partition=ai', '--cpus-per-task=36',
             '--mem=250G', f'--job-name={job_name}',
             f'--output={log_pattern}', f'--error={log_pattern}', script_path],
            capture_output=True, text=True)
        if submitted.returncode != 0:
            flash(f'Could not submit Imaris export: {submitted.stderr.strip()}', 'danger')
        else:
            job_id = submitted.stdout.strip().split(';', 1)[0]
            log_path = log_pattern.replace('%j', job_id)
            flash(f'Imaris export submitted as SLURM job {job_id}. '
                  f'Output: {output}. Log: {log_path}', 'success')
    except MosaicError as exc:
        flash(str(exc), 'danger')
    except OSError as exc:
        flash(f'Could not prepare or submit Imaris export: {exc}', 'danger')
    return redirect(edit_copy_url(dataset_id, copy))


@app.route('/datasets/<int:dataset_id>/restart', methods=['POST'])
@login_required
def restart_processing(dataset_id):
    dataset = Dataset.query.get_or_404(dataset_id)
    try:
        dataset_path = str(dataset_directory(dataset))
    except MosaicError as exc:
        flash(f"Cannot restart processing: {exc}", "danger")
        return redirect(url_for('edit_dataset', dataset_id=dataset.id))
    if dataset.modality == "mesospim":
        cmd = [
            settings.MESOSPIM_PROCESSING_UV, 'run', '--project',
            settings.MESOSPIM_PROCESSING_PROJECT, 'python', '-u',
            settings.MESOSPIM_PROCESSING_SCRIPT,
            'automated-method-slurm',
            dataset_path, '--final-file-type', 'ims',
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            detail = (result.stdout or '').strip().splitlines()
            suffix = f" {detail[-1]}" if detail else ''
            flash(f"Processing restart submitted for dataset {dataset.id}.{suffix}", "success")
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or str(exc)).strip()
            flash(f"Failed to restart processing: {detail}", "danger")
        except OSError as exc:
            flash(f"Failed to restart processing: {exc}", "danger")
    elif dataset.modality == "rscm":
        rscm_txt_file_name = f"{str(dataset.id).zfill(5)}_{dataset.pi_obj.name}_{dataset.cl_obj.name}_{dataset.name}.txt"
        txt_file_path = os.path.join(settings.RSCM_FOLDER_STITCHING, 'queueStitch', rscm_txt_file_name)
        # txt_file_path = os.path.join(settings.RSCM_FOLDER_STITCHING, 'tempQueue', rscm_txt_file_name)
        contents = f'rootDir="{dataset_path}"\nkeepComposites=True\nmoveToHive=False'
        try:
            with open(txt_file_path, "w") as f:
                f.write(contents)
        except OSError as exc:
            flash(f"Failed to restart processing: {exc}", "danger")

    return redirect(url_for('edit_dataset', dataset_id=dataset.id))


@app.route('/datasets/<int:dataset_id>/move', methods=['POST'])
@login_required
def move_dataset_to_h20(dataset_id):
    dataset = Dataset.query.get_or_404(dataset_id)
    src_path = dataset.path_on_fast_store or ''
    dst_path = src_path.replace(settings.FASTSTORE_ACQUISITION_FOLDER, settings.HIVE_ACQUISITION_FOLDER, 1)

    if src_path.startswith(settings.HIVE_ACQUISITION_FOLDER):
        flash(f"Dataset {dataset.id} is already at /h20. No move was submitted.", "warning")
        return redirect(url_for('edit_dataset', dataset_id=dataset.id))

    if not src_path.startswith(settings.FASTSTORE_ACQUISITION_FOLDER):
        flash(f"Dataset {dataset.id} is not under {settings.FASTSTORE_ACQUISITION_FOLDER}.", "danger")
        return redirect(url_for('edit_dataset', dataset_id=dataset.id))

    if dataset.moving:
        flash(f"Move already in progress for dataset {dataset.id}.", "warning")
        return redirect(url_for('edit_dataset', dataset_id=dataset.id))

    if dataset.moved:
        flash(f"Dataset {dataset.id} has already been marked as moved.", "warning")
        return redirect(url_for('edit_dataset', dataset_id=dataset.id))

    if not os.path.isdir(src_path):
        if os.path.isdir(dst_path):
            flash(
                f"Dataset {dataset.id} was not found on /CBI_FastStore and already exists at /h20. No move was submitted.",
                "warning",
            )
        else:
            flash(f"Source dataset folder does not exist: {src_path}", "danger")
        return redirect(url_for('edit_dataset', dataset_id=dataset.id))

    move_dirs = ensure_move_job_dirs()
    move_base_name = move_job_base_name(dataset)
    move_log_path = os.path.join(move_dirs['logs'], f"{move_base_name}.log")
    move_script_path = os.path.join(move_dirs['scripts'], f"{move_base_name}.sbatch.sh")
    move_complete_marker = os.path.join(move_dirs['complete'], f"{move_base_name}.done")
    move_error_marker = os.path.join(move_dirs['error'], f"{move_base_name}.error")
    trash_path = os.path.join(
        settings.FASTSTORE_TRASH_LOCATION,
        os.path.relpath(src_path, settings.FASTSTORE_ACQUISITION_FOLDER),
    )

    for marker in [move_complete_marker, move_error_marker]:
        if os.path.exists(marker):
            os.remove(marker)

    script_contents = f"""#!/bin/bash
#SBATCH --job-name=move_{str(dataset.id).zfill(5)}
#SBATCH --partition=compute
#SBATCH --cpus-per-task=4
#SBATCH --mem=8G
#SBATCH --output={move_log_path}
#SBATCH --error={move_log_path}

set -euo pipefail

SRC={shlex.quote(src_path)}
BASE_DST={shlex.quote(dst_path)}
TRASH={shlex.quote(trash_path)}
COMPLETE_MARKER={shlex.quote(move_complete_marker)}
ERROR_MARKER={shlex.quote(move_error_marker)}

cleanup_on_error() {{
    status=$?
    mkdir -p "$(dirname "$ERROR_MARKER")"
    printf 'move failed for %s -> %s (exit %s)\n' "$SRC" "${{DST:-$BASE_DST}}" "$status" > "$ERROR_MARKER"
    exit $status
}}
trap cleanup_on_error ERR

DST="$BASE_DST"
if [ -e "$DST" ]; then
    suffix=2
    while [ -e "${{BASE_DST}}_${{suffix}}" ]; do
        suffix=$((suffix + 1))
    done
    DST="${{BASE_DST}}_${{suffix}}"
fi

mkdir -p "$(dirname "$DST")" "$(dirname "$TRASH")" "$(dirname "$COMPLETE_MARKER")"

rclone copy "$SRC" "$DST" --progress --transfers=4 --checkers=8 --size-only --fast-list
rclone check "$SRC" "$DST" --size-only
mv "$SRC" "$TRASH"
printf '%s\n' "$DST" > "$COMPLETE_MARKER"
rm -f "$ERROR_MARKER"
"""

    with open(move_script_path, 'w') as handle:
        handle.write(script_contents)

    os.chmod(move_script_path, 0o750)
    result = subprocess.run(['sbatch', move_script_path], capture_output=True, text=True)
    if result.returncode != 0:
        flash(f"Failed to submit move job for dataset {dataset.id}: {result.stderr.strip()}", "danger")
        return redirect(url_for('edit_dataset', dataset_id=dataset.id))

    dataset.moving = 1
    db.session.commit()
    flash(f"Move to /h20 submitted for dataset {dataset.id}.", "success")
    return redirect(url_for('edit_dataset', dataset_id=dataset.id))


@app.route('/datasets/new', methods=['GET', 'POST'])
@login_required
def create_dataset():
    form = DatasetForm()

    form.pi.choices = [(pi.id, pi.name) for pi in PI.query.all()]
    form.cl_number.choices = [(cl.id, cl.name) for cl in CLNumber.query.all()]

    if form.validate_on_submit():
        new_dataset = Dataset()
        form.populate_obj(new_dataset)
        new_dataset.created = datetime.now().strftime(settings.DATETIME_FORMAT)
        db.session.add(new_dataset)
        db.session.commit()
        flash("Dataset created successfully!", "success")
        return redirect(url_for(modality_list_endpoint(new_dataset.modality)))

    return render_template('create_dataset.html', form=form)



if __name__ == '__main__':
    from server import main

    main(app)
