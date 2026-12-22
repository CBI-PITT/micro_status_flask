(() => {
    'use strict';

    const chart = { width: 540, height: 226, left: 62, right: 524, top: 22, bottom: 184 };
    const colors = ['#75c5ff', '#ffd371', '#9be28c', '#ffa6dc', '#c4b2ff', '#ffac8c'];
    const number = new Intl.NumberFormat(undefined, { maximumSignificantDigits: 4 });
    const lineIcon = `<svg viewBox="0 0 20 20" width="18" height="18" aria-hidden="true">
        <path d="M3 3v14h14M5 13l4-5 3 3 5-6" fill="none" stroke="currentColor"
              stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>`;

    function svgElement(tag, attributes, text) {
        const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
        for (const [name, value] of Object.entries(attributes)) {
            element.setAttribute(name, value);
        }
        if (text) element.textContent = text;
        return element;
    }

    function drawPlot(section, profiles, xRange, tileX, tileWidth, data, getGain, getCurve, setCurve) {
        const svg = svgElement('svg', {
            viewBox: `0 0 ${chart.width} ${chart.height}`, 'aria-label': 'Tile intensity by mosaic X'
        });
        const grid = svgElement('g', { class: 'brightness-plot-grid', 'aria-hidden': 'true' });
        const legend = document.createElement('div');
        legend.className = 'brightness-plot-legend';
        const series = [];
        const width = chart.right - chart.left;
        const height = chart.bottom - chart.top;
        let yRange;
        let drag;

        function plotX(tile, fraction) {
            const x = tileX(tile) + tileWidth * fraction;
            return chart.left + width * (x - xRange[0]) / (xRange[1] - xRange[0]);
        }

        function plotY(value) {
            return chart.bottom - height * (value - yRange[0]) / (yRange[1] - yRange[0]);
        }

        function cursorY(event) {
            const inverse = svg.getScreenCTM().inverse();
            return new DOMPoint(event.clientX, event.clientY).matrixTransform(inverse).y;
        }

        function updatePoint(trace, index, value) {
            const curve = getCurve(trace.tile)?.slice() || Array(data.profile_points).fill(0);
            const offset = value - trace.handles[index].raw * getGain(trace.tile);
            const limit = data.profile_offset_limit;
            curve[index] = Math.max(-limit, Math.min(limit, offset));
            setCurve(trace.tile, curve.some(value => value !== 0) ? curve : null);
        }

        svg.append(grid);
        for (const [index, { tile, values }] of profiles.entries()) {
            const item = document.createElement('div');
            item.className = 'brightness-plot-tile';
            const label = document.createElement('button');
            label.type = 'button';
            label.textContent = `Tile ${tile}`;
            label.style.setProperty('--trace-color', colors[index % colors.length]);
            item.append(label);
            legend.append(item);
            if (!values?.some(value => value !== null)) {
                label.disabled = true;
                label.title = 'No samples on this line at the selected Z-plane';
                continue;
            }

            const group = svgElement('g', { color: colors[index % colors.length] });
            const path = svgElement('path', { class: 'brightness-trace', 'aria-hidden': 'true' });
            const reset = document.createElement('button');
            reset.type = 'button';
            reset.textContent = 'Reset';
            reset.setAttribute('aria-label', `Reset curve for tile ${tile}`);
            reset.addEventListener('click', () => setCurve(tile, null));
            item.append(reset);
            group.append(path);
            svg.append(group);
            const samples = new Map(values.map((value, i) =>
                [values.length > 1 ? i / (values.length - 1) : 0.5, value]));
            const trace = { tile, path, reset, handles: [] };
            series.push(trace);

            for (let point = 0; point < data.profile_points; point++) {
                const fraction = point / (data.profile_points - 1);
                const raw = window.interpolateTileProfile(values, fraction);
                // The trace bends at the same X as the underlying correction.
                if (!samples.has(fraction)) samples.set(fraction, raw);
                const handle = { raw };
                trace.handles.push(handle);
                if (raw === null) continue;
                const dot = svgElement('circle', {
                    class: 'brightness-handle', cx: plotX(tile, fraction), r: 5,
                    tabindex: 0, role: 'slider', 'aria-orientation': 'vertical',
                    'aria-label': `Tile ${tile}, ${Math.round(fraction * 100)}% across`
                });
                handle.dot = dot;
                group.append(dot);
                dot.addEventListener('pointerdown', event => {
                    if (drag || event.button !== 0) return;
                    event.preventDefault();
                    dot.focus({ preventScroll: true });
                    drag = { trace, point, pointer: event.pointerId, y: cursorY(event),
                        value: handle.value };
                    svg.setPointerCapture(event.pointerId);
                });
                dot.addEventListener('keydown', event => {
                    if (!['ArrowUp', 'ArrowDown'].includes(event.key)) return;
                    event.preventDefault();
                    const step = (yRange[1] - yRange[0]) * (event.shiftKey ? 0.1 : 0.02);
                    updatePoint(trace, point, handle.value + (event.key === 'ArrowUp' ? step : -step));
                });
            }
            trace.samples = [...samples].sort((a, b) => a[0] - b[0]);
            label.addEventListener('click', () => {
                svg.append(group);
                trace.handles.find(handle => handle.dot)?.dot.focus({ preventScroll: true });
            });
        }

        svg.addEventListener('pointermove', event => {
            if (!drag || drag.pointer !== event.pointerId) return;
            const units = (yRange[1] - yRange[0]) / height;
            const value = drag.value + (drag.y - cursorY(event)) * units;
            updatePoint(drag.trace, drag.point, value);
        });
        svg.addEventListener('lostpointercapture', () => {
            drag = null;
            redraw();
        });

        function redraw() {
            let min = Infinity;
            let max = -Infinity;
            for (const trace of series) {
                const gain = getGain(trace.tile);
                const curve = getCurve(trace.tile);
                trace.reset.disabled = !curve;
                const intensity = (value, fraction) =>
                    value * gain + (curve ? window.interpolateTileProfile(curve, fraction) : 0);
                trace.adjusted = trace.samples.map(([fraction, value]) => {
                    if (value === null) return null;
                    const adjusted = intensity(value, fraction);
                    min = Math.min(min, adjusted);
                    max = Math.max(max, adjusted);
                    return [fraction, adjusted];
                });
                for (const [i, handle] of trace.handles.entries()) {
                    if (!handle.dot) continue;
                    handle.value = intensity(handle.raw, i / (data.profile_points - 1));
                    min = Math.min(min, handle.value);
                    max = Math.max(max, handle.value);
                }
            }
            if (series.length === 0) return;
            if (!drag) {
                const fallback = Math.min(1, (data.contrast.high - data.contrast.low) * 0.1);
                const padding = max > min ? (max - min) * 0.12 : Math.max(Math.abs(max) * 0.1, fallback);
                yRange = [min - padding, max + padding];
                grid.replaceChildren();
                for (let tick = 0; tick <= 4; tick++) {
                    const f = tick / 4;
                    const y = chart.bottom - f * height;
                    const x = chart.left + f * width;
                    grid.append(
                        svgElement('line', { x1: chart.left, x2: chart.right, y1: y, y2: y }),
                        svgElement('text', { x: chart.left - 7, y: y + 4, 'text-anchor': 'end' },
                            number.format(yRange[0] + f * (yRange[1] - yRange[0]))),
                        svgElement('text', { x, y: chart.bottom + 16, 'text-anchor': 'middle' },
                            number.format(xRange[0] + f * (xRange[1] - xRange[0])))
                    );
                }
                grid.append(svgElement('text', { x: chart.left, y: 13 }, 'Intensity'),
                    svgElement('text', { x: (chart.left + chart.right) / 2,
                        y: chart.height - 5, 'text-anchor': 'middle' }, 'Mosaic X (pixels)'));
            }
            for (const trace of series) {
                let path = '';
                let command = 'M';
                for (const sample of trace.adjusted) {
                    if (!sample) {
                        command = 'M';
                        continue;
                    }
                    const [f, value] = sample;
                    const y = plotY(Math.max(yRange[0], Math.min(yRange[1], value)));
                    path += `${command}${plotX(trace.tile, f).toFixed(2)},${y.toFixed(2)}`;
                    command = 'L';
                }
                trace.path.setAttribute('d', path);
                for (const handle of trace.handles) {
                    if (!handle.dot) continue;
                    handle.dot.setAttribute('cy', plotY(Math.max(yRange[0], Math.min(yRange[1], handle.value))));
                    handle.dot.setAttribute('aria-valuemin', Math.min(yRange[0], handle.value));
                    handle.dot.setAttribute('aria-valuemax', Math.max(yRange[1], handle.value));
                    handle.dot.setAttribute('aria-valuenow', handle.value);
                    handle.dot.setAttribute('aria-valuetext', number.format(handle.value));
                }
            }
        }

        if (series.length) {
            section.append(svg);
        } else {
            const notice = document.createElement('p');
            notice.textContent = 'No tiles intersect this line at the selected Z-plane.';
            section.append(notice);
        }
        section.append(legend);
        redraw();
        return redraw;
    }

    window.createBrightnessProfiles = (viewer, config, gains, curves, setCurve) => {
        const data = config.data;
        const panel = document.getElementById('brightness-plots');
        const overlay = document.createElement('div');
        overlay.className = 'brightness-row-overlays';
        viewer.element.append(overlay);
        const tileWidth = data.tiles[0].levels.at(-1).width;
        let channel = 0;
        let z;

        const rows = data.profile_rows[0].map((_, row) => {
            const id = `brightness-plot-${row}`;
            const section = document.createElement('section');
            section.id = id;
            section.hidden = true;
            const button = document.createElement('button');
            button.type = 'button';
            button.className = 'brightness-row-button';
            button.innerHTML = lineIcon;
            button.title = `Brightness plot for row ${row + 1}`;
            button.setAttribute('aria-label', button.title);
            button.setAttribute('aria-controls', id);
            button.setAttribute('aria-expanded', 'false');
            button.addEventListener('click', () => toggle(row));
            const guide = document.createElement('div');
            guide.className = 'brightness-line-guide';
            guide.setAttribute('aria-hidden', 'true');
            overlay.append(guide, button);
            panel.append(section);
            return { section, button, guide };
        });

        function tileX(index, selectedChannel = channel) {
            return data.positions_by_channel[selectedChannel][index][2];
        }

        function rowRange(row, selectedChannel) {
            const origins = data.profile_rows[selectedChannel][row].tiles.map(i => tileX(i, selectedChannel));
            return [Math.min(...origins), Math.max(...origins) + tileWidth];
        }

        function placeControls() {
            const { viewport } = viewer;
            if (!viewport) return;
            const size = viewport.getContainerSize();
            rows.forEach(({ button, guide, section }, row) => {
                const [start, end] = rowRange(row, channel);
                const y = data.profile_rows[channel][row].y + 0.5;
                const left = viewport.pixelFromPoint(new OpenSeadragon.Point(start / tileWidth, y / tileWidth), true);
                const right = viewport.pixelFromPoint(new OpenSeadragon.Point(end / tileWidth, y / tileWidth), true);
                const visible = right.x > 0 && left.x < size.x && left.y >= 0 && left.y < size.y;
                button.hidden = !visible;
                guide.hidden = !visible || section.hidden;
                button.style.left = `${Math.max(35, left.x)}px`;
                button.style.top = `${left.y}px`;
                guide.style.left = `${left.x}px`;
                guide.style.top = `${left.y}px`;
                guide.style.width = `${right.x - left.x}px`;
            });
        }

        function toggle(row) {
            const entry = rows[row];
            const open = entry.section.hidden;
            entry.section.hidden = !open;
            entry.button.setAttribute('aria-expanded', open);
            panel.parentElement.classList.toggle('has-plots', rows.some(row => !row.section.hidden));
            if (open) {
                load(row);
                entry.section.scrollIntoView({ block: 'nearest' });
            } else {
                entry.request?.abort();
                entry.redraw = null;
            }
            placeControls();
        }

        async function load(row) {
            const entry = rows[row];
            entry.request?.abort();
            const request = new AbortController();
            entry.request = request;
            entry.redraw = null;
            const selectedChannel = channel;
            const title = document.createElement('h3');
            title.textContent = `Row ${row + 1} · ${data.channels[selectedChannel]} · Z ${z}`;
            const status = document.createElement('p');
            status.setAttribute('role', 'status');
            status.textContent = 'Loading brightness profile…';
            entry.section.replaceChildren(title, status);
            const url = new URL(config.profile_url, window.location.href);
            url.searchParams.set('channel', selectedChannel);
            url.searchParams.set('z', z);
            url.searchParams.set('row', row);
            try {
                const response = await fetch(url, { signal: request.signal });
                if (response.redirected) throw new Error('Sign in again to load the profile.');
                const result = await response.json();
                if (!response.ok) throw new Error(result.error || 'Could not load the profile.');
                if (request.signal.aborted) return;
                entry.redraw = drawPlot(entry.section, result.profiles, rowRange(row, selectedChannel),
                    tile => tileX(tile, selectedChannel), tileWidth, data,
                    tile => gains[selectedChannel][tile], tile => curves[selectedChannel][tile],
                    (tile, curve) => setCurve(selectedChannel, tile, curve));
                status.remove();
            } catch (error) {
                if (!request.signal.aborted) status.textContent = error.message;
            }
        }

        viewer.addHandler('update-viewport', placeControls);
        viewer.addHandler('resize', placeControls);
        return {
            refresh(nextChannel, nextZ) {
                channel = nextChannel;
                z = nextZ;
                rows.forEach(({ section }, row) => {
                    if (!section.hidden) load(row);
                });
                placeControls();
            },
            redraw(tile) {
                rows[tile % data.rows].redraw?.();
            }
        };
    };
})();
