/* col-resize.js - drag a column's edge to change its width.
 *
 * Used by the graph page (Vault column on the left, chat column on the right), the Chat page
 * (Conversations / Folders column), Teams and the inbox. The Partners page started with its own
 * copy in workspace.js and follows the same rules.
 *
 * The width is a CSS variable on `host` (for example --hud-left-w) that the column's CSS reads,
 * falling back to its old default when unset. A dragged width is remembered in localStorage. The
 * handle is a labelled separator: drag with mouse or finger, Left / Right arrows change it by 16px,
 * double click resets it. Narrow layouts are untouched; their CSS hides the handle.
 *
 * Options shared with the Partners page:
 * - `collapse: { below, run }`: released narrower than `below`, the column folds away through the
 *   page's own collapse (`run`, usually a click on its collapse button); the previous width is kept
 *   for when it reopens.
 * - `snap: { below, to, onSnap(on) }`: narrower than `below` snaps to `to` px (an avatar strip);
 *   `onSnap(true|false)` lets the page switch to its compact look.
 * - `miniTip`: the name card beside an avatar of a snapped strip, one element (#wsMiniTip /
 *   .ws-mini-tip) for every page.
 */
(function () {
	'use strict';

	var ARROW_STEP = 16;
	var DEFAULT_KEEP = 360; // px the middle area always keeps

	function t(key, vars) {
		var hasDictionary = typeof window !== 'undefined' && window.t;
		return hasDictionary ? window.t(key, vars) : key;
	}

	// Fold point for a column whose minimum is `min`: 60px below it, the Partners list spacing
	// (min 220, snaps at 160).
	function FOLD_AT(min) {
		return min - 60;
	}

	function readStored(key) {
		try {
			return localStorage.getItem(key);
		} catch (err) {
			return null;
		}
	}

	function writeStored(key, value) {
		try {
			if (value == null) localStorage.removeItem(key);
			else localStorage.setItem(key, String(value));
		} catch (err) {
			/* storage blocked: the width just is not remembered */
		}
	}

	// Clamp to [min, max] while leaving the middle at least `keep` px (minus the other column, if any).
	function chan(o, w) {
		var ceiling = typeof o.max === 'function' ? o.max() : o.max;
		var total = o.total ? o.total() : 0;
		if (total) {
			var otherWidth = o.other ? o.other() || 0 : 0;
			ceiling = Math.min(ceiling, total - otherWidth - (o.keep || DEFAULT_KEEP));
		}
		return Math.max(o.min, Math.min(ceiling, Math.round(w)));
	}

	// Width after the snap rule: below snap.below it becomes the strip width, otherwise the clamp.
	function fit(o, w) {
		var snapping = o.snap && w < o.snap.below;
		return snapping ? o.snap.to : chan(o, w);
	}

	function showWidth(o, w) {
		o.host.style.setProperty(o.varName, w + 'px');
		if (o.snap && o.snap.onSnap) o.snap.onSnap(w === o.snap.to);
	}

	// Restore the remembered width (called while the page is built).
	function apply(o) {
		var stored = parseInt(readStored(o.key) || '0', 10) || 0;
		if (stored) showWidth(o, fit(o, stored));
	}

	function widthOf(el) {
		return el.getBoundingClientRect().width;
	}

	function makeHandle(o) {
		var handle = document.createElement('div');
		var side = o.edge === 'left' ? 'left' : 'right';
		handle.className = 'col-resize col-resize-' + side;
		handle.setAttribute('role', 'separator');
		handle.setAttribute('aria-orientation', 'vertical');
		handle.tabIndex = 0;
		return handle;
	}

	// Put a drag handle on `col`. `edge` is "right" when the handle sits on the column's right edge
	// (dragging right widens it) and "left" for the left edge. Returns a function that removes it.
	function attach(col, o) {
		if (!col || col.querySelector(':scope > .col-resize')) return function () {};
		var handle = makeHandle(o);
		var direction = o.edge === 'left' ? -1 : 1;
		// Labels are set again on hover and focus: the graph page attaches before i18n has loaded.
		function label() {
			handle.setAttribute('aria-label', t(o.label || 'common.resize_col'));
			handle.title = t('common.resize_hint');
		}
		label();
		handle.addEventListener('pointerenter', label);
		handle.addEventListener('focus', label);
		col.appendChild(handle);

		var drag = null; // {x, w} at pointer down
		var requested = 0; // width the pointer asked for before clamping: tells a release-to-fold

		function resizeTo(w) {
			requested = w;
			showWidth(o, fit(o, w));
			// Past the fold point the column looks dimmed (CSS) until the pointer comes back.
			if (o.collapse && col.classList) {
				col.classList.toggle('col-resize-folding', w < o.collapse.below);
			}
			if (o.onChange) o.onChange();
		}

		function remember() {
			writeStored(o.key, Math.round(widthOf(col)));
		}

		function onDown(e) {
			if (e.button !== 0) return;
			e.preventDefault();
			drag = { x: e.clientX, w: widthOf(col) };
			try {
				handle.setPointerCapture(e.pointerId);
			} catch (err) {
				/* capture is optional */
			}
			document.body.classList.add('col-resizing');
		}

		function onMove(e) {
			if (!drag) return;
			resizeTo(drag.w + (e.clientX - drag.x) * direction);
		}

		function onRelease() {
			if (!drag) return;
			var before = drag.w;
			drag = null;
			document.body.classList.remove('col-resizing');
			if (col.classList) col.classList.remove('col-resize-folding');
			if (!(o.collapse && requested < o.collapse.below)) {
				remember();
				return;
			}
			// Fold away, keeping the width from before the drag so reopening restores the column.
			var kept = chan(o, before);
			showWidth(o, kept);
			writeStored(o.key, Math.round(kept));
			o.collapse.run();
		}

		function onKey(e) {
			if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
			var step = e.key === 'ArrowRight' ? ARROW_STEP : -ARROW_STEP;
			e.preventDefault();
			resizeTo(widthOf(col) + step * direction);
			remember();
		}

		function onReset() {
			o.host.style.removeProperty(o.varName);
			writeStored(o.key, null);
			if (o.snap && o.snap.onSnap) o.snap.onSnap(false);
			if (o.onChange) o.onChange();
		}

		handle.addEventListener('pointerdown', onDown);
		handle.addEventListener('pointermove', onMove);
		handle.addEventListener('pointerup', onRelease);
		handle.addEventListener('pointercancel', onRelease);
		handle.addEventListener('keydown', onKey);
		handle.addEventListener('dblclick', onReset);
		return function () {
			if (handle.parentNode) handle.parentNode.removeChild(handle);
		};
	}

	// ---- name card beside an avatar of a snapped strip ----
	// `d`: {ava (html), name, time, sub, stText, st}. One card for the whole app, moved from row to
	// row; the row's own tooltip is held back while it shows and restored by hide.

	var cardRow = null;

	function cardElement() {
		var el = document.getElementById('wsMiniTip');
		if (el) return el;
		el = document.createElement('div');
		el.id = 'wsMiniTip';
		el.className = 'ws-mini-tip';
		el.setAttribute('role', 'tooltip');
		el.hidden = true;
		document.body.appendChild(el);
		return el;
	}

	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}

	function tipHtml(d) {
		var avatar = d.ava ? '<span class="ws-mini-tip-ava">' + d.ava + '</span>' : '';
		var time = d.time ? '<span class="ws-mini-tip-time">' + esc(d.time) + '</span>' : '';
		var head =
			'<div class="ws-mini-tip-head">' +
			avatar +
			'<strong>' +
			esc(d.name) +
			'</strong>' +
			time +
			'</div>';
		var sub = d.sub ? '<div class="ws-mini-tip-sub">' + esc(d.sub) + '</div>' : '';
		var state = '';
		if (d.stText) {
			state =
				'<div class="ws-mini-tip-st" data-st="' + esc(d.st || '') + '">' + esc(d.stText) + '</div>';
		}
		return head + sub + state;
	}

	function tipHide() {
		var el = document.getElementById('wsMiniTip');
		if (el) el.hidden = true;
		if (cardRow && cardRow.hasAttribute('data-tip-title')) {
			cardRow.setAttribute('title', cardRow.getAttribute('data-tip-title'));
			cardRow.removeAttribute('data-tip-title');
		}
		cardRow = null;
	}

	function tipShow(row, d) {
		tipHide();
		var el = cardElement();
		el.innerHTML = tipHtml(d);
		if (row.hasAttribute('title')) {
			row.setAttribute('data-tip-title', row.getAttribute('title'));
			row.removeAttribute('title');
		}
		cardRow = row;
		el.hidden = false;
		var anchor = row.getBoundingClientRect();
		var height = el.getBoundingClientRect().height;
		var centred = anchor.top + anchor.height / 2 - height / 2;
		var top = Math.max(8, Math.min(window.innerHeight - height - 8, centred));
		el.style.left = Math.round(anchor.right + 8) + 'px';
		el.style.top = Math.round(top) + 'px';
	}

	// Release narrower than the fold point and the column folds through its own button.
	function press(selector) {
		return function () {
			var button = document.querySelector(selector);
			if (button) button.click();
		};
	}

	// Graph page: the Vault column (.hud-left) and chat column (.hud-right) of .hud-body. The
	// variables live on <html> so every .hud-body grid rule (including a column folded to 44px) sees them.
	function hud() {
		var body = document.querySelector('.hud-body');
		if (!body) return;
		var vaultCol = body.querySelector(':scope > .hud-left');
		var chatCol = body.querySelector(':scope > .hud-right');
		function widthOrZero(el) {
			return el ? widthOf(el) : 0;
		}
		function columnOptions(extra) {
			var shared = {
				host: document.documentElement,
				total: function () {
					return body.clientWidth;
				},
				keep: DEFAULT_KEEP,
			};
			return Object.assign(shared, extra);
		}
		var vaultOptions = columnOptions({
			varName: '--hud-left-w',
			key: 'naota_hud_left_w',
			min: 200,
			max: 560,
			edge: 'right',
			label: 'common.resize_vault',
			other: function () {
				return widthOrZero(chatCol);
			},
			collapse: { below: FOLD_AT(200), run: press('#vtCollapse') },
		});
		var chatOptions = columnOptions({
			varName: '--hud-right-w',
			key: 'naota_hud_right_w',
			min: 280,
			max: 820,
			edge: 'left',
			label: 'common.resize_chatcol',
			other: function () {
				return widthOrZero(vaultCol);
			},
			collapse: { below: FOLD_AT(280), run: press('#chatColThu') },
		});
		apply(vaultOptions);
		apply(chatOptions);
		attach(vaultCol, vaultOptions);
		attach(chatCol, chatOptions);
	}

	var api = {
		attach: attach,
		apply: apply,
		chan: chan,
		fit: fit,
		hud: hud,
		FOLD_AT: FOLD_AT,
		miniTip: { show: tipShow, hide: tipHide, html: tipHtml },
	};
	if (typeof window !== 'undefined') {
		window.NaotaColResize = api;
		if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', hud);
		else hud();
	}
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
