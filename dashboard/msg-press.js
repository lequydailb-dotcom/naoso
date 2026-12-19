/* msg-press.js: holding a chat message on a touch screen opens a reaction row and an action card.
 *
 * Why touch events and not pointer events: iOS starts its own long-press gesture (text selection, the
 * copy callout) at about the same time as our timer and cancels the pointer stream, so a pointer-based
 * timer never fires on an iPhone.
 *
 * What the owner gets, Zalo and Facebook style:
 *   - hold a message for about 0.35 s: the page dims, six emoji pop up above the finger and the actions
 *     (Reply, Copy, ...) sit in a card at the bottom;
 *   - keep the finger down and slide over the emoji: the one under it grows and shows its name, lifting
 *     there reacts; lifting anywhere else leaves the card open for a tap;
 *   - a tap on the dim area closes it.
 *
 * Fighting the phone's own selection:
 *   - messages are unselectable on touch screens (CSS .mp-host), copying goes through the Copy action;
 *   - iOS would still select the text nearest the finger (by then the card), so while a hold runs or
 *     the card is open, selectstart is refused and an existing selection is cleared;
 *   - Android fires contextmenu on the element under the finger, which is the card outside `root`, so
 *     the menu is refused on the whole document; html.mp-holding turns selection off page-wide while
 *     the card is open (style.css).
 *
 * Copying a part of a message: once the first finger is up, the bright copy of the message above the
 * dim overlay becomes selectable, so a second hold starts the phone's own selection with its handles.
 * Never while the first finger is still down (that is the old iOS bug). A long message gets a box that
 * fits between the top of the screen and the card, scrolled to where it sat.
 *
 * opts.holdOnly: only a hold on the `holdOn` buttons (the reaction corner) opens the menu, and holding
 * the text is left to the phone. The main chat uses it; Teams keeps the full menu because its card is
 * the only place for Pin on a touch screen.
 *
 * bind(root, opts) is shared by the main chat (chat-reactions.js), the inbox (conversations.js) and
 * Teams (teams.js). place() and frame() are pure so node tests can run them.
 */
(function () {
	'use strict';

	const HOLD_MS = 350;
	// Pixels the finger may drift before a pending hold counts as a scroll.
	const MOVE_TOL = 10;
	// iOS fires a click right after the finger lifts; the card ignores dim-area taps this young.
	const FRESH_CARD_MS = 350;
	const TOAST_MS = 1400;
	// Elements that keep their own tap, unless listed in opts.holdOn.
	const OWN_TAP = 'button, a, input, textarea, select, label, summary, .mp-layer';

	function tw(key, params) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, params);
		try {
			const phrase = require('./i18n/vi.json')[key] || key;
			return String(phrase).replace(/\{(\w+)\}/g, (whole, name) =>
				params && params[name] != null ? String(params[name]) : whole,
			);
		} catch (err) {
			return key;
		}
	}

	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const icon = (name) => (typeof window !== 'undefined' && window.ic ? window.ic(name) : '');

	// Emoji row position: centred on the finger and just above it, inside the screen, above the card.
	function place(x, y, w, h, vw, vh, sheetH) {
		const left = Math.min(x - w / 2, vw - w - 8);
		const lowest = vh - (sheetH || 0) - h - 12;
		let top = Math.min(y - h - 28, lowest);
		if (top < 8) top = Math.min(y + 28, lowest);
		return { left: Math.round(Math.max(8, left)), top: Math.round(Math.max(8, top)) };
	}

	// The lifted copy sits where the bubble sits, between the top of the screen and the card (`floor`).
	// Taller than that room, it gets a box that fills the room, scrolled so its lines do not move.
	function frame(top, height, floor) {
		const room = Math.max(40, floor - 8);
		if (height > room) {
			const scroll = Math.min(8 - top, height - room);
			return { top: 8, height: Math.round(room), scroll: Math.round(Math.max(0, scroll)) };
		}
		const fitted = Math.max(8, Math.min(top, floor - height));
		return { top: Math.round(fitted), height: Math.round(height), scroll: 0 };
	}

	function emojiButton(entry, current) {
		const name = esc(tw(entry.key));
		const state = current === entry.value ? ' is-on' : '';
		return (
			'<button type="button" class="mp-pick' +
			state +
			'" data-mp-react="' +
			entry.value +
			'" aria-label="' +
			name +
			'"><span class="mp-tip">' +
			name +
			'</span><span class="mp-emoji">' +
			entry.emoji +
			'</span></button>'
		);
	}

	function actionButton(action, index) {
		const tone = action.danger ? ' is-danger' : '';
		return (
			'<button type="button" class="mp-act' +
			tone +
			'" role="menuitem" data-mp-act="' +
			index +
			'"><span class="mp-act-ic">' +
			icon(action.icon) +
			'</span><span>' +
			esc(action.label) +
			'</span></button>'
		);
	}

	function layerHtml(emoji, cur, actions) {
		let html = '<div class="mp-scrim" data-mp-close="1"></div>';
		if (emoji && emoji.length) {
			html += '<div class="mp-bar" role="toolbar" aria-label="' + esc(tw('teams.react')) + '">';
			html += emoji.map((entry) => emojiButton(entry, cur)).join('') + '</div>';
		}
		if (actions && actions.length) {
			html += '<div class="mp-sheet" role="menu">' + actions.map(actionButton).join('') + '</div>';
		}
		return html;
	}

	function touchPoint(ev) {
		const touch = (ev.touches && ev.touches[0]) || (ev.changedTouches && ev.changedTouches[0]);
		return touch || null;
	}

	function clearSelection() {
		try {
			const sel = window.getSelection && window.getSelection();
			if (sel && sel.rangeCount) sel.removeAllRanges();
		} catch (err) {
			// Older browsers have no selection API.
		}
	}

	function showToast(text) {
		if (!text) return;
		const note = document.createElement('div');
		note.className = 'mp-toast';
		note.setAttribute('role', 'status');
		note.textContent = text;
		document.body.appendChild(note);
		setTimeout(() => note.remove(), TOAST_MS);
	}

	function bind(root, opts) {
		if (!root || !root.addEventListener || typeof document === 'undefined') return function () {};
		const cfg = opts || {};

		let holdTimer = null;
		let startX = 0;
		let startY = 0;
		let pressed = null;
		let overlay = null;
		let picking = false;
		let hotPick = null;
		let cardOpenedAt = 0;
		// { el, actions } of the message the card belongs to.
		let shown = null;
		// The first finger is up: the lifted copy may be held again to select part of it.
		let copyFreed = false;

		function cancelHold() {
			clearTimeout(holdTimer);
			holdTimer = null;
		}

		// html.mp-holding only while the card is open, never during the 0.35 s wait: that wait starts on
		// every scroll that begins on a message, and a page-wide class means a full restyle. The browsers'
		// own long press (about 0.5 s) comes after the card anyway.
		function syncPageLock() {
			try {
				document.documentElement.classList.toggle('mp-holding', !!overlay);
			} catch (err) {
				// No DOM.
			}
		}

		function markHot(button) {
			if (hotPick === button) return;
			if (hotPick) hotPick.classList.remove('is-hot');
			hotPick = button;
			if (hotPick) hotPick.classList.add('is-hot');
			if (overlay) overlay.classList.toggle('is-picking', !!hotPick);
		}

		function onEscape(ev) {
			if (ev.key !== 'Escape') return;
			ev.preventDefault();
			closeCard();
		}

		function closeCard() {
			cancelHold();
			picking = false;
			markHot(null);
			if (overlay) {
				overlay.remove();
				overlay = null;
				clearSelection();
			}
			copyFreed = false;
			if (shown && shown.el) shown.el.classList.remove('mp-target');
			shown = null;
			document.removeEventListener('keydown', onEscape, true);
			syncPageLock();
		}

		// The held message stays bright above the dim overlay: a copy of its bubble at the same spot,
		// wrapped in a box with the message's own classes so the colours hold (.msg-naota .bubble ...).
		function liftCopy(el) {
			const source = (cfg.bubble && el.querySelector(cfg.bubble)) || el;
			const rect = source.getBoundingClientRect && source.getBoundingClientRect();
			if (!rect || !rect.width) return;
			if (rect.bottom < 0 || rect.top > window.innerHeight) return;
			const sheet = overlay.querySelector('.mp-sheet');
			const floor = sheet ? sheet.offsetTop - 8 : window.innerHeight - 8;
			const box = frame(rect.top, rect.height, floor);

			const clone = source.cloneNode(true);
			clone.removeAttribute('id');
			Object.assign(clone.style, { width: rect.width + 'px', maxWidth: 'none', margin: '0' });
			const wrap = document.createElement('div');
			wrap.className = String(el.className).replace(/\bmp-target\b/, '') + ' mp-lift';
			wrap.setAttribute('aria-hidden', 'true');
			wrap.appendChild(clone);
			Object.assign(wrap.style, {
				left: rect.left + 'px',
				top: box.top + 'px',
				width: rect.width + 'px',
				height: box.height + 'px',
			});
			// The bubble tint is see-through; the solid box under it needs the same corners.
			try {
				wrap.style.borderRadius = window.getComputedStyle(source).borderRadius;
			} catch (err) {
				// Older browsers.
			}
			overlay.insertBefore(wrap, overlay.firstChild.nextSibling);
			if (box.scroll) wrap.scrollTop = box.scroll;
		}

		function placeEmojiRow(bar, sheet, x, y) {
			const viewHeight =
				(window.visualViewport && window.visualViewport.height) || window.innerHeight;
			const sheetSpace = sheet ? sheet.offsetHeight + 16 : 0;
			const spot = place(
				x,
				y,
				bar.offsetWidth,
				bar.offsetHeight,
				window.innerWidth,
				viewHeight,
				sheetSpace,
			);
			bar.style.left = spot.left + 'px';
			bar.style.top = spot.top + 'px';
		}

		function openCard(el, x, y) {
			closeCard();
			const canReact = cfg.canReact ? !!cfg.canReact(el) : false;
			const actions = (cfg.actions && cfg.actions(el)) || [];
			if (!canReact && actions.length === 0) return;
			shown = { el: el, actions: actions };
			const currentValue = canReact && cfg.current ? cfg.current(el) : '';
			overlay = document.createElement('div');
			overlay.className = 'mp-layer';
			overlay.innerHTML = layerHtml(canReact ? cfg.emoji : null, currentValue, actions);
			document.body.appendChild(overlay);
			el.classList.add('mp-target');
			liftCopy(el);
			const bar = overlay.querySelector('.mp-bar');
			if (bar) placeEmojiRow(bar, overlay.querySelector('.mp-sheet'), x, y);
			overlay.addEventListener('click', onLayerClick);
			document.addEventListener('keydown', onEscape, true);
			cardOpenedAt = Date.now();
			copyFreed = false;
			picking = Boolean(bar);
			clearSelection();
			syncPageLock();
			try {
				if (navigator.vibrate) navigator.vibrate(8);
			} catch (err) {
				// No vibration support.
			}
		}

		function releaseCopy() {
			if (!overlay || copyFreed) return;
			copyFreed = true;
			overlay.classList.add('is-free');
		}

		function insideFreeCopy(node) {
			const element = node && node.nodeType !== 1 ? node.parentNode : node;
			if (!copyFreed || !element || !element.closest) return false;
			return !!element.closest('.mp-lift');
		}

		function react(value) {
			const target = shown;
			closeCard();
			if (target && cfg.react) cfg.react(target.el, value);
		}

		function onLayerClick(ev) {
			// The copy is a picture: a tap there only moves or clears the selection, links do not fire.
			if (insideFreeCopy(ev.target)) {
				ev.preventDefault();
				ev.stopPropagation();
				return;
			}
			const hit =
				ev.target.closest && ev.target.closest('[data-mp-react],[data-mp-act],[data-mp-close]');
			if (!hit) return;
			if (hit.hasAttribute('data-mp-close')) {
				// The click iOS sends just after lifting must not shut the card it opened.
				if (Date.now() - cardOpenedAt > FRESH_CARD_MS) closeCard();
				return;
			}
			if (hit.hasAttribute('data-mp-react')) return react(hit.getAttribute('data-mp-react'));
			const action = shown && shown.actions[Number(hit.getAttribute('data-mp-act'))];
			const el = shown && shown.el;
			closeCard();
			if (!action || !action.run) return;
			action.run(el);
			showToast(action.done);
		}

		// Any new touch with the card open means the first finger has left (iOS may skip touchend after
		// its own gesture cancelled the stream).
		function onAnyTouchStart() {
			if (overlay && !holdTimer && Date.now() - cardOpenedAt > 50) releaseCopy();
		}

		function onTouchStart(ev) {
			if (overlay || !ev.touches || ev.touches.length !== 1) return cancelHold();
			const origin = ev.target;
			const message = origin && origin.closest && origin.closest(cfg.selector);
			if (!message || !root.contains(message)) return;
			// A hold on a `holdOn` button (the reaction corner) opens the menu too; its tap is then
			// swallowed by onTouchEnd's preventDefault, so the hold does not also toggle a like.
			const onHoldButton = cfg.holdOn && origin.closest(cfg.holdOn);
			if (cfg.holdOnly && !onHoldButton) return;
			if (!onHoldButton && origin.closest(OWN_TAP)) return;
			if (cfg.accept && !cfg.accept(message)) return;
			const touch = touchPoint(ev);
			startX = touch.clientX;
			startY = touch.clientY;
			pressed = message;
			cancelHold();
			holdTimer = setTimeout(() => {
				holdTimer = null;
				openCard(pressed, startX, startY);
			}, HOLD_MS);
		}

		function onTouchMove(ev) {
			const touch = touchPoint(ev);
			if (!touch) return;
			const drift = Math.max(Math.abs(touch.clientX - startX), Math.abs(touch.clientY - startY));
			if (holdTimer && drift > MOVE_TOL) cancelHold();
			if (!overlay || !picking) return;
			// Sliding over the emoji row holds the scroll and grows the emoji under the finger.
			if (ev.cancelable) ev.preventDefault();
			const below = document.elementFromPoint(touch.clientX, touch.clientY);
			markHot(below && below.closest ? below.closest('.mp-pick') : null);
		}

		function onTouchEnd(ev) {
			cancelHold();
			const lastFingerUp = !ev.touches || !ev.touches.length;
			if (overlay && lastFingerUp) releaseCopy();
			if (!overlay || !picking) return;
			picking = false;
			// No ghost click on whatever lies under the finger.
			if (ev.cancelable) ev.preventDefault();
			if (hotPick) return react(hotPick.getAttribute('data-mp-react'));
			markHot(null);
		}

		function onTouchCancel() {
			cancelHold();
			if (!overlay) return;
			picking = false;
			markHot(null);
		}

		// While a hold runs or the card is open, refuse the browser's own menu (on Android it lands on the
		// card, hence the document) and iOS's selection; inside the freed copy both are how a part of a
		// message gets selected, so they pass there.
		function refuseOutsideCopy(ev) {
			if (holdTimer || (overlay && !insideFreeCopy(ev.target))) ev.preventDefault();
		}

		const listeners = [
			['touchstart', onAnyTouchStart, { passive: true }],
			['touchmove', onTouchMove, { passive: false }],
			['touchend', onTouchEnd, { passive: false }],
			['touchcancel', onTouchCancel],
			['contextmenu', refuseOutsideCopy],
			['selectstart', refuseOutsideCopy],
		];
		root.classList.add('mp-host');
		root.addEventListener('touchstart', onTouchStart, { passive: true });
		for (const [type, handler, options] of listeners) {
			document.addEventListener(type, handler, options);
		}
		return function unbind() {
			closeCard();
			root.classList.remove('mp-host');
			root.removeEventListener('touchstart', onTouchStart);
			for (const [type, handler] of listeners) document.removeEventListener(type, handler);
		};
	}

	const api = { bind: bind, place: place, frame: frame, layerHtml: layerHtml, HOLD_MS: HOLD_MS };
	if (typeof window !== 'undefined') window.NaotaMsgPress = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
