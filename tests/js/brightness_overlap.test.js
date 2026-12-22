const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const scriptPath = path.resolve(__dirname, '../../micro_status_flask/static/brightness.js');
const source = fs.readFileSync(scriptPath, 'utf8');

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

function loadBrightness() {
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
    const removedItems = [];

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
            },
            getIndexOfItem(item) {
                return worldItems.indexOf(item);
            }
        },
        clearOverlays() {
            overlays.length = 0;
        },
        addOverlay(options) {
            overlays.push(options.element);
        },
        addHandler() {},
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
            if (options.replace) {
                if (!(options.index > -1 && options.index < worldItems.length)) {
                    throw new Error('Invalid replace index');
                }
                removedItems.push(worldItems[options.index]);
                worldItems.splice(options.index, 1, item);
            } else {
                const index = options.index === undefined ? worldItems.length : options.index;
                worldItems.splice(index, 0, item);
            }
            items.push(item);
            options.success({ item });
        }
    };

    function OpenSeadragon() {
        return viewer;
    }
    OpenSeadragon.Point = Point;
    OpenSeadragon.TileSource = class TileSource {};
    OpenSeadragon.Placement = { CENTER: 0 };

    const context = {
        console,
        Math,
        Number,
        JSON,
        setTimeout(fn) {
            fn();
            return 1;
        },
        clearTimeout() {},
        document: {
            getElementById: id => elements.get(id) || null,
            createElement: tag => createElement(tag)
        },
        OpenSeadragon,
        addEventListener() {}
    };
    context.window = context;

    vm.runInNewContext(source, context);
    return { additions, items, overlays, worldItems, removedItems, elements };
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

test('brightness redraw keeps maximum intensity compositing', () => {
    const { additions, items, elements } = loadBrightness();
    additions.length = 0;
    items.length = 0;
    elements.get('contrast-low').value = '10';
    elements.get('contrast-low').dispatch('input');
    assert.equal(additions.length, 2);
    assertMaximumIntensity(additions, items);
});

test('brightness gain click reloads only the adjusted tile', () => {
    const { additions, items, overlays, worldItems, removedItems } = loadBrightness();
    const tile1Item = worldItems[1];
    additions.length = 0;
    items.length = 0;
    clickBrighter(overlays[0]);
    assert.equal(additions.length, 1);
    const options = additions[0];
    assert.equal(options.replace, true);
    assert.equal(options.index, 0);
    const url = options.tileSource.getTileUrl(0, 0, 0);
    assert.match(url, /\/tiles\/0\/0\/0\/0\/0\/0\.png\?/);
    assert.match(url, /gain=1\.1/);
    assert.equal(removedItems.length, 1);
    assert.equal(worldItems[1], tile1Item);
    assertMaximumIntensity(additions, items);
});
