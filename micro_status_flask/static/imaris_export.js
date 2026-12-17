(() => {
    'use strict';

    const config = JSON.parse(document.getElementById('imaris-config').textContent);
    const data = config.data;
    const positionsByChannel = data.positions_by_channel;
    const baseWidth = data.tiles[0].levels.at(-1).width;
    const zeroTiles = new Set();
    const status = document.getElementById('viewer-status');
    const zInput = document.getElementById('z-plane');
    const lowInput = document.getElementById('contrast-low');
    const highInput = document.getElementById('contrast-high');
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
    let channelIndex = 0;
    let reloadTimer;

    if (!window.OpenSeadragon) {
        status.textContent = 'The zoomable image viewer could not be loaded.';
        return;
    }
    const viewer = OpenSeadragon({
        id: 'tile-viewer', showNavigationControl: false, imageLoaderLimit: 2,
        maxImageCacheCount: 120, immediateRender: true, blendTime: 0.1,
        visibilityRatio: 0.1
    });
    const overlays = [];

    function positions() { return positionsByChannel[channelIndex]; }

    function updateZRange() {
        const [minimum, maximum] = data.z_ranges[channelIndex];
        zInput.min = minimum;
        zInput.max = maximum;
        zInput.value = Math.max(minimum, Math.min(maximum, Number(zInput.value)));
        updateLabels();
    }

    function message(text, error = false) {
        status.textContent = text;
        status.className = error ? 'mb-2 text-danger' : 'mb-2 text-muted';
    }

    function updateBadge(i) {
        const button = overlays[i]?.querySelector('button');
        if (!button) return;
        const zeroed = zeroTiles.has(i);
        button.className = zeroed ? 'zeroed' : 'included';
        button.textContent = zeroed ? '×' : '✓';
        button.setAttribute('aria-label', `${zeroed ? 'Restore' : 'Zero'} tile ${i} in all channels`);
        button.setAttribute('aria-pressed', String(zeroed));
        button.title = `Tile ${i}: ${zeroed ? 'replace with zeros' : 'export normally'}`;
    }

    function toggleTile(i) {
        if (zeroTiles.has(i)) zeroTiles.delete(i);
        else zeroTiles.add(i);
        document.getElementById('zero-tiles').value = JSON.stringify([...zeroTiles].sort((a, b) => a - b));
        updateBadge(i);
        message(`${zeroTiles.size} tile${zeroTiles.size === 1 ? '' : 's'} replaced with zeros in all channels.`);
    }

    function makeOverlay(i) {
        const element = document.createElement('div');
        element.className = 'tile-export';
        const button = document.createElement('button');
        button.type = 'button';
        button.addEventListener('click', event => {
            event.stopPropagation();
            toggleTile(i);
        });
        element.appendChild(button);
        for (const eventName of ['pointerdown', 'pointerup', 'dblclick', 'wheel']) {
            element.addEventListener(eventName, event => event.stopPropagation());
        }
        return element;
    }

    function sourceFor(i) {
        const levels = data.tiles[i].levels;
        const source = new OpenSeadragon.TileSource({
            width: levels.at(-1).width, height: levels.at(-1).height,
            tileSize: data.tile_size, minLevel: 0, maxLevel: levels.length - 1
        });
        source.getLevelScale = level => levels[level].width / levels.at(-1).width;
        source.getNumTiles = level => new OpenSeadragon.Point(
            Math.ceil(levels[level].width / data.tile_size),
            Math.ceil(levels[level].height / data.tile_size)
        );
        source.getTileUrl = (level, x, y) => `${config.image_root}/${channelIndex}/${i}/${level}/${x}/${y}.png` +
            `?z=${zInput.value}&lo=${lowInput.value}&hi=${highInput.value}` +
            `&gain=${data.gains[channelIndex][i]}&flip_x=${Number(data.flip_x)}` +
            `&flip_y=${Number(data.flip_y)}` +
            (config.copy ? `&copy=${encodeURIComponent(config.copy)}` : '');
        return source;
    }

    function drawImages(preserveView = false) {
        const bounds = preserveView && viewer.viewport ? viewer.viewport.getBounds(true) : null;
        viewer.clearOverlays();
        viewer.world.removeAll();
        overlays.length = 0;
        let added = 0;
        data.tiles.forEach((tile, i) => {
            const width = tile.levels.at(-1).width;
            const height = tile.levels.at(-1).height;
            viewer.addTiledImage({
                tileSource: sourceFor(i), x: positions()[i][2] / baseWidth,
                y: positions()[i][1] / baseWidth, width: width / baseWidth,
                opacity: 0.8,
                success: () => {
                    overlays[i] = makeOverlay(i);
                    viewer.addOverlay({
                        element: overlays[i],
                        location: new OpenSeadragon.Point(
                            (positions()[i][2] + width / 2) / baseWidth,
                            (positions()[i][1] + height / 2) / baseWidth),
                        placement: OpenSeadragon.Placement.CENTER, checkResize: false
                    });
                    updateBadge(i);
                    if (++added === data.tiles.length) {
                        if (bounds) viewer.viewport.fitBounds(bounds, true);
                        else viewer.viewport.goHome(true);
                        message('Click a tile to change its export status.');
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
        updateLabels();
        clearTimeout(reloadTimer);
        reloadTimer = setTimeout(() => drawImages(true), 300);
    }

    viewer.addHandler('canvas-click', event => {
        if (!event.quick) return;
        const point = viewer.viewport.pointFromPixel(event.position);
        const x = point.x * baseWidth;
        const y = point.y * baseWidth;
        // Match the drawing order in overlapping regions: the last tile is on top.
        for (let i = data.tiles.length - 1; i >= 0; i--) {
            const tile = data.tiles[i].levels.at(-1);
            if (x >= positions()[i][2] && x < positions()[i][2] + tile.width &&
                y >= positions()[i][1] && y < positions()[i][1] + tile.height) {
                event.preventDefaultAction = true;
                toggleTile(i);
                break;
            }
        }
    });
    viewer.addHandler('tile-load-failed', () => message('An image patch could not be loaded.', true));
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
    document.getElementById('zoom-in').addEventListener('click', () => {
        viewer.viewport.zoomBy(1.5);
        viewer.viewport.applyConstraints();
    });
    document.getElementById('zoom-out').addEventListener('click', () => {
        viewer.viewport.zoomBy(1 / 1.5);
        viewer.viewport.applyConstraints();
    });
    document.getElementById('channel').addEventListener('change', event => {
        channelIndex = Number(event.target.value);
        updateZRange();
        drawImages();
    });
    const acquisitionSelector = document.getElementById('acquisition');
    if (acquisitionSelector) acquisitionSelector.addEventListener('change', () => {
        const url = new URL(config.viewer_url, window.location.href);
        url.searchParams.set('acquisition', acquisitionSelector.value);
        if (config.copy) url.searchParams.set('copy', config.copy);
        window.location.href = url.href;
    });
    const levelInput = document.getElementById('level');
    const exportChannels = [...document.querySelectorAll('input[name="channels"]')];
    function updateLevels() {
        const selected = exportChannels.filter(input => input.checked).map(input => Number(input.value));
        for (const option of levelInput.options) {
            option.disabled = selected.some(index => Number(option.value) >= config.channel_levels[index]);
        }
        if (levelInput.selectedOptions[0]?.disabled) levelInput.value = '0';
    }
    exportChannels.forEach(input => input.addEventListener('change', updateLevels));
    document.getElementById('export-form').addEventListener('submit', event => {
        if (!exportChannels.some(input => input.checked)) {
            event.preventDefault();
            message('Select at least one channel to export.', true);
        }
    });
    updateLevels();
    updateZRange();
    updateLabels();
    drawImages();
})();
