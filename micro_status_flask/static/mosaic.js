(() => {
    'use strict';

    const config = JSON.parse(document.getElementById('mosaic-config').textContent);
    const data = config.data;
    const positionsByChannel = data.positions_by_channel.map(channel =>
        channel.map(position => position.slice()));
    let channelIndex = 0;
    let plane = 'xy';
    let flipX = data.flip_x;
    let flipY = data.flip_y;
    const baseWidth = data.tiles_by_channel[0][0].levels.at(-1).width;
    const status = document.getElementById('viewer-status');
    const zInput = document.getElementById('z-plane');
    const lowInput = document.getElementById('contrast-low');
    const highInput = document.getElementById('contrast-high');
    const sectionValues = { xy: Number(zInput.value), yz: null, xz: null };
    const overlapButtons = [
        [document.getElementById('overlap-maximum'), 'maximum'],
        [document.getElementById('overlap-blend'), 'blend']
    ];
    const bounds = data.contrast;
    const step = Number.isInteger(bounds.max) && Number.isInteger(bounds.min)
        ? 1 : Math.max((bounds.max - bounds.min) / 1000, 0.0001);
    for (const input of [lowInput, highInput]) {
        input.min = bounds.min;
        input.max = bounds.max;
        input.step = step;
    }
    lowInput.value = bounds.low;
    highInput.value = bounds.high;

    if (!window.OpenSeadragon) {
        status.textContent = 'The zoomable image viewer could not be loaded.';
        return;
    }

    const viewer = OpenSeadragon({
        id: 'tile-viewer', showNavigationControl: false, imageLoaderLimit: 2,
        maxImageCacheCount: 120, immediateRender: true, blendTime: 0.1,
        visibilityRatio: 0.1
    });
    window.__mosaicDebugViewer = viewer;
    const items = [];
    const overlays = [];
    let dirty = false;
    let reloadTimer;
    let moveMode = false;
    let overlapMode = 'maximum';
    let drag = null;
    let notice = '';

    function positions() { return positionsByChannel[channelIndex]; }

    function axes() {
        return plane === 'xy' ? { horizontal: 2, vertical: 1, factor: 1, fixed: 0 }
            : plane === 'yz' ? { horizontal: 1, vertical: 0,
                factor: data.z_aspect_y, fixed: 2 }
            : { horizontal: 2, vertical: 0, factor: data.z_aspect_x, fixed: 1 };
    }

    function levelsFor(i) {
        return data.tiles_by_channel[channelIndex][i].levels.map(level => plane === 'xy'
            ? { width: level.width, height: level.height }
            : plane === 'yz' ? { width: level.height, height: level.yz_height }
                : { width: level.width, height: level.xz_height });
    }

    function sectionBounds() {
        const axis = axes().fixed;
        let minimum = Infinity;
        let maximum = -Infinity;
        positions().forEach((position, i) => {
            const base = data.tiles_by_channel[channelIndex][i].levels.at(-1);
            const length = axis === 0 ? base.depth : axis === 1 ? base.height : base.width;
            minimum = Math.min(minimum, position[axis]);
            maximum = Math.max(maximum, position[axis] + length - 1);
        });
        return [minimum, maximum];
    }

    function updateSection() {
        const [minimum, maximum] = sectionBounds();
        zInput.min = minimum;
        zInput.max = maximum;
        if (sectionValues[plane] === null) {
            const first = data.tiles_by_channel[channelIndex][0].levels.at(-1);
            const length = axes().fixed === 0 ? first.depth
                : axes().fixed === 1 ? first.height : first.width;
            sectionValues[plane] = positions()[0][axes().fixed] + Math.floor(length / 2);
        }
        zInput.value = Math.max(minimum, Math.min(maximum, sectionValues[plane]));
        sectionValues[plane] = Number(zInput.value);
        document.getElementById('slice-axis').textContent = plane === 'xy' ? 'Z'
            : plane === 'yz' ? 'X' : 'Y';
        updateLabels();
    }

    function intersects(i) {
        const axis = axes().fixed;
        const base = data.tiles_by_channel[channelIndex][i].levels.at(-1);
        const length = axis === 0 ? base.depth : axis === 1 ? base.height : base.width;
        return Number(zInput.value) >= positions()[i][axis] &&
            Number(zInput.value) < positions()[i][axis] + length;
    }

    function message(text, error = false) {
        status.textContent = text;
        status.className = error ? 'mb-2 text-danger' : 'mb-2 text-muted';
    }

    function showControls() {
        if (!viewer.viewport) return;
        const width = viewer.viewport.deltaPixelsFromPoints(
            new OpenSeadragon.Point(levelsFor(0).at(-1).width / baseWidth, 0)
        ).x;
        overlays.filter(Boolean).forEach(overlay => {
            overlay.classList.toggle('is-hidden', width < 90);
        });
    }

    function positionPoint(i) {
        const { horizontal, vertical, factor } = axes();
        return new OpenSeadragon.Point(positions()[i][horizontal] / baseWidth,
            positions()[i][vertical] * factor / baseWidth);
    }

    function centerPoint(i) {
        const tile = levelsFor(i).at(-1);
        const origin = positionPoint(i);
        return new OpenSeadragon.Point(
            origin.x + tile.width / (2 * baseWidth),
            origin.y + tile.height / (2 * baseWidth)
        );
    }

    function moveTile(i, vertical, horizontal) {
        if (!vertical && !horizontal) return;
        const axis = axes();
        positions()[i][axis.vertical] += vertical;
        positions()[i][axis.horizontal] += horizontal;
        items[i].setPosition(positionPoint(i), true);
        viewer.updateOverlay(overlays[i], centerPoint(i), OpenSeadragon.Placement.CENTER);
        dirty = true;
        updateSection();
        message(notice || 'Unsaved tile positions.');
    }

    function makeOverlay(i) {
        const element = document.createElement('div');
        element.className = 'tile-arrows';
        element.innerHTML = `<button class="up" data-dy="-1" aria-label="Move tile ${i} up">↑</button>
            <button class="left" data-dx="-1" aria-label="Move tile ${i} left">←</button>
            <span class="number">${i}</span>
            <button class="right" data-dx="1" aria-label="Move tile ${i} right">→</button>
            <button class="down" data-dy="1" aria-label="Move tile ${i} down">↓</button>`;
        for (const eventName of ['pointerdown', 'pointerup', 'dblclick', 'wheel']) {
            element.addEventListener(eventName, event => event.stopPropagation());
        }
        element.addEventListener('click', event => {
            const button = event.target.closest('button');
            if (!button) return;
            event.stopPropagation();
            const amount = event.shiftKey ? 10 : 1;
            moveTile(i, Number(button.dataset.dy || 0) * amount,
                Number(button.dataset.dx || 0) * amount);
        });
        return element;
    }

    function sourceFor(i) {
        const levels = levelsFor(i);
        const source = new OpenSeadragon.TileSource({
            width: levels.at(-1).width, height: levels.at(-1).height,
            tileSize: data.tile_size, minLevel: 0, maxLevel: levels.length - 1
        });
        source.getLevelScale = level => levels[level].width / levels.at(-1).width;
        source.getNumTiles = level => new OpenSeadragon.Point(
            Math.ceil(levels[level].width / data.tile_size),
            Math.ceil(levels[level].height / data.tile_size)
        );
        source.getTileUrl = (level, x, y) => `${config.image_root}/${i}/${level}/${x}/${y}.png` +
            `?plane=${plane}&section=${zInput.value}&channel=${channelIndex}` +
            `&lo=${lowInput.value}&hi=${highInput.value}` +
            `&flip_x=${Number(flipX)}&flip_y=${Number(flipY)}` +
            `&p_z=${positions()[i][0]}&p_y=${positions()[i][1]}&p_x=${positions()[i][2]}` +
            (config.copy ? `&copy=${encodeURIComponent(config.copy)}` : '');
        return source;
    }

    function applyOverlapMode(image) {
        image.setOpacity(overlapMode === 'maximum' ? 1 : 0.8);
        image.setCompositeOperation(overlapMode === 'maximum' ? 'lighten' : null);
    }

    function setOverlapMode(mode) {
        overlapMode = mode;
        for (const [button, value] of overlapButtons) {
            const active = value === mode;
            button.classList.toggle('active', active);
            button.setAttribute('aria-pressed', String(active));
        }
        // Compositing happens on the canvas; changing modes reuses loaded PNGs.
        items.filter(Boolean).forEach(applyOverlapMode);
    }

    function drawImages(preserveView = false) {
        drag = null;
        const viewportBounds = preserveView && viewer.viewport ? viewer.viewport.getBounds(true) : null;
        viewer.clearOverlays();
        viewer.world.removeAll();
        items.length = 0;
        overlays.length = 0;
        let added = 0;
        const visible = positions().filter((_, i) => intersects(i)).length;
        if (!visible) {
            message('No tiles intersect the selected plane.');
            return;
        }
        positions().forEach((position, i) => {
            if (!intersects(i)) return;
            const tile = levelsFor(i).at(-1);
            const origin = positionPoint(i);
            viewer.addTiledImage({
                tileSource: sourceFor(i), x: origin.x, y: origin.y,
                width: tile.width / baseWidth,
                opacity: overlapMode === 'maximum' ? 1 : 0.8,
                compositeOperation: overlapMode === 'maximum' ? 'lighten' : null,
                success: event => {
                    items[i] = event.item;
                    applyOverlapMode(event.item);
                    const overlay = makeOverlay(i);
                    overlays[i] = overlay;
                    viewer.addOverlay({ element: overlay, location: centerPoint(i),
                        placement: OpenSeadragon.Placement.CENTER, checkResize: false });
                    if (++added === visible) {
                        if (viewportBounds) viewer.viewport.fitBounds(viewportBounds, true);
                        else viewer.viewport.goHome(true);
                        showControls();
                        message(notice || (dirty ? 'Unsaved tile positions.' : 'Tiles loaded.'));
                    }
                },
                error: () => message(`Could not load tile ${i}.`, true)
            });
        });
    }

    function updateLabels() {
        document.getElementById('z-value').textContent =
            `${zInput.value} (${zInput.min}–${zInput.max})`;
        document.getElementById('contrast-value').textContent =
            `${Number(lowInput.value).toFixed(1)} – ${Number(highInput.value).toFixed(1)}`;
    }

    function queueReload() {
        sectionValues[plane] = Number(zInput.value);
        updateLabels();
        clearTimeout(reloadTimer);
        reloadTimer = setTimeout(() => drawImages(true), 300);
    }

    zInput.addEventListener('input', queueReload);
    lowInput.addEventListener('input', () => {
        if (Number(lowInput.value) >= Number(highInput.value)) {
            lowInput.value = Number(highInput.value) - step;
        }
        queueReload();
    });
    highInput.addEventListener('input', () => {
        if (Number(highInput.value) <= Number(lowInput.value)) {
            highInput.value = Number(lowInput.value) + step;
        }
        queueReload();
    });
    viewer.addHandler('viewport-change', showControls);
    viewer.addHandler('tile-load-failed', () => message('An image patch could not be loaded.', true));

    function setMode(shouldMove) {
        moveMode = shouldMove;
        drag = null;
        for (const [id, active] of [['pan-mode', !moveMode], ['move-mode', moveMode]]) {
            const button = document.getElementById(id);
            button.classList.toggle('active', active);
            button.setAttribute('aria-pressed', String(active));
        }
        document.getElementById('tile-viewer').classList.toggle('move-mode', moveMode);
        message(notice || (dirty ? 'Unsaved tile positions.' :
            moveMode ? 'Move mode: drag a tile to reposition it.' : 'Pan mode: drag to navigate.'));
    }

    function tileAt(viewportPoint) {
        // In an overlap, select the topmost tile as drawn by OpenSeadragon.
        for (let index = viewer.world.getItemCount() - 1; index >= 0; index--) {
            const image = viewer.world.getItemAt(index);
            const bounds = image.getBounds(true);
            if (viewportPoint.x >= bounds.x && viewportPoint.x < bounds.x + bounds.width &&
                    viewportPoint.y >= bounds.y && viewportPoint.y < bounds.y + bounds.height) {
                return items.indexOf(image);
            }
        }
        return -1;
    }

    viewer.addHandler('canvas-press', event => {
        if (!moveMode || (event.pointerType && !['mouse', 'pen'].includes(event.pointerType))) {
            return;
        }
        const point = viewer.viewport.pointFromPixel(event.position, true);
        const index = tileAt(point);
        if (index >= 0) {
            drag = { index, startPointer: event.position, startPosition: positions()[index].slice(),
                moved: false };
        }
    });
    viewer.addHandler('canvas-drag', event => {
        if (!drag) return;
        event.preventDefaultAction = true;
        const offset = viewer.viewport.deltaPointsFromPixels(new OpenSeadragon.Point(
            event.position.x - drag.startPointer.x,
            event.position.y - drag.startPointer.y
        ), true);
        const axis = axes();
        const vertical = drag.startPosition[axis.vertical] +
            Math.round(offset.y * baseWidth / axis.factor);
        const horizontal = drag.startPosition[axis.horizontal] +
            Math.round(offset.x * baseWidth);
        const dy = vertical - positions()[drag.index][axis.vertical];
        const dx = horizontal - positions()[drag.index][axis.horizontal];
        if (dy || dx) {
            moveTile(drag.index, dy, dx);
            drag.moved = true;
        }
    });
    viewer.addHandler('canvas-drag-end', event => {
        if (drag) event.preventDefaultAction = true;
        drag = null;
    });
    viewer.addHandler('canvas-release', () => {
        if (drag && !drag.moved) drag = null;
    });
    document.getElementById('pan-mode').addEventListener('click', () => setMode(false));
    document.getElementById('move-mode').addEventListener('click', () => setMode(true));
    for (const [button, mode] of overlapButtons) {
        button.addEventListener('click', () => setOverlapMode(mode));
    }
    document.getElementById('zoom-in').addEventListener('click', () => {
        viewer.viewport.zoomBy(1.5);
        viewer.viewport.applyConstraints();
    });
    document.getElementById('zoom-out').addEventListener('click', () => {
        viewer.viewport.zoomBy(1 / 1.5);
        viewer.viewport.applyConstraints();
    });
    const saveButton = document.getElementById('save-positions');
    const loadButton = document.getElementById('load-bigstitcher');
    const copyButton = document.getElementById('copy-channel-positions');
    const previewButton = document.getElementById('preview-bigstitcher');
    const xmlChoice = document.getElementById('bigstitcher-choice');
    const xmlSelector = document.getElementById('bigstitcher-xml');
    const flipXButton = document.getElementById('flip-x');
    const flipYButton = document.getElementById('flip-y');
    function updateFlips() {
        for (const [button, active] of [[flipXButton, flipX], [flipYButton, flipY]]) {
            button.classList.toggle('active', active);
            button.setAttribute('aria-pressed', String(active));
        }
    }
    async function savePositions() {
        for (const button of [saveButton, loadButton, copyButton, flipXButton, flipYButton]) {
            button.disabled = true;
        }
        message('Saving positions…');
        function payload() {
            return JSON.stringify({ positions_zyx: positionsByChannel[0],
                channels: data.channels.map((name, index) =>
                    ({ name, positions_zyx: positionsByChannel[index] })),
                flip_x: flipX, flip_y: flipY });
        }
        const snapshot = payload();
        try {
            const response = await fetch(config.save_url, {
                method: 'POST', credentials: 'same-origin',
                headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': config.csrf_token },
                body: snapshot
            });
            if (response.redirected) {
                throw new Error('Sign-in expired. Sign in again before saving.');
            }
            const contentType = response.headers.get('Content-Type') || '';
            const result = contentType.includes('application/json')
                ? await response.json() : null;
            if (!response.ok || !result) {
                throw new Error(result?.error || `Save failed (${response.status}).`);
            }
            dirty = snapshot !== payload();
            if (!dirty) notice = '';
            message(dirty ? 'Saved; newer tile movements are unsaved.' : result.message);
        } catch (error) {
            message(error.message, true);
        } finally {
            for (const button of [saveButton, loadButton, flipXButton, flipYButton]) {
                button.disabled = false;
            }
            copyButton.disabled = data.channels.length < 2;
        }
    }
    saveButton.addEventListener('click', savePositions);
    async function jsonResponse(url, options = {}) {
        const response = await fetch(url, { credentials: 'same-origin', ...options });
        if (response.redirected) throw new Error('Sign-in expired. Sign in again.');
        const result = (response.headers.get('Content-Type') || '').includes('application/json')
            ? await response.json() : null;
        if (!response.ok || !result) {
            throw new Error(result?.error || `Could not load registration (${response.status}).`);
        }
        return result;
    }
    async function previewBigStitcher(xml) {
        if (dirty && !window.confirm('Replace unsaved positions in every channel?')) return;
        loadButton.disabled = true;
        previewButton.disabled = true;
        copyButton.disabled = true;
        message('Loading BigStitcher registration…');
        try {
            const result = await jsonResponse(config.preview_url, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': config.csrf_token },
                body: JSON.stringify({ xml })
            });
            positionsByChannel.splice(0, positionsByChannel.length,
                ...result.positions_by_channel.map(channel => channel.map(p => p.slice())));
            dirty = true;
            notice = `Loaded ${xml} (unsaved). ${result.warnings.join(' ')}`;
            xmlChoice.classList.add('d-none');
            updateSection();
            drawImages();
        } catch (error) {
            message(error.message, true);
        } finally {
            loadButton.disabled = false;
            previewButton.disabled = false;
            copyButton.disabled = data.channels.length < 2;
        }
    }
    loadButton.addEventListener('click', async () => {
        loadButton.disabled = true;
        message('Searching for BigStitcher XMLs…');
        try {
            const { xmls } = await jsonResponse(config.xmls_url);
            if (!xmls.length) throw new Error('No BigStitcher XML found for this acquisition.');
            if (xmls.length === 1) {
                await previewBigStitcher(xmls[0]);
            } else {
                xmlSelector.replaceChildren(...xmls.map(xml => new Option(xml, xml)));
                xmlChoice.classList.remove('d-none');
                message('Select the registered BigStitcher XML to preview.');
            }
        } catch (error) {
            message(error.message, true);
        } finally {
            loadButton.disabled = false;
        }
    });
    previewButton.addEventListener('click', () => previewBigStitcher(xmlSelector.value));
    flipXButton.addEventListener('click', () => {
        flipX = !flipX;
        updateFlips();
        dirty = true;
        drawImages(true);
    });
    flipYButton.addEventListener('click', () => {
        flipY = !flipY;
        updateFlips();
        dirty = true;
        drawImages(true);
    });
    document.getElementById('channel').addEventListener('change', event => {
        channelIndex = Number(event.target.value);
        updateSection();
        drawImages();
    });
    copyButton.addEventListener('click', () => {
        const source = positionsByChannel[channelIndex];
        const differs = positionsByChannel.some((channel, index) =>
            index !== channelIndex && channel.some((position, tile) =>
                position.some((value, axis) => value !== source[tile][axis])));
        if (!differs) {
            message(`All channels already have ${data.channels[channelIndex]}'s tile positions.`);
            return;
        }
        if (!window.confirm(`Copy all XYZ tile positions from ${data.channels[channelIndex]} ` +
                'to the other channels? Their current positions, including unsaved edits, will be replaced.')) {
            return;
        }
        positionsByChannel.forEach((channel, index) => {
            if (index !== channelIndex) {
                positionsByChannel[index] = source.map(position => position.slice());
            }
        });
        dirty = true;
        notice = `Copied positions from ${data.channels[channelIndex]} to other channels (unsaved).`;
        message(notice);
    });
    document.getElementById('plane').addEventListener('change', event => {
        plane = event.target.value;
        updateSection();
        drawImages();
    });
    const selector = document.getElementById('acquisition');
    if (selector) selector.addEventListener('change', () => {
        if (dirty && !window.confirm('Discard unsaved tile positions?')) {
            selector.value = new URLSearchParams(window.location.search).get('acquisition') || '0';
            return;
        }
        const url = new URL(config.viewer_url, window.location.href);
        url.searchParams.set('acquisition', selector.value);
        if (config.copy) url.searchParams.set('copy', config.copy);
        window.location.href = url.href;
    });
    window.addEventListener('beforeunload', event => {
        if (dirty) {
            event.preventDefault();
            event.returnValue = '';
        }
    });
    updateLabels();
    updateSection();
    updateFlips();
    drawImages();
})();
