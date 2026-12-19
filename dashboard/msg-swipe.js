/* msg-swipe.js: on a touch screen, swipe a chat message to the left to quote it (window.NaotaMsgSwipe).

   On a phone this saves reaching for the long-press menu or the small Quote button. As in Zalo and Messenger the
   bubble follows the finger leftwards, a quote mark shows on the right once the pull is long enough (SWIPE_AT), and
   letting go there quotes the message. Letting go sooner, or moving mostly up or down (scrolling the chat), springs
   the bubble back and nothing happens.

   bind(root, opts) is generic: opts.selector picks the messages, opts.bubble the part that moves, opts.can(msg) says
   whether a message may be swiped and opts.run(msg) is what a full swipe does. The mouse is ignored, since dragging on
   a computer selects text. A touch that begins in a sideways-scrolling box (a wide code block or table) scrolls that
   box instead. decide() is pure so node tests can call it: tests/js/test_msg_swipe.js. */
(() => {
	'use strict';

	const SWIPE_AT = 60; // leftward px that mean "quote this"
	const MAX_PULL = 90; // the bubble never travels further
	const DEAD_ZONE = 12; // px of motion before a swipe can be told from a scroll
	const SPRING_MS = 200;
	const INTERACTIVE = 'button, a, input, textarea, select, summary, [contenteditable]';

	// Classify one finger move, `dx`/`dy` measured from the touch-down point; `on` = a swipe is under way.
	// "wait" (too small to tell), "scroll" (vertical, give up), "swipe" (follow the finger) or "ignore" (rightwards).
	function decide(dx, dy, on) {
		if (on) return 'swipe';
		const across = Math.abs(dx);
		const along = Math.abs(dy);
		if (along > DEAD_ZONE && along > across) return 'scroll';
		if (across > DEAD_ZONE && across > along) return dx < 0 ? 'swipe' : 'ignore';
		return 'wait';
	}

	const pull = (dx) => Math.min(0, Math.max(-MAX_PULL, dx));
	const armed = (dx) => dx <= -SWIPE_AT;

	// Did the touch begin inside something that scrolls sideways? Then that box owns the gesture.
	function inSideScroller(start, stop) {
		for (
			let node = start;
			node && node !== stop && node.nodeType === 1;
			node = node.parentElement
		) {
			if (node.scrollWidth <= node.clientWidth + 1) continue;
			let overflow = '';
			try {
				overflow = getComputedStyle(node).overflowX;
			} catch (err) {
				// No computed style (detached node): treat it as not scrolling.
			}
			if (overflow === 'auto' || overflow === 'scroll') return true;
		}
		return false;
	}

	const iconHtml = (name) => (typeof window !== 'undefined' && window.ic ? window.ic(name) : '');

	function bind(root, opts) {
		if (!root || !opts) return () => {};
		let gesture = null;

		function finish(commit) {
			const done = gesture;
			if (!done) return;
			gesture = null;
			const bubble = done.bubble;
			if (bubble) {
				bubble.style.transition = 'transform .15s ease';
				bubble.style.transform = '';
				setTimeout(() => {
					if (bubble) bubble.style.transition = '';
				}, SPRING_MS);
			}
			const mark = done.mark;
			if (mark && mark.parentNode) mark.parentNode.removeChild(mark);
			done.el.classList.remove('is-swiping', 'is-armed');
			if (!commit || !done.on || !armed(done.dx)) return;
			try {
				opts.run(done.el);
			} catch (err) {
				// A failing action must not break the next swipe.
			}
		}

		function begin(event) {
			const msg = gestureTarget(event);
			if (!msg) return;
			gesture = {
				el: msg,
				bubble: msg.querySelector(opts.bubble) || msg,
				x: event.clientX,
				y: event.clientY,
				dx: 0,
				on: false,
				mark: null,
			};
		}

		function gestureTarget(event) {
			if (event.pointerType === 'mouse') return null;
			const target = event.target;
			const msg = target.closest && target.closest(opts.selector);
			if (!msg || !root.contains(msg) || target.closest(INTERACTIVE)) return null;
			if (opts.can && !opts.can(msg)) return null;
			return inSideScroller(target, msg) ? null : msg;
		}

		function showMark(state) {
			state.on = true;
			state.el.classList.add('is-swiping');
			const mark = document.createElement('span');
			mark.className = 'msg-swipe-mark';
			mark.setAttribute('aria-hidden', 'true');
			mark.innerHTML = iconHtml('quote');
			state.el.appendChild(mark);
			state.mark = mark;
		}

		function follow(event) {
			const state = gesture;
			if (!state) return;
			// msg-press.js opened its long-press menu: the finger is picking there, not swiping.
			if (document.querySelector('.mp-layer')) return finish(false);
			const offset = event.clientX - state.x;
			const verdict = decide(offset, event.clientY - state.y, state.on);
			if (verdict === 'scroll' || verdict === 'ignore') return finish(false);
			if (verdict === 'wait') return;
			if (!state.on) showMark(state);
			state.dx = pull(offset);
			state.bubble.style.transform = 'translateX(' + state.dx + 'px)';
			const classes = state.el.classList;
			const wasArmed = classes.contains('is-armed');
			const nowArmed = armed(state.dx);
			classes.toggle('is-armed', nowArmed);
			if (nowArmed && !wasArmed && navigator.vibrate) {
				try {
					navigator.vibrate(8);
				} catch (err) {
					// Some browsers refuse vibration; the visual cue is enough.
				}
			}
			if (state.mark) state.mark.style.opacity = String(Math.min(1, -state.dx / SWIPE_AT));
		}

		const handlers = {
			pointerdown: begin,
			pointermove: follow,
			pointerup: () => finish(true),
			pointercancel: () => finish(false),
		};
		for (const type of Object.keys(handlers)) root.addEventListener(type, handlers[type]);
		return function unbind() {
			finish(false);
			for (const type of Object.keys(handlers)) root.removeEventListener(type, handlers[type]);
		};
	}

	const api = { bind, decide, pull, armed, SWIPE_AT, MAX_PULL };
	if (typeof window !== 'undefined') window.NaotaMsgSwipe = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
