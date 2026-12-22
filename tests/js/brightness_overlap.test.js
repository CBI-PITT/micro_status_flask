const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const scriptPath = path.resolve(__dirname, '../../micro_status_flask/static/brightness.js');
const source = fs.readFileSync(scriptPath, 'utf8');
const pyramidSource = fs.readFileSync(path.join(path.dirname(scriptPath), 'pyramid_tiles.js'), 'utf8');

function createElement(tagName = 'div') {
    const listeners = {};
    return {
        tagName: tagName.toUpperCase(),
        textContent: '',
        className: '',
        innerHTML: '',
        value: '',
        min: '',
        max: '',
        step: '',
        classList: { toggle() {} },
        addEventListener(name, handler) {
            (listeners[name] ||= []).push(handler);
        },
        dispatch(name, event = {}) {
            for (const handler of listeners[name] || []) handler({ target: this, ...event });
        },
        querySelector() {
            return createElement('span');
        }
    };
}

function loadBrightness(fetch) {
    const elements = new Map();
    const ids = [
        'viewer-status', 'z-plane', 'z-value', 'contrast-low', 'contrast-high',
        'contrast-value', 'channel', 'zoom-in', 'zoom-out', 'save-gains', 'tile-viewer'
    ];
    for (const id of ids) elements.set(id, createElement());
    elements.get('z-plane').value = '2';
    const configElement = createElement('script');
    configElement.textContent = JSON.stringify({
        data: {
            tiles: [
                { levels: [{ width: 8, height: 8 }] },
                { levels: [{ width: 8, height: 8 }] }
            ],
            positions_by_channel: [[[0, 0, 0], [0, 0, 4]]],
            gains: [[1, 1]],
            gain_limits: [0.1, 4],
            channels: ['Ch488'],
            z_ranges: [[0, 4]],
            contrast: { min: 0, max: 255, low: 0, high: 255 },
            arms: ['L', 'R'],
            flip_x: false,
            flip_y: false,
            saved: false,
            tile_size: 8
        },
        image_root: '/datasets/1/brightness/tiles/0',
        viewer_url: '/datasets/1/brightness',
        copy: null,
        csrf_token: 'token'
    });
    elements.set('brightness-config', configElement);

    const additions = [];
    const items = [];
    const overlays = [];
    const worldItems = [];
    let redraws = 0;

    class Point {
        constructor(x, y) {
            this.x = x;
            this.y = y;
        }
    }

    function createItem() {
        return {
            opacity: 'unset',
            compositeOperation: 'unset',
            setOpacity(value) {
                this.opacity = value;
            },
            setCompositeOperation(value) {
                this.compositeOperation = value;
            }
        };
    }

    const viewer = {
        world: {
            removeAll() {
                worldItems.length = 0;
            }
        },
        clearOverlays() {
            overlays.length = 0;
        },
        addOverlay(options) {
            overlays.push(options.element);
        },
        addHandler() {},
        forceRedraw() { redraws++; },
        viewport: {
            getBounds() {
                return { x: 0, y: 0, width: 1, height: 1 };
            },
            fitBounds() {},
            goHome() {},
            zoomBy() {},
            applyConstraints() {},
            deltaPixelsFromPoints() {
                return { x: 200 };
            }
        },
        addTiledImage(options) {
            additions.push(options);
            const item = createItem();
            worldItems.push(item);
            items.push(item);
            options.success({ item });
        }
    };

    function OpenSeadragon() {
        return viewer;
    }
    OpenSeadragon.supportsCanvas = true;
    OpenSeadragon.Point = Point;
    OpenSeadragon.TileSource = class TileSource {};
    OpenSeadragon.Placement = { CENTER: 0 };

    const context = {
        console,
        Math,
        Number,
        JSON,
        AbortController,
        fetch,
        setTimeout(fn) {
            fn();
            return 1;
        },
        clearTimeout() {},
        document: {
            getElementById: id => elements.get(id) || null,
            createElement: tag => {
                if (tag !== 'canvas') return createElement(tag);
                return { getContext: () => ({
                    createImageData: (width, height) => ({
                        width, height, data: new Uint8ClampedArray(width * height * 4)
                    }),
                    putImageData(imageData) { this.rgba = Array.from(imageData.data); }
                }) };
            }
        },
        OpenSeadragon,
        addEventListener() {}
    };
    context.window = context;

    vm.runInNewContext(pyramidSource, context);
    vm.runInNewContext(source, context);
    return { additions, items, overlays, worldItems, elements, redraws: () => redraws };
}

function clickBrighter(element, shiftKey = false) {
    element.dispatch('click', {
        target: {
            closest: () => ({
                classList: { contains: name => name === 'brighter' }
            })
        },
        shiftKey,
        stopPropagation() {}
    });
}

function assertMaximumIntensity(additions, items) {
    assert.equal(additions.length, items.length);
    assert.ok(additions.length > 0);
    for (const options of additions) {
        assert.equal(options.opacity, 1);
        assert.equal(options.compositeOperation, 'lighten');
    }
    for (const item of items) {
        assert.equal(item.opacity, 1);
        assert.equal(item.compositeOperation, 'lighten');
    }
}

test('brightness tiles use maximum intensity compositing in overlaps', () => {
    const { additions, items } = loadBrightness();
    assert.equal(additions.length, 2);
    assertMaximumIntensity(additions, items);
});

test('changing Z replaces the sources and preserves maximum intensity compositing', () => {
    const { additions, items, elements } = loadBrightness();
    const original = additions[0].tileSource;
    additions.length = 0;
    items.length = 0;
    elements.get('z-plane').value = '3';
    elements.get('z-plane').dispatch('input');
    assert.equal(additions.length, 2);
    assertMaximumIntensity(additions, items);
    assert.match(original.getTileUrl(0, 0, 0), /&z=2&/);
    assert.match(additions[0].tileSource.getTileUrl(0, 0, 0), /&z=3&/);
});

test('brightness contrast and gain recolor cached 16-bit pixels without tile requests', async () => {
    const buffer = new ArrayBuffer(12);
    const data = new DataView(buffer);
    data.setUint16(0, 2, true);
    data.setUint16(2, 1, true);
    for (const [index, character] of Array.from('<u2').entries()) {
        data.setUint8(4 + index, character.charCodeAt(0));
    }
    data.setUint16(8, 300, true);
    data.setUint16(10, 350, true);
    const requested = [];
    const { additions, items, overlays, worldItems, elements, redraws } = loadBrightness(async url => {
        requested.push(url);
        return new Response(buffer, { headers: { 'Content-Type': 'application/octet-stream' } });
    });
    const original = worldItems.slice();
    const caches = await Promise.all(additions.map(async ({ tileSource }) => {
        const url = tileSource.getTileUrl(0, 0, 0);
        const cache = {};
        await tileSource.downloadTileStart({
            src: url, userData: {},
            finish(samples) {
                assert.ok(samples);
                tileSource.createTileCache(cache, samples);
            }
        });
        return cache;
    }));
    const rendered = index => additions[index].tileSource.getTileCacheDataAsContext2D(caches[index]).rgba;
    assert.deepEqual(rendered(0), [255, 255, 255, 255, 255, 255, 255, 255]);
    elements.get('contrast-high').value = '400';
    elements.get('contrast-high').dispatch('input');
    assert.deepEqual(rendered(0), [191, 191, 191, 255, 223, 223, 223, 255]);
    clickBrighter(overlays[0]);
    assert.deepEqual(rendered(0), [210, 210, 210, 255, 245, 245, 245, 255]);
    assert.deepEqual(rendered(1), [191, 191, 191, 255, 223, 223, 223, 255]);
    assert.equal(redraws(), 2);
    assert.equal(additions.length, 2);
    assert.equal(requested.length, 2);
    assert.deepEqual(worldItems, original);
    for (const [index, { tileSource }] of additions.entries()) {
        assert.equal(tileSource.getTileUrl(0, 0, 0), requested[index]);
        assert.match(requested[index], /\?format=raw&z=2&/);
        assert.doesNotMatch(requested[index], /[?&](lo|hi|gain)=/);
    }
    assertMaximumIntensity(additions, items);
});
