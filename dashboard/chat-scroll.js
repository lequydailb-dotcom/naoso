/* chat-scroll.js - "stay on the newest message" for a chat list, used by the main chat (app.js) and
   the Team chat.

   Taken out of app.js so both chats behave identically:
     - The list follows new content only while the reader is at the end (within `near` px). Someone
       reading further up is never pulled down.
     - A round "jump to latest" button appears as soon as the reader leaves the end (scrolling a
       long chat back down by hand was too slow). If something new arrives meanwhile it widens into
       a "New messages" pill. Back at the end it hides and drops the pill.
     - On a computer with a mouse, following pauses while the pointer rests on a message's action
       row or reaction (`hold`), or is moving over a message (moved in the last HOLD_MOVE_MS), so
       the Copy button does not slide away under the cursor. It catches up once the hold ends.
     - keep(fn): run fn (which inserts older messages ABOVE) and keep the reader on the same message.
     - When the list gets shorter (phone keyboard, taller composer) the end stays in view while
       following.

   attach(area, opts) -> controller. opts: button (an existing element; otherwise one is created),
   buttonClass, msg (message selector, ".msg"), hold (selectors that pause following on hover),
   near (px, 90), suspended() (true while the caller inserts older messages: no scrolling then),
   key (attribute naming a message, used as keep()'s anchor), followLoads (an image loading while
   at the end keeps the end in view). The caller places the button (last child of the area, so
   `position: sticky; bottom` pins it); until it has a parent it is left alone.
   Controller: toBottom(force), update(), draw(hasNew), stuck(), setStuck(v), nearEnd(), holding(),
   keep(fn), detach(). */
(function () {
	'use strict';

	var HOLD_MOVE_MS = 1200;
	var NEAR_PX = 90;
	var RETRY_MS = 250;
	var FINE_POINTER = '(hover: hover) and (pointer: fine)';

	function tw(key) {
		if (typeof window !== 'undefined' && window.t) return window.t(key);
		try {
			return require('./i18n/vi.json')[key] || key;
		} catch (err) {
			return key;
		}
	}

	function hoverSelector(selectors) {
		return selectors
			.split(',')
			.map(function (part) {
				return part.trim() + ':hover';
			})
			.join(', ');
	}

	function attach(area, opts) {
		opts = opts || {};
		var win = opts.win || (typeof window !== 'undefined' ? window : null);
		var near = opts.near || NEAR_PX;
		var msgSel = opts.msg || '.msg';
		var hoverSel = hoverSelector(msgSel);
		var holdSel = opts.hold || '';
		var clock =
			opts.now ||
			function () {
				return Date.now();
			};
		var btn = opts.button;
		if (!btn) {
			btn = area.ownerDocument.createElement('button');
			btn.type = 'button';
			if (opts.buttonClass) btn.className = opts.buttonClass;
		}
		var arrow = win && typeof win.ic === 'function' ? win.ic('chevron-down') : '↓';
		var stuck = true;
		var movedAt = 0;
		var retry = null;
		var lastLook = null;

		function paused() {
			return !!(opts.suspended && opts.suspended());
		}

		function placed() {
			return !!btn.parentNode;
		}

		function jumpToEnd() {
			area.scrollTop = area.scrollHeight;
		}

		// Two looks: just reading back (a small round arrow), or new content arrived ("New messages").
		// This runs on every streamed flush while following, so the markup is only rewritten when the
		// look changes (2026-11-10): rewriting identical innerHTML still dirtied the layout that the
		// next line had to read.
		function draw(hasNew, force) {
			var fresh = !!hasNew;
			if (!force && lastLook === fresh) return;
			lastLook = fresh;
			btn.classList.toggle('has-new', fresh);
			btn.innerHTML = fresh ? arrow + ' ' + tw('app.new_msg') : arrow;
			btn.title = tw(fresh ? 'app.new_msg_title' : 'app.scroll_bottom');
			btn.setAttribute('aria-label', btn.title);
		}

		function hideButton() {
			btn.classList.remove('show');
			draw(false);
		}

		function nearEnd() {
			return area.scrollHeight - area.scrollTop - area.clientHeight < near;
		}

		function update() {
			if (!placed()) return; // nothing posted yet, so the button is not in the page
			if (stuck) hideButton();
			else btn.classList.add('show');
		}

		function hasMouse() {
			try {
				return !!(win && win.matchMedia && win.matchMedia(FINE_POINTER).matches);
			} catch (err) {
				return false;
			}
		}

		function holding() {
			if (!hasMouse()) return false;
			if (holdSel && area.querySelector(holdSel)) return true;
			return clock() - movedAt < HOLD_MOVE_MS && !!area.querySelector(hoverSel);
		}

		function catchUpLater() {
			if (retry) return;
			retry = setTimeout(function tick() {
				if (holding()) {
					retry = setTimeout(tick, RETRY_MS);
					return;
				}
				retry = null;
				toBottom();
			}, RETRY_MS);
		}

		// force: go to the end and stay (own message sent, button pressed, chat opened). Otherwise
		// follow only while stuck to the end; further up, the button turns into "New messages".
		function toBottom(force) {
			if (paused()) return;
			if (force) stuck = true;
			if (!stuck) {
				if (placed()) {
					draw(true);
					btn.classList.add('show');
				}
				return;
			}
			if (!force && holding()) {
				catchUpLater();
				return;
			}
			jumpToEnd();
			hideButton();
		}

		function messages() {
			return area.querySelectorAll(msgSel);
		}

		// Older messages are inserted ABOVE what is visible. With opts.key (an attribute naming each
		// message, e.g. "data-mid") the first message in view is the anchor, and after fn() redraws,
		// the view moves so that message sits at the same height (holds up when the list was rebuilt
		// and images below are still loading). Without a key, or if the anchor vanished, measure from
		// the BOTTOM: the height grew by exactly what was added on top.
		function findAnchor() {
			if (!opts.key) return null;
			var areaTop = area.getBoundingClientRect().top;
			var list = messages();
			for (var n = 0; n < list.length; n += 1) {
				var box = list[n].getBoundingClientRect();
				if (box.bottom > areaTop)
					return { key: list[n].getAttribute(opts.key), y: box.top - areaTop };
			}
			return null;
		}

		function messageWithKey(key) {
			var list = messages();
			for (var n = 0; n < list.length; n += 1) {
				if (list[n].getAttribute(opts.key) === key) return list[n];
			}
			return null;
		}

		function keep(fn) {
			var distanceFromEnd = area.scrollHeight - area.scrollTop;
			var anchor = findAnchor();
			try {
				fn();
			} finally {
				var node = anchor && anchor.key != null ? messageWithKey(anchor.key) : null;
				if (node) {
					var offset = node.getBoundingClientRect().top - area.getBoundingClientRect().top;
					area.scrollTop += offset - anchor.y;
				} else {
					area.scrollTop = area.scrollHeight - distanceFromEnd;
				}
			}
		}

		// Images load after the list is drawn and push the end down; while following, follow them.
		function onLoad(e) {
			var target = e.target;
			if (!opts.followLoads || !target || target.tagName !== 'IMG') return;
			if (stuck && !paused()) jumpToEnd();
		}

		function onScroll() {
			stuck = nearEnd();
			update(); // leaving the end shows the button right away, no new message needed
		}

		// The list can get SHORTER with no scroll event: the phone keyboard opens, or the composer
		// grows (reply bar, file chips, a note line) or is drawn after the messages. The browser keeps
		// scrollTop, so the newest message slid under the composer. While following, stay at the end.
		var lastHeight = area.clientHeight;
		var sizeWatch = null;
		function onResize() {
			var height = area.clientHeight;
			if (height === lastHeight) return;
			lastHeight = height;
			if (stuck && !paused()) jumpToEnd();
		}
		if (win && typeof win.ResizeObserver === 'function') {
			sizeWatch = new win.ResizeObserver(onResize);
			sizeWatch.observe(area);
		}

		function onMove(e) {
			var target = e.target;
			if (target && target.closest && target.closest(msgSel)) movedAt = clock();
		}

		function onLeave() {
			movedAt = 0;
		}

		function onClick() {
			toBottom(true);
		}

		function onLang() {
			draw(btn.classList.contains('has-new'), true);
		}

		area.addEventListener('scroll', onScroll);
		area.addEventListener('load', onLoad, true); // load does not bubble, so listen in capture
		area.addEventListener('mousemove', onMove);
		area.addEventListener('mouseleave', onLeave);
		btn.addEventListener('click', onClick);
		if (win && win.addEventListener) win.addEventListener('naota:i18n', onLang);
		draw(false);

		return {
			button: btn,
			toBottom: toBottom,
			update: update,
			draw: draw,
			keep: keep,
			nearEnd: nearEnd,
			holding: holding,
			stuck: function () {
				return stuck;
			},
			setStuck: function (v) {
				stuck = !!v;
				update();
			},
			detach: function () {
				clearTimeout(retry);
				retry = null;
				area.removeEventListener('scroll', onScroll);
				area.removeEventListener('load', onLoad, true);
				area.removeEventListener('mousemove', onMove);
				area.removeEventListener('mouseleave', onLeave);
				btn.removeEventListener('click', onClick);
				if (win && win.removeEventListener) win.removeEventListener('naota:i18n', onLang);
				if (sizeWatch) {
					sizeWatch.disconnect();
					sizeWatch = null;
				}
			},
		};
	}

	var API = { attach: attach, HOLD_MOVE_MS: HOLD_MOVE_MS, NEAR_PX: NEAR_PX };
	if (typeof window !== 'undefined') window.NaotaChatScroll = API;
	if (typeof module !== 'undefined' && module.exports) module.exports = API;
})();
