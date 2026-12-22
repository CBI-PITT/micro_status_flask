(() => {
    'use strict';

    const sampleTypes = {
        '|u1': Uint8Array, '|i1': Int8Array,
        '<u2': Uint16Array, '<i2': Int16Array,
        '<u4': Uint32Array, '<i4': Int32Array, '<f4': Float32Array
    };
    const littleEndian = new Uint8Array(new Uint16Array([1]).buffer)[0] === 1;
    const grayscale = new Uint32Array(256);
    const rgbaBytes = new Uint8Array(grayscale.buffer);
    for (let gray = 0; gray < 256; gray++) {
        rgbaBytes.set([gray, gray, gray, 255], 4 * gray);
    }
    let imageData;

    function decodePatch(buffer, tileSize) {
        // The server sends two uint16 dimensions and a four-byte dtype before the samples.
        const headerSize = 8;
        const header = new DataView(buffer, 0, headerSize);
        const width = header.getUint16(0, true);
        const height = header.getUint16(2, true);
        if (width < 1 || height < 1 || width > tileSize || height > tileSize) {
            throw new Error('Invalid image patch dimensions');
        }
        if (buffer.byteLength === headerSize && header.getUint32(4) === 0) {
            return { width, height, pixels: null };
        }
        const dtype = String.fromCharCode(...new Uint8Array(buffer, 4, 3));
        const type = sampleTypes[dtype];
        if (!type || buffer.byteLength !== headerSize + width * height * type.BYTES_PER_ELEMENT) {
            throw new Error('Invalid image patch samples');
        }
        if (!littleEndian && type.BYTES_PER_ELEMENT > 1) {
            const bytes = new Uint8Array(buffer, headerSize);
            for (let offset = 0; offset < bytes.length; offset += type.BYTES_PER_ELEMENT) {
                bytes.subarray(offset, offset + type.BYTES_PER_ELEMENT).reverse();
            }
        }
        return { width, height, pixels: new type(buffer, headerSize) };
    }

    function interpolateProfile(values, x) {
        const index = x * (values.length - 1);
        const left = values[Math.floor(index)];
        const right = values[Math.ceil(index)];
        return left === null || right === null ? null : left + (right - left) * (index % 1);
    }

    function renderPatch(cache, low, high, gain, offsets) {
        const { width, height, pixels } = cache.samples;
        if (!imageData || imageData.width !== width || imageData.height !== height) {
            imageData = cache.context.createImageData(width, height);
        }
        const rgba = new Uint32Array(imageData.data.buffer);
        if (!pixels) {
            rgba.fill(grayscale[0]);
        } else {
            const f32 = Math.fround;
            const offset = f32(low);
            const multiplier = f32(gain);
            const scale = f32(255 / (high - low));
            const floatingPoint = pixels instanceof Float32Array;
            const columns = offsets && Float64Array.from({ length: width }, (_, x) => {
                const { patchX, levelWidth } = cache.samples;
                const fraction = levelWidth > 1 ? (patchX + x) / (levelWidth - 1) : 0.5;
                return interpolateProfile(offsets, fraction);
            });
            for (let i = 0, y = 0; y < height; y++) {
                for (let x = 0; x < width; x++, i++) {
                    let value = pixels[i];
                    if (floatingPoint && !Number.isFinite(value)) {
                        value = value === Infinity ? high : low;
                    }
                    const adjusted = f32(f32(value) * multiplier);
                    const corrected = columns ? f32(adjusted + columns[x]) : adjusted;
                    const gray = f32(f32(corrected - offset) * scale);
                    rgba[i] = grayscale[Math.max(0, Math.min(255, gray)) | 0];
                }
            }
        }
        cache.context.putImageData(imageData, 0, 0);
    }

    window.interpolateTileProfile = interpolateProfile;
    window.createPyramidTileSource = (levels, tileSize, getUrl, lowInput, highInput,
        getGain, getOffsets) => {
        const base = levels.at(-1);
        const source = new OpenSeadragon.TileSource({
            width: base.width, height: base.height,
            tileSize, minLevel: 0, maxLevel: levels.length - 1
        });
        source.getLevelScale = level => levels[level].width / base.width;
        source.getNumTiles = level => new OpenSeadragon.Point(
            Math.ceil(levels[level].width / tileSize),
            Math.ceil(levels[level].height / tileSize)
        );
        // OpenSeadragon 4 uses this for load priority and cache retention.
        // Prioritize level 0 and allow offscreen overview patches to be evicted.
        source.getClosestLevel = () => -1;
        source.getTileUrl = getUrl;
        source.downloadTileStart = async job => {
            const controller = new AbortController();
            job.userData.controller = controller;
            let samples;
            try {
                const response = await fetch(job.src, { signal: controller.signal });
                if (!response.ok || response.redirected ||
                        response.headers.get('Content-Type') !== 'application/octet-stream') {
                    throw new Error(`Could not load source pixels (${response.status})`);
                }
                samples = decodePatch(await response.arrayBuffer(), tileSize);
                if (getOffsets) {
                    samples.patchX = job.tile.x * tileSize;
                    samples.levelWidth = levels[job.tile.level].width;
                }
            } catch (error) {
                if (!controller.signal.aborted && !job.errorMsg) {
                    job.finish(null, null, error.message);
                }
                return;
            }
            if (!controller.signal.aborted && !job.errorMsg) job.finish(samples);
        };
        source.downloadTileAbort = job => job.userData.controller?.abort();
        source.createTileCache = (cache, samples) => {
            const canvas = document.createElement('canvas');
            canvas.width = samples.width;
            canvas.height = samples.height;
            cache.context = canvas.getContext('2d', { alpha: false });
            cache.samples = samples;
        };
        source.destroyTileCache = cache => {
            cache.context = null;
            cache.samples = null;
        };
        source.getTileCacheData = cache => cache.samples;
        source.getTileCacheDataAsImage = () => null; // Both viewers use the canvas drawer.
        source.getTileCacheDataAsContext2D = cache => {
            const low = Number(lowInput.value);
            const high = Number(highInput.value);
            const gain = getGain ? getGain() : 1;
            const offsets = getOffsets?.();
            if (cache.low !== low || cache.high !== high || cache.gain !== gain ||
                    cache.offsets !== offsets) {
                renderPatch(cache, low, high, gain, offsets);
                cache.low = low;
                cache.high = high;
                cache.gain = gain;
                cache.offsets = offsets;
            }
            return cache.context;
        };
        return source;
    };
})();
