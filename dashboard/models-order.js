/* models-order.js: reordering on the Models page (usage order, model-routing-spec 2.1 to 2.3).
 * The list helpers (move one item, swap two neighbours) are plain functions node can test; dragging
 * and popover placement only run in a browser.
 *
 * A mouse can drag a card by any part of its head (or an account row). A finger needs the six-dot
 * grip or a long press of about 350ms, so a thumb scrolling the page never moves a card by mistake.
 */
(function () {
	'use strict';

	const EDGE = 12; // gap kept between a popover and the screen edge
	const LONG_PRESS_MS = 350;
	const TOUCH_CANCEL_PX = 8; // a finger moving further than this is scrolling, not pressing
	const MOUSE_START_PX = 5; // a mouse moving further than this starts the drag
	const AUTOSCROLL_ZONE = 80;
	const AUTOSCROLL_STEP = 14;
	const SKIP_TARGETS =
		'button, input, select, textarea, a, label, .ord-menu, .ord-chips, .info-body';

	/** A copy of `list` with item `from` placed at `to`, where `to` counts the remaining items
	 *  (the way a drop line between them does). */
	function move(list, from, to) {
		const copy = list.slice();
		const valid = from >= 0 && from < copy.length && to != null && to !== from;
		if (valid) {
			const [picked] = copy.splice(from, 1);
			const slot = Math.min(Math.max(to, 0), copy.length);
			copy.splice(slot, 0, picked);
		}
		return copy;
	}

	/** What the "Swap" button between card i-1 and card i does. */
	function swapAt(list, i) {
		const copy = list.slice();
		if (i >= 1 && i < copy.length) [copy[i - 1], copy[i]] = [copy[i], copy[i - 1]];
		return copy;
	}

	const api = { move, swapAt };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof document === 'undefined') return;

	/** The nearest ancestor that scrolls vertically, or null when only the page itself does. */
	function scrollingPane(start) {
		let node = start;
		while (node && node !== document.body) {
			if (/(auto|scroll)/.test(getComputedStyle(node).overflowY)) return node;
			node = node.parentElement;
		}
		return null;
	}

	/** Open a popover upward like the chat composer does, downward only when there is less room
	 *  above. It is kept on screen sideways and capped in height, so a phone never shows a list
	 *  cut off at the bottom. */
	function place(pop) {
		if (!pop || !pop.parentElement) return;
		const style = pop.style;
		style.left = style.top = style.bottom = style.maxHeight = '';

		const viewWidth = document.documentElement.clientWidth;
		const box = pop.getBoundingClientRect();
		let shift = Math.min(0, viewWidth - EDGE - box.right);
		if (box.left + shift < EDGE) shift = EDGE - box.left;
		if (shift) style.left = pop.offsetLeft + shift + 'px';

		// Measure the room inside the scrolling pane, not the window: the page header covers the
		// pane's top edge, and measuring against the window pushed the search box under it on phones.
		const pane = scrollingPane(pop.parentElement.parentElement);
		const ceiling = pane ? Math.max(0, pane.getBoundingClientRect().top) : 0;
		const anchor = pop.parentElement.getBoundingClientRect();
		const needed = pop.scrollHeight;
		const roomAbove = anchor.top - ceiling - EDGE;
		const roomBelow = window.innerHeight - anchor.bottom - EDGE;
		const upward = roomAbove >= Math.min(needed, 320) || roomAbove > roomBelow;
		style.top = upward ? 'auto' : 'calc(100% + 6px)';
		style.bottom = upward ? 'calc(100% + 6px)' : 'auto';
		style.maxHeight = Math.max(160, (upward ? roomAbove : roomBelow) - 6) + 'px';
	}

	// The document listeners and the drop line exist once for the whole page, whichever root is
	// being dragged. The Models page builds a fresh root on every visit, and binding listeners per
	// root used to leave a set behind each time (each one keeping its old page alive: 17 visits
	// held 6,400 detached nodes and 314 listeners). `active` is the state of the root pressed last.
	let active = null;
	let dropLine = null;
	let documentReady = false;

	function startDrag(state, ev) {
		const press = state.pend;
		const card = press.item;
		const group = card.dataset.dnd;
		const members = Array.from(state.root.querySelectorAll('[data-dnd="' + group + '"]'));
		state.drag = {
			key: group,
			item: card,
			from: members.indexOf(card),
			others: members.filter((el) => el !== card),
			y0: press.y0,
			s0: window.scrollY,
			to: null,
		};
		card.classList.remove('ord-pressing');
		card.classList.add('ord-dragging');
		document.body.classList.add('ord-is-dragging');
		try {
			card.setPointerCapture(press.id);
		} catch (err) {}
		if (navigator.vibrate) {
			try {
				navigator.vibrate(15);
			} catch (err) {}
		}
		follow(state, ev ? ev.clientY : press.y0);
	}

	/** Move the dragged card with the pointer and put the drop line where it would land. */
	function follow(state, pointerY) {
		const drag = state.drag;
		const offset = pointerY - drag.y0 + window.scrollY - drag.s0;
		drag.item.style.transform = 'translateY(' + offset + 'px)';
		const boxes = drag.others.map((el) => el.getBoundingClientRect());
		drag.to = boxes.reduce((count, r) => count + (r.top + r.height / 2 < pointerY ? 1 : 0), 0);
		if (boxes.length === 0) return;
		const own = drag.item.getBoundingClientRect();
		const lineY =
			drag.to < boxes.length ? boxes[drag.to].top - 6 : boxes[boxes.length - 1].bottom + 4;
		Object.assign(dropLine.style, {
			top: lineY + 'px',
			left: own.left + 'px',
			width: own.width + 'px',
		});
		dropLine.hidden = false;
	}

	/** Drop a pending press: cancel its long-press timer and its pressed look. */
	function clearPress(state) {
		const press = state.pend;
		if (press) {
			if (press.timer) clearTimeout(press.timer);
			if (press.item) press.item.classList.remove('ord-pressing');
		}
		state.pend = null;
	}

	function finish() {
		const state = active;
		if (!state) return;
		const drag = state.drag;
		if (!drag) {
			clearPress(state);
			return;
		}
		drag.item.style.transform = '';
		drag.item.classList.remove('ord-dragging');
		document.body.classList.remove('ord-is-dragging');
		dropLine.hidden = true;
		state.drag = null;
		clearPress(state);
		// The click that follows a drop must not open the card it landed on.
		state.swallow = true;
		setTimeout(() => {
			state.swallow = false;
		}, 0);
		const moved = drag.to != null && drag.to !== drag.from;
		if (moved && state.opt.onDrop) state.opt.onDrop(drag.key, drag.from, drag.to);
	}

	function onPointerMove(ev) {
		const state = active;
		if (!state) return;
		if (state.drag) {
			if (ev.clientY < AUTOSCROLL_ZONE) window.scrollBy(0, -AUTOSCROLL_STEP);
			else if (ev.clientY > window.innerHeight - AUTOSCROLL_ZONE)
				window.scrollBy(0, AUTOSCROLL_STEP);
			follow(state, ev.clientY);
			return;
		}
		const press = state.pend;
		if (!press) return;
		const travelled = Math.hypot(ev.clientX - press.x0, ev.clientY - press.y0);
		if (press.touch) {
			if (travelled > TOUCH_CANCEL_PX) clearPress(state);
		} else if (travelled > MOUSE_START_PX) {
			startDrag(state, ev);
		}
	}

	function bindDocumentOnce() {
		if (documentReady) return;
		documentReady = true;
		dropLine = document.createElement('div');
		dropLine.className = 'ord-drop-line';
		dropLine.hidden = true;
		document.body.appendChild(dropLine);
		document.addEventListener('pointermove', onPointerMove);
		document.addEventListener(
			'touchmove',
			(ev) => {
				if (active && active.drag) ev.preventDefault();
			},
			{ passive: false },
		);
		document.addEventListener('pointerup', finish);
		document.addEventListener('pointercancel', finish);
	}

	/** The draggable item a press on `target` belongs to, or null when the press should not drag. */
	function pressedItem(root, target) {
		const grip = target.closest('.ord-grip');
		const handle = grip || target.closest('.ord-head, .ord-acct');
		if (!handle) return null;
		if (!grip && target.closest(SKIP_TARGETS)) return null;
		const item = handle.closest('[data-dnd]');
		if (!item || !root.contains(item)) return null;
		const peers = item.parentElement.querySelectorAll('[data-dnd="' + item.dataset.dnd + '"]');
		return peers.length >= 2 ? { item: item, grip: Boolean(grip) } : null;
	}

	/** Make `root` draggable, once. Items carry data-dnd="<group>" and opt.onDrop(group, from, to)
	 *  stores the new order. A drop swallows the click after it, so releasing on a chip does not
	 *  also open it. */
	function bindDrag(root, opt) {
		if (root._ordDrag) {
			root._ordDrag.opt = opt;
			return;
		}
		const state = { opt: opt, pend: null, drag: null, swallow: false, root: root };
		root._ordDrag = state;
		bindDocumentOnce();

		root.addEventListener('pointerdown', (ev) => {
			// Only the main button (or a touch, button 0) can start a drag.
			const hit = ev.button > 0 ? null : pressedItem(root, ev.target);
			if (!hit) return;
			// A press still open on another root (an earlier visit) is closed first.
			if (active && active !== state) {
				if (active.drag) finish();
				else clearPress(active);
			}
			active = state;
			const touch = ev.pointerType !== 'mouse';
			state.pend = {
				item: hit.item,
				id: ev.pointerId,
				x0: ev.clientX,
				y0: ev.clientY,
				touch: touch,
				timer: null,
			};
			if (hit.grip) {
				ev.preventDefault();
				startDrag(state, null);
			} else if (touch) {
				hit.item.classList.add('ord-pressing');
				state.pend.timer = setTimeout(() => {
					if (state.pend) startDrag(state, null);
				}, LONG_PRESS_MS);
			}
		});
		root.addEventListener('contextmenu', (ev) => {
			if (state.drag || state.pend) ev.preventDefault();
		});
		root.addEventListener(
			'click',
			(ev) => {
				if (!state.swallow) return;
				state.swallow = false;
				ev.preventDefault();
				ev.stopPropagation();
			},
			true,
		);
	}

	api.place = place;
	api.bindDrag = bindDrag;
	window.NaotaModelsOrder = api;
})();
