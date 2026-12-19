/* pan-zoom.js - zoom and pan for an image or a diagram shown inside a frame.
 *
 * index.html disables page pinch zoom (user-scalable=no), so a wide diagram on a phone would stay
 * tiny forever. Any viewer that shows something larger than its frame attaches this instead:
 *
 *   var view = window.NaotaPanZoom.attach(frame, item, { w: 1200, h: 400 });
 *   view.fit(); view.zoomBy(1.25); view.destroy();
 *
 * `frame` is the visible box, `item` the element moved and scaled inside it (an <svg> or <img>),
 * and `w`/`h` the item's natural size. Mouse: the wheel zooms around the pointer and dragging pans.
 * Touch: pinch with two fingers, pan with one. Double click or double tap zooms 2x at that point,
 * or returns to fit when already zoomed in. A small - / % / + / Fit bar sits in the bottom corner.
 * The geometry is kept in pure functions (fitState, zoomAt, pinchStep, clampState) for node tests.
 */
(function () {
	'use strict';

	var SMALLEST_VS_FIT = 0.5; // zooming out stops at half the fitted size
	var LARGEST_SCALE = 8; // zooming in stops at 8x the natural size
	var DOUBLE_TAP_MS = 320;

	function label(key) {
		return window.t ? window.t(key) : key;
	}

	function icon(name) {
		return window.ic ? window.ic(name) : '';
	}

	// Centre the item in the viewport, shrunk to fit but never enlarged past its natural size.
	function fitState(size) {
		var width = size.w > 0 ? size.w : 1;
		var height = size.h > 0 ? size.h : 1;
		var scale = Math.min(size.vw / width, size.vh / height, 1);
		if (!(scale > 0)) scale = 1;
		return {
			scale: scale,
			x: (size.vw - width * scale) / 2,
			y: (size.vh - height * scale) / 2,
		};
	}

	function scaleBounds(size) {
		var fitted = fitState(size).scale;
		return { min: fitted * SMALLEST_VS_FIT, max: Math.max(LARGEST_SCALE, fitted) };
	}

	// Keep part of the item visible: it may slide out until a quarter of the frame (or of the item,
	// when smaller) remains.
	function clampState(state, size) {
		var shownW = size.w * state.scale;
		var shownH = size.h * state.scale;
		var marginX = Math.min(shownW, size.vw) / 4;
		var marginY = Math.min(shownH, size.vh) / 4;
		var x = Math.min(size.vw - marginX, state.x);
		var y = Math.min(size.vh - marginY, state.y);
		return {
			scale: state.scale,
			x: Math.max(marginX - shownW, x),
			y: Math.max(marginY - shownH, y),
		};
	}

	// Multiply the scale by `factor` while the viewport point (px, py) stays put.
	function zoomAt(state, factor, px, py, size) {
		var bounds = scaleBounds(size);
		var wanted = state.scale * factor;
		var scale = Math.max(bounds.min, Math.min(bounds.max, wanted));
		var ratio = scale / state.scale;
		var moved = { scale: scale, x: px - (px - state.x) * ratio, y: py - (py - state.y) * ratio };
		return clampState(moved, size);
	}

	// Two fingers went from `from` to `to` ({x, y} of their midpoint, `distance` between them):
	// scale by the gap ratio and follow the midpoint.
	function pinchStep(state, from, to, size) {
		if (!(from.distance > 0)) return state;
		var zoomed = zoomAt(state, to.distance / from.distance, from.x, from.y, size);
		var shifted = {
			scale: zoomed.scale,
			x: zoomed.x + (to.x - from.x),
			y: zoomed.y + (to.y - from.y),
		};
		return clampState(shifted, size);
	}

	// Natural size of an <svg>: the viewBox, then the width/height attributes, then its drawn size.
	function svgSize(svg) {
		var box = svg.viewBox && svg.viewBox.baseVal;
		if (box && box.width > 0 && box.height > 0) return { w: box.width, h: box.height };
		var attrW = parseFloat(svg.getAttribute('width'));
		var attrH = parseFloat(svg.getAttribute('height'));
		if (attrW > 0 && attrH > 0) return { w: attrW, h: attrH };
		var drawn = svg.getBoundingClientRect();
		return { w: drawn.width || 800, h: drawn.height || 600 };
	}

	function barButton(action, key, iconName) {
		var text = label(key);
		return (
			'<button type="button" data-pz="' +
			action +
			'" aria-label="' +
			text +
			'" title="' +
			text +
			'">' +
			icon(iconName) +
			'</button>'
		);
	}

	function buildBar() {
		var bar = document.createElement('div');
		bar.className = 'nt-pz-bar';
		bar.innerHTML = [
			barButton('out', 'pz.out', 'minus'),
			'<span class="nt-pz-pct" aria-live="polite"></span>',
			barButton('in', 'pz.in', 'plus'),
			barButton('fit', 'pz.fit', 'maximize'),
		].join('');
		return bar;
	}

	function onBar(target) {
		return target.closest && target.closest('.nt-pz-bar');
	}

	function attach(box, content, nat) {
		var state = { scale: 1, x: 0, y: 0 };
		var touches = {}; // active pointers by id, in frame coordinates
		var lastPinch = null;
		var dragFrom = null;
		var lastTap = 0;
		var dragged = false;

		box.classList.add('nt-pz');
		content.classList.add('nt-pz-item');
		var look = content.style;
		look.width = nat.w + 'px';
		look.height = nat.h + 'px';
		look.maxWidth = 'none';
		look.maxHeight = 'none';
		var bar = buildBar();
		box.appendChild(bar);
		var percent = bar.querySelector('.nt-pz-pct');

		function size() {
			return { w: nat.w, h: nat.h, vw: box.clientWidth || 1, vh: box.clientHeight || 1 };
		}

		function paint() {
			look.transform = 'translate(' + state.x + 'px,' + state.y + 'px) scale(' + state.scale + ')';
			percent.textContent = Math.round(state.scale * 100) + '%';
		}

		function fit() {
			state = fitState(size());
			paint();
		}

		function zoomBy(factor, px, py) {
			var current = size();
			var anchorX = px == null ? current.vw / 2 : px;
			var anchorY = py == null ? current.vh / 2 : py;
			state = zoomAt(state, factor, anchorX, anchorY, current);
			paint();
		}

		function framePoint(evt) {
			var rect = box.getBoundingClientRect();
			return { x: evt.clientX - rect.left, y: evt.clientY - rect.top };
		}

		function touchCount() {
			return Object.keys(touches).length;
		}

		function pinchNow() {
			var ids = Object.keys(touches);
			var first = touches[ids[0]];
			var second = touches[ids[1]];
			return {
				x: (first.x + second.x) / 2,
				y: (first.y + second.y) / 2,
				distance: Math.hypot(first.x - second.x, first.y - second.y),
			};
		}

		// Zoomed in past fit: go back to fit. Otherwise zoom 2x at the point.
		function toggleZoom(px, py) {
			var fitted = fitState(size());
			if (state.scale > fitted.scale * 1.05) fit();
			else zoomBy(2, px, py);
		}

		function onWheel(evt) {
			evt.preventDefault();
			var at = framePoint(evt);
			// Trackpad pinches come as ctrl+wheel with small deltas; a mouse notch is about 100.
			var speed = evt.ctrlKey ? 0.01 : 0.002;
			zoomBy(Math.exp(-evt.deltaY * speed), at.x, at.y);
		}

		function onDown(evt) {
			if (onBar(evt.target)) return;
			if (evt.pointerType === 'mouse' && evt.button !== 0) return;
			try {
				box.setPointerCapture(evt.pointerId);
			} catch (err) {
				/* capture is optional */
			}
			touches[evt.pointerId] = framePoint(evt);
			dragged = false;
			var count = touchCount();
			if (count === 2) {
				lastPinch = pinchNow();
				dragFrom = null;
			} else if (count === 1) {
				dragFrom = touches[evt.pointerId];
			}
			box.classList.add('nt-pz-grab');
		}

		function onMove(evt) {
			if (!touches[evt.pointerId]) return;
			var at = framePoint(evt);
			touches[evt.pointerId] = at;
			var count = touchCount();
			if (count >= 2 && lastPinch) {
				var now = pinchNow();
				state = pinchStep(state, lastPinch, now, size());
				lastPinch = now;
				dragged = true;
				paint();
				return;
			}
			if (count !== 1 || !dragFrom) return;
			var dx = at.x - dragFrom.x;
			var dy = at.y - dragFrom.y;
			if (Math.abs(dx) + Math.abs(dy) > 2) dragged = true;
			state = clampState({ scale: state.scale, x: state.x + dx, y: state.y + dy }, size());
			dragFrom = at;
			paint();
		}

		function onUp(evt) {
			var released = touches[evt.pointerId];
			if (!released) return;
			delete touches[evt.pointerId];
			var left = Object.keys(touches);
			if (left.length < 2) lastPinch = null;
			dragFrom = left.length === 1 ? touches[left[0]] : null;
			if (!left.length) box.classList.remove('nt-pz-grab');
			// Touch has no dblclick: two quick taps without movement count as one.
			if (evt.pointerType === 'mouse' || dragged || left.length) return;
			var t = Date.now();
			if (t - lastTap < DOUBLE_TAP_MS) {
				lastTap = 0;
				toggleZoom(released.x, released.y);
			} else {
				lastTap = t;
			}
		}

		function onDbl(evt) {
			if (onBar(evt.target)) return;
			var at = framePoint(evt);
			toggleZoom(at.x, at.y);
		}

		function onBarClick(evt) {
			var button = evt.target.closest && evt.target.closest('[data-pz]');
			if (!button) return;
			evt.stopPropagation();
			var action = button.dataset.pz;
			if (action === 'in') zoomBy(1.25);
			else if (action === 'out') zoomBy(0.8);
			else fit();
		}

		var listeners = [
			['pointerdown', onDown],
			['pointermove', onMove],
			['pointerup', onUp],
			['pointercancel', onUp],
			['dblclick', onDbl],
		];
		box.addEventListener('wheel', onWheel, { passive: false });
		listeners.forEach(function (pair) {
			box.addEventListener(pair[0], pair[1]);
		});
		bar.addEventListener('click', onBarClick);

		// Re-fit when the frame resizes (phone rotation, window resize) unless the user has zoomed.
		var watcher = null;
		if (window.ResizeObserver) {
			var firstCall = true;
			watcher = new ResizeObserver(function () {
				var fitted = fitState(size());
				var stillFitted = Math.abs(state.scale - fitted.scale) < 1e-6;
				if (firstCall || stillFitted) {
					state = fitted;
					paint();
				}
				firstCall = false;
			});
			watcher.observe(box);
		}
		fit();

		function destroy() {
			if (watcher) watcher.disconnect();
			box.removeEventListener('wheel', onWheel);
			listeners.forEach(function (pair) {
				box.removeEventListener(pair[0], pair[1]);
			});
			if (bar.parentNode) bar.parentNode.removeChild(bar);
			box.classList.remove('nt-pz', 'nt-pz-grab');
		}

		return {
			fit: fit,
			zoomBy: zoomBy,
			destroy: destroy,
			state: function () {
				return state;
			},
		};
	}

	var api = {
		attach: attach,
		svgSize: svgSize,
		fitState: fitState,
		zoomAt: zoomAt,
		pinchStep: pinchStep,
		clampState: clampState,
	};
	if (typeof window !== 'undefined') window.NaotaPanZoom = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
