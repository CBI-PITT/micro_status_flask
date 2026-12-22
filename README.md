# micro_status_flask_test — dataset web interface

Authenticated Flask web app for monitoring acquisition and processing of **RSCM** and
**MesoSPIM** datasets. It works with the SQLite database populated and maintained by the
RSCM/MesoSPIM slack bot ([`micro_status_test`](../micro_status_test/)) — the same file,
viewed and edited through a browser.

This is one half of a two-part system; the monitoring bot is the other half — see
[Related project](#related-project-micro_status_test).

> **Paths and hosts in this document** are deployment-specific placeholders:
> `<FS_ROOT>` = FastStore data root · `<HIVE_ROOT>` = Hive data root ·
> `<LOGIN_NODE>` = lab login node · `<SCHEDULER_HOST>` = online scheduler host ·
> `<USER>` = lab account name.
> Actual values live in `micro_status_flask/settings.py` (and the app config) on the server.

## How the two projects fit together

```mermaid
flowchart LR
    subgraph ACQ["Acquisition folders (FastStore)"]
        A1["<FS_ROOT>/Acquire/RSCM"]
        A2["<FS_ROOT>/Acquire/MesoSPIM"]
    end

    subgraph BOT["micro_status_test - monitor bot"]
        CS["check_status.py<br/>+ micro_status/ package"]
    end

    subgraph WEB["micro_status_flask_test - web UI (this repo)"]
        AUTH["LDAP login"] --> APP["Flask app (app.py)"]
    end

    DB[("RSCM_MesoSPIM_datasets.db<br/>shared SQLite database")]
    USERS["Lab users"]
    SLACK["Slack channel"]
    CLUSTER["The cluster<br/>SLURM / Dask"]
    HIVE["<HIVE_ROOT> (Hive storage)"]
    SCHED["<SCHEDULER_HOST>"]

    A1 -->|"new datasets"| CS
    A2 -->|"new datasets"| CS
    CS -->|"insert / update records"| DB
    CS -->|"status updates, warnings,<br/>daily summary"| SLACK
    CS -->|"sbatch, Dask, rclone jobs"| CLUSTER
    CLUSTER -->|"moves data"| HIVE
    CS -->|"instrument usage"| SCHED

    USERS -->|"browse, edit, restart,<br/>request moves"| AUTH
    APP -->|"read + edit records"| DB
    APP -.->|"move / restart jobs"| CLUSTER
```

The **shared SQLite database is the contract between the two projects**:

- the bot inserts datasets and continuously updates statuses, progress counters and flags;
- this web app lets authenticated lab members browse and edit the same records;
- edits made here (e.g. `paused`, `keep_composites`, restarts, move requests) are picked
  up by the bot on its next scan.

## Features

| Route | What it does |
|---|---|
| `/` | MesoSPIM dashboard (default page): dataset table filtered by modality, time (`week` / `month` / `year`) and PI. Non-admin users automatically see only their own PI's datasets; the admin account (role ID defined in code) can filter by any PI. |
| `/rscm` | RSCM dashboard: same table and filters, restricted to RSCM datasets. |
| `/datasets/<id>/edit` | Edit shared dataset fields and choose an available FastStore/Hive raw or decon copy for MesoSPIM tile tools. RSCM-specific fields appear only for RSCM datasets; unlisted fields and the created timestamp are left untouched. Saving returns to the modality page. |
| `/datasets/new` | Create a new record (sets the `created` timestamp). |
| `/datasets/<id>/restart` | Restart processing. MesoSPIM: invokes the production monitor's uv-managed `mesospim_utils_zarrv3` command to queue SLURM jobs with `--final-file-type ims`. RSCM: writes a stitch-queue file under `RSCM_FOLDER_STITCHING/queueStitch`. |
| `/datasets/<id>/move` | Move a dataset to `<HIVE_ROOT>`: generates an sbatch script (`rclone copy` → `rclone check` → source to trash, with complete/error markers) under `<FS_ROOT>/tmp/move_jobs`, submits it, sets `moving=1`. |
| `/datasets/<id>/mosaic` | Align MesoSPIM OME-Zarr 0.4/0.5 tiles on a zoomable z-plane and save the positions in `mosaic.json` in the selected copy's root. |
| `/datasets/<id>/virtual_stitched` | **View virtually stitched tiles**: reuses a matching `mosaic.json` in the selected copy, creates one from stage positions only when no manifest exists, and opens the mosaic in Neuroglancer in a new tab. An existing manifest that does not match the selected copy is left unchanged and the action fails with an explanation. |
| `/datasets/<id>/imaris_export` | Select Imaris export channels, source resolution level and tiles to replace with zeros for the selected copy. |
| `/datasets/<id>/export_imaris` | Submit the selected Imaris export to SLURM's `ai` partition (36 CPUs, 250 GB RAM). |
| `/datasets/<id>/restore_decon` | After the dataset move to Hive is complete, rename a trashed decon `.ome.zarr` acquisition back to its original FastStore `decon` directory without replacing an existing copy. |
| `/datasets/<id>/rerun_decon` | Move invalid/missing decon contents aside and queue only the MesoSPIM deconvolution stage from the corresponding raw copy. |
| `/login`, `/logout`, `/profile` | LDAP authentication (see below). |

## Authentication

- LDAP via `ldap3` (NTLM) against the institute's Windows domain
  (`ldap://<domain_server>:<domain_port>`).
- `flask_login` session management; the login route is rate-limited (`flask_limiter`).
- The logged-in username is matched against the `pi` table: lab members see that lab's
  datasets; the admin account (role ID defined in code) sees and can filter everything.
- A `bypass_auth` option exists in the auth config for testing only.

## Repository layout

| Path | Purpose |
|---|---|
| `micro_status_flask/app.py` | Flask app, routes, DB config, move/restart job generation |
| `micro_status_flask/server.py` | Single-port ASGI entry point mounting Flask and the virtual-Zarr service |
| `micro_status_flask/auth.py` | Login manager, LDAP auth, login/logout/profile routes, rate limiting |
| `micro_status_flask/models.py` | SQLAlchemy models (`Dataset`, `PI`, `CLNumber`) mapping the existing schema |
| `micro_status_flask/forms.py` | WTForms definitions (`DatasetForm`) |
| `micro_status_flask/mosaic.py` | Discover stage-positioned OME-Zarr tiles, render selected slices and save manifests |
| `micro_status_flask/dataset_copies.py` | Discover decon acquisitions in FastStore trash and restore them |
| `micro_status_flask/static/mosaic.js` | Tile alignment controls and viewport-aware image loading |
| `micro_status_flask/settings.py` | Paths shared with the bot (DB location, storage folders, move-jobs dir) |
| `micro_status_flask/templates/` | Jinja templates |
| `requirements-combined.txt` | Python 3.12 dependencies for both web apps and their tests |
| `micro_status_flask/data.db` | Stale local artifact — the real DB is at `<FS_ROOT>/RSCM_MesoSPIM_datasets.db` |

## Database

- The app points at the same shared database as the bot:
  `sqlite:////<FS_ROOT>/RSCM_MesoSPIM_datasets.db` (`SQLALCHEMY_DATABASE_URI`
  in `app.py`); some helpers also use `settings.DB_LOCATION` directly via `sqlite3`.
- The SQLAlchemy models map onto the schema created and maintained by the bot — **do not
  rename tables or columns**, and keep form fields aligned with model attributes so
  `form.populate_obj(...)` keeps working.
- Status vocabularies written by the bot: `imaging_status` = `in_progress` / `paused` /
  `finished`; `processing_status` = `not_started` / `started` / `stitched` /
  `moved_to_hive` / `denoised` / `built_ims` / `finished`.

## Setup & run (login node)

```bash
ssh <USER>@<LOGIN_NODE>
cd <path-to-micro_status_flask_test>  # repository root
conda create -n microstatus-neuroglancer -y python=3.12 pip
conda activate microstatus-neuroglancer
python -m pip install -r requirements-combined.txt
python -m pip install -e ../../mesospim_virtual_zarr_source/mesospim_virtual_zarr \
                      -e ../../peace/flask_file_browser_test
cd micro_status_flask
python app.py
```

The dashboard is at **http://<LOGIN_NODE>:1414**, with the virtual-Zarr
service and bundled Neuroglancer client on the same port under
`/virtual-zarr/`. Only one process needs to be started. Keep the external
`flask_file_browser/settings.ini` auth configuration available in the editable
`flask_file_browser` source tree; it supplies the Flask session and viewer-token
secret. The existing environments are not modified.

Notes:

- Start from **inside** `micro_status_flask/`: `app.py` imports sibling modules
  (`settings`, `auth`, `models`, `forms`) as top-level modules.
- `requirements-combined.txt` covers the PyPI dependencies; the two local
  editable installs above provide the mosaic engine and the existing auth config.
- The separate `requirements-viewer.txt` only covers the older tile-alignment
  viewer, not Neuroglancer or the combined server.
- `python3 -m compileall micro_status_flask` is the safe syntax check.

## Restart MesoSPIM processing

**Restart Processing** uses the same command as the production microstatus
monitor:

```text
uv run --project <mesospim_utils_zarrv3 project> python -u <project>/mesospim_utils/automated.py automated-method-slurm <dataset path> --final-file-type ims
```

Configure the uv executable, project root, and script path through
`MESOSPIM_PROCESSING_UV`, `MESOSPIM_PROCESSING_PROJECT`, and
`MESOSPIM_PROCESSING_SCRIPT` in `micro_status_flask/settings.py`. The dataset
path is resolved to whichever accessible copy exists: FastStore or Hive,
including the inferred Hive path for moved datasets whose record lacks
`path_on_hive`. If neither location is accessible, the button reports an error
without running `uv`. The resolved dataset path is passed as one subprocess
argument, including when it contains spaces. The RSCM queue file also uses the
resolved accessible path.
The button reports an error if the command fails to queue its jobs. With the
updated mesospim_utils pipeline, `ims` registers the tiles and exports them
directly to Imaris without a BigStitcher fusion stage.

## Rerun deconvolution only

On a MesoSPIM dataset's edit page, the **FastStore - decon** and **Hive - decon**
copy panels are shown when the corresponding raw copy exists, even if the decon
copy is missing. When that decon copy is missing or has no usable OME-Zarr
tiles, the panel offers **Rerun decon** (disabled with an explanation when the
corresponding raw copy is unavailable).

Rerun decon submits only the deconvolution stage of `automated-method-slurm`
through the configured `MESOSPIM_PROCESSING_UV`, `MESOSPIM_PROCESSING_PROJECT`,
and `MESOSPIM_PROCESSING_SCRIPT` settings. It reuses the existing
`mesospim_utils` metadata/objective/refractive-index setup, XML prerequisite,
and `decon_dir` SLURM submission, then stops without queueing BaSiCPy, gain
correction, BigStitcher alignment/fusion, or Imaris export. Any existing
invalid/partial decon contents are renamed into a timestamped
`_rerun_backup_*` directory inside the decon folder before submission; if
submission fails, they are moved back.

## MesoSPIM OME-Zarr tile alignment

On a MesoSPIM dataset's edit page, select an available **FastStore raw**,
**Hive raw**, **FastStore decon**, or **Hive decon** copy, then select
**Align OME-Zarr tiles**. The copy selector does not reload or submit the shared
edit form. The four tile tools operate only on the selected copy; the form,
**Restart Processing**, and **Move to Hive** still apply to the dataset record.
The viewer finds acquisitions in that copy's root (or one directory below).
It requires numbered, rectangular,
column-major `Tile0`, `Tile1`, ... OME-Zarr 0.4 (Zarr v2) or 0.5 (Zarr v3) groups
with stage translations in their multiscales metadata. Select an acquisition if
more than one is present.
If every tile reports the same XY stage translation, a matching `mosaic.json`
in the selected copy's root supplies the grid and positions instead. Without
one, the viewer cannot infer a tile grid.
Select a **Channel** to align each channel independently. **Plane** defaults to
XY; YZ displays a shared global X section, and XZ a shared global Y section.
Only tiles crossing the selected section are displayed. Orthogonal views scale
Z by its physical voxel spacing relative to Y or X. The section slider follows
the selected plane (Z, X, or Y). **Copy positions to other channels** replaces
the other channels' XYZ positions with those of the selected channel in the
preview; click **Save positions** to write them to `mosaic.json`.

The viewer starts at the middle z-plane with low-resolution images. Scroll to
zoom into the tiles in view and use the z and common contrast sliders. The
**Overlap view** starts in **Maximum** mode: at each displayed pixel, it shows
the brighter value from the overlapping tiles on the selected z-plane. Use
**Blend** to compare the translucent tiles instead. Switching modes composites
the already loaded images in the browser, without extra tile requests or a
projection through the z-stack. Select **Pan** to drag the image or **Move tiles**
to drag a tile into coarse alignment; in Move mode, dragging the background
still pans. In overlapping areas, the
topmost tile is selected. Use each tile's arrow buttons to move it one
source voxel at a time (Shift+arrow button moves ten). In XY, movement changes
X/Y; in YZ, Y/Z; and in XZ, X/Z. Changes in one view appear in the others.
**Load BigStitcher positions** discovers registered XMLs for the selected
acquisition, allows a choice if several are found, and previews the registered
positions in every channel. It does not write the manifest. The reported
ignored affine displacement and rounding indicate what integer tile placement
cannot reproduce. Tune each channel in any plane, then click
**Save positions** to create or update
`mosaic.json` in the selected copy's root. Existing positions for the selected
acquisition are loaded when reopening it. Each copy has a single `mosaic.json`,
so saving another acquisition within the same copy replaces that manifest.
Its `tiles` or `channels`, `rows`, `cols` and `positions_zyx` keys are compatible with
`mesospim_virtual_zarr`'s manifest loader; tile paths are relative to the
manifest. For multiple channels, top-level `positions_zyx` holds the first
channel's positions and subsequent channel entries hold their own
`positions_zyx`. The viewer reads source tiles without modifying them.

**Flip X** and **Flip Y** mirror the pixels *inside every tile* horizontally or
vertically (including all channels), just as `validate_tiles.py` does with
`--stage-direction-x -1` or `--stage-direction-y -1`. Each button toggles its
setting in the preview; **Save positions** writes the current positions and
flips to `mosaic.json`. The lighting preview, virtual
stitched viewer and Imaris export use the same settings; the original tiles are
not changed. The manifest stores these settings as `flip_x` and `flip_y`
booleans (both default to `false` for older manifests). `row_direction` and
`col_direction` are used by the virtual stitcher only when `positions_zyx` is
absent, to place tiles on an automatic grid; they do not flip tile pixels and
are omitted from manifests written by this alignment viewer.

The lighting and alignment viewers load coarse pyramid levels first and fetch
finer patches as needed. Both allow four patch requests in flight. The browser
caches source pixels and applies contrast and lighting gains when drawing, so
changing those controls does not fetch the patches again.
The server allows two Zarr reads at a time, with at most one expensive read.
Only coarse XY planes with an estimated decoded chunk footprint of 32 MiB or
less qualify as small reads. Full-resolution and orthogonal reads use the
expensive slot; the largest level-0 chunks in the supplied example expand to
roughly 550 MiB. Concurrent patch requests for the same XY plane share one
decode, and recently decoded planes are cached.

## Virtual stitched tiles in Neuroglancer

On a MesoSPIM dataset's edit page, select **View virtually stitched tiles**
(shown whenever OME-Zarr tiles are discovered in the selected copy). The route
reuses a matching `mosaic.json` in that copy's root, including manual positions
and per-channel colors. It creates one from the stage positions only when no
manifest exists. If a manifest exists but does not match the selected copy or
acquisition (for example because its tile paths point at a deleted `decon`
collection), the route leaves it unchanged and reports an error instead of
silently replacing it; the user must select the correct copy/acquisition,
correct its tile paths, or remove/rename it to regenerate from stage positions.
After preparation it opens a new tab with the virtually stitched mosaic in
Neuroglancer: a zoomed-out single-panel (XY) view showing
the whole dataset at a coarse pyramid level, one image layer per channel, an
initial position on the middle z/y/x plane of the volume and per-channel
display windows.

The new tab is served by [`mesospim_virtual_zarr`](../../mesospim_virtual_zarr_source/mesospim_virtual_zarr/)
inside the same Python 3.12 process as Flask. `server.py` mounts its FastAPI
app at `/virtual-zarr` and mounts Flask at `/`; Uvicorn serves both on port 1414.

- `VIRTUAL_ZARR_SERVICE_PATH` in `micro_status_flask/settings.py` is the
  same-origin mount path, not an address on another port.
- The viewer and chunk requests carry an expiring per-dataset token signed with
  this app's auth-configured secret key; the service uses that same key to verify
  tokens before reading `mosaic.json`, `gain.json` or any tile, and refuses
  requests for other datasets. A change of key invalidates existing logins and
  viewer links.
- The service serves the virtual OME-Zarr 0.5 chunks and the local Neuroglancer
  client (bundled with the `neuroglancer` package) from one origin, so no CORS
  or reverse proxy is needed. The bundled client is served under
  `/virtual-zarr/v/viewer/` because the python-integration build requires a
  `/v/.../` URL path segment to initialize; a cosmetic "Connecting to Python
  server" status at the bottom of the viewer is safe to ignore.
- Output chunks are composed on demand from the source tiles; first visits to a
  region are slower than a materialized stitched Zarr. Datasets stay loaded in a
  bounded RAM cache until the manifest or `gain.json` changes. Both Flask tile
  alignment and virtual chunk compositing now share process memory; the service
  still limits concurrent chunk work and runs with one Uvicorn worker.

## Export to Imaris

On a MesoSPIM edit page with OME-Zarr tiles, **Export to Imaris** opens a
settings page for the selected copy. All channels and source resolution level 0
are selected initially. Choose channels, choose which source level Imaris will
treat as full resolution (ImarisWriter builds the IMS pyramid from that level),
and preview the tiles at different z-planes and channels. Clicking a tile
toggles its green check to a red cross; crossed-out tile numbers are replaced
with zeros in **all exported channels**, before blending. Source tiles and
Neuroglancer's virtual mosaic are not changed. Selections are for this export
only; reopening the page restores the defaults.

The export uses the same `mosaic.json` as the virtual-stitched viewer. A
stage-position manifest is created only when no manifest exists; an existing
non-matching manifest is left unchanged and the export fails with an
explanation (see above). It submits
`virtual_mesospim.export_ims` using the Python interpreter
in `IMARIS_EXPORT_PYTHON` for Zarr v2-only selected channels, or
`IMARIS_EXPORT_ZARR3_PYTHON` when a selected tile uses OME-Zarr 0.5/Zarr v3. A small
launcher preloads the native PyImarisWriter library before importing NumPy or
Zarr, so the Zarr-3-capable interpreter can use the same writer. The job
requests the `ai` partition, 36 CPUs and 250 GB RAM; its starting settings
are 4 reader threads, 16 writer threads, 16 prefetched output blocks, and a
bounded 16 GiB (v2) or 32 GiB (v3/mixed) decoded source cache. The shared
exporter uses partial reads for local v2 Blosc chunks under Zarr 2 and caches
Z slabs within logical source chunks under Zarr 3, including sharded inputs.
The completed file is written to
`<selected-copy>/virtual_ims/<acquisition>__<selected-channels>__L<level>.ims`
(for example, `scan__Ch488-Ch561__L0.ims`); the exporter refuses to overwrite
an existing file with the same name, even if different tiles were crossed out.
Zero-valued regions generally compress more effectively than noise, although
the exact savings depend on overlaps and compression blocks. The SLURM script
and export log are written
next to the IMS file in `<selected-copy>/virtual_ims/`. The page reports the job
ID, output and log location.
The existing `imaris_file_path` database field is not changed. Only one job per
dataset copy can be queued or running at a time for the submitting account.

## Restore a trashed decon acquisition

The monitor moves decon `.ome.zarr` acquisition directories (not the whole
`decon` directory) to the corresponding dataset-relative location under
`DECON_TRASH_LOCATION` on FastStore. When one is present, the edit page lists
it under **Decon in FastStore trash**. Once the dataset's move to Hive has
finished (`moved=1`, `moving=0`), **Restore to FastStore** renames that
acquisition to its original `<FastStore dataset>/decon/` path, creating parent
directories if the original dataset folder has moved. It never overwrites an
existing acquisition or transfers the trashed copy to Hive. Each restore
request is authenticated and signed for the specific dataset and acquisition;
the server checks the paths and move status again before renaming. The monitor
normally removes FastStore trash after three days, and may purge it earlier
when space is low, so restore is offered only while the acquisition exists.

## External auth config

`setup_auth()` in `auth.py` reads an INI-style config file via
`flask_file_browser.routes.settings` (lives outside this repo). Expected sections/keys:

| Section | Keys |
|---|---|
| `[auth]` | `secret_key`, `login_limit`, `bypass_auth`, `domain_server`, `domain_port`, `domain_name` |
| `[app]` | `name` |
| `[GA4]` | `gtag` |

## Caveats & warnings

- `app.py` starts one Uvicorn worker on `0.0.0.0:1414` without a debug reloader.
- Mutating routes (edit, create, restart, move) are `@login_required`; both
  dashboards (`/`, `/rscm`) are as well.
- Edits write to the **live** database — the bot picks up changes on its next scan.
- `data.db` in the repo is a local artifact; the real database is external.

## Related project: micro_status_test

[`micro_status_test`](../micro_status_test/) is the monitoring bot that populates this
app's database: it discovers datasets in the acquisition folders, tracks imaging and
processing progress, posts Slack updates and warnings, submits cluster work and moves
data to `<HIVE_ROOT>`. Without the bot this app just shows an empty (or stale) database — see
the diagram at the top.
