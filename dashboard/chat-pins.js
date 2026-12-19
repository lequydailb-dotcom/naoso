/* chat-pins.js - the pinned-messages bar above the main chat (Partners / Cộng sự, and Chat).

   It is the same bar the Chatbot page shows over customer chats (pin-bar.js), placed above the
   main chat so a pinned answer is one tap away. Answers could already be pinned (the pin under an
   answer, app.js doiGhim) but only showed as marks in the outline rail (chat-marks.js); the bar
   gives them the Zalo layout: the newest pin, "+N pinned" to list them all, "..." with "Move to
   top" and "Unpin", and a tap that jumps to the answer, loading older pages if it is not shown yet.

   The list comes from GET /sessions/<id>/pins (newest first), so pins older than the loaded part
   of the chat appear too. It is fetched again when the open chat changes and when a pin is saved
   (app.js dispatches "nt-pins-saved" on #chatArea).

   Placement: INSIDE #chatArea, sticky at the top, like the outline rail (chat-marks.js decision 2).
   #chatArea is the one chat node Partners and Chat hand to each other, so the bar moves with it and
   never needs moving back. It is inserted only when the chat has a pin, because
   `.transcript:empty::after` is the "type to start" hint and any permanent child would hide it
   (the same trap as #newMsgBtn). app.js shares what only it knows via window.NaotaChatPinHost. */
(function () {
	'use strict';

	var started = false;
	var state = { sid: null, pins: [], open: false, menu: '', seq: 0, sig: null };
	var STICK_PX = 80; // closer than this to the bottom counts as "reading the newest"
	var MAX_PAGE_TRIES = 60;
	var FLASH_MS = 2000;
	var CLICKABLE = '[data-pin-go],.pb-more,.pb-less,[data-pin-menu],[data-pin-act]';

	function tw(key, vars) {
		return window.t ? window.t(key, vars) : key;
	}

	function icon(name) {
		return window.ic ? window.ic(name) : '';
	}

	function pinHost() {
		return window.NaotaChatPinHost || null;
	}

	function chatArea() {
		return document.getElementById('chatArea');
	}

	function pinBar() {
		var area = chatArea();
		return area ? area.querySelector(':scope > .chat-pinbar') : null;
	}

	function hostSid() {
		var host = pinHost();
		return host ? host.sid() : null;
	}

	function closest(target, selector) {
		return target.closest ? target.closest(selector) : null;
	}

	// The author of a pin: the partner open on the Partners page, otherwise Naota.
	function who(pin) {
		if (pin.role === 'user') return tw('ht.ban');
		var workspace = window.NaotaWorkspace;
		var name = workspace && workspace.currentName ? workspace.currentName() : '';
		return name || 'Naota';
	}

	function preview(pin) {
		var bars = window.NaotaPinBar;
		return { icon: '', text: bars ? bars.plain(pin.text) : String(pin.text || '') };
	}

	function signature() {
		var bars = window.NaotaPinBar;
		var pinsSig = bars ? bars.sig(state.pins) : '';
		return [pinsSig, state.open ? 1 : 0, state.menu, who({})].join('|');
	}

	function closeAll() {
		state.open = false;
		state.menu = '';
	}

	// Draw or remove the bar; someone reading at the bottom of the chat stays there.
	function draw(force) {
		var area = chatArea();
		var bars = window.NaotaPinBar;
		if (!area || !bars) return;
		var bar = pinBar();
		if (!state.pins.length) {
			if (bar) bar.remove();
			state.sig = null;
			return;
		}
		if (bar && !force && state.sig === signature()) return;
		var stuckToBottom = area.scrollHeight - area.scrollTop - area.clientHeight < STICK_PX;
		if (!bar) {
			bar = document.createElement('div');
			bar.className = 'chat-pinbar';
			bar.addEventListener('click', onClick);
			bar.addEventListener('keydown', onKey);
			area.insertBefore(bar, area.firstChild);
		}
		state.sig = signature();
		bar.innerHTML = bars.barHtml(state.pins, {
			open: state.open,
			menu: state.menu,
			ic: icon,
			who: who,
			preview: preview,
		});
		bar.classList.toggle('open', state.open && state.pins.length > 1);
		if (stuckToBottom) area.scrollTop = area.scrollHeight;
	}

	function pinsUrl(sid) {
		return '/sessions/' + encodeURIComponent(sid) + '/pins';
	}

	// Fetch the open chat's pins; a later fetch (another chat opened meanwhile) takes precedence.
	function load() {
		var sid = hostSid();
		state.seq += 1;
		var ticket = state.seq;
		if (sid !== state.sid) closeAll();
		state.sid = sid;
		if (!sid) {
			state.pins = [];
			draw();
			return Promise.resolve();
		}
		return fetch(pinsUrl(sid))
			.then(function (resp) {
				return resp.ok ? resp.json() : { pins: [] };
			})
			.then(function (data) {
				if (ticket !== state.seq) return;
				state.pins = (data && data.pins) || [];
				if (state.pins.length < 2) state.open = false;
				draw();
			})
			.catch(function () {
				/* offline: leave the current bar as it is */
			});
	}

	function savePin(mid, body) {
		var url =
			'/sessions/' +
			encodeURIComponent(state.sid) +
			'/messages/' +
			encodeURIComponent(mid) +
			'/pin';
		return fetch(url, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body),
		}).then(function (resp) {
			var parsed = resp.json().catch(function () {
				return {};
			});
			return parsed.then(function (data) {
				if (resp.ok && data.ok) return data;
				return Promise.reject(data.error || resp.status);
			});
		});
	}

	function act(mid, what) {
		var host = pinHost();
		var unpin = what === 'unpin';
		state.menu = '';
		savePin(mid, unpin ? { pinned: false } : { pinned: true, top: true }).then(
			function () {
				if (host && unpin) host.mark(mid, false);
				return load();
			},
			function (err) {
				draw(true);
				try {
					alert(tw('pin.err', { err: String(err) }));
				} catch (e) {
					/* dialogs blocked */
				}
			},
		);
	}

	function messageNode(mid) {
		var area = chatArea();
		if (!area) return null;
		var nodes = area.querySelectorAll('.msg[data-mid]');
		for (var n = 0; n < nodes.length; n += 1) {
			if (String(nodes[n].dataset.mid) === String(mid)) return nodes[n];
		}
		return null;
	}

	function flash(node) {
		node.scrollIntoView({ block: 'center', behavior: 'smooth' });
		node.classList.remove('pin-flash');
		void node.offsetWidth; // restarts the glow when the same pin is tapped again
		node.classList.add('pin-flash');
		setTimeout(function () {
			node.classList.remove('pin-flash');
		}, FLASH_MS);
	}

	// Jump to a pinned answer: load older pages until it is in the chat, then centre and light it.
	function goTo(mid) {
		var host = pinHost();
		var sid = state.sid;
		var tries = 0;
		function attempt() {
			if (state.sid !== sid) return;
			var node = messageNode(mid);
			if (node) {
				flash(node);
				return;
			}
			if (!host || !host.hasOlder() || tries > MAX_PAGE_TRIES) return;
			tries += 1;
			var next = host.busy()
				? new Promise(function (done) {
						setTimeout(done, 150);
					})
				: Promise.resolve(host.loadOlder());
			next.then(attempt, attempt);
		}
		attempt();
	}

	function toggleMenu(target, e) {
		var id = target.dataset.pinMenu;
		state.menu = state.menu === id ? '' : id;
		draw(true);
		var bar = pinBar();
		var firstItem = state.menu && bar && bar.querySelector('.pb-menu .pb-mi');
		// Keyboard activation (detail 0) moves focus into the menu.
		if (firstItem && e.detail === 0) firstItem.focus();
	}

	function onClick(e) {
		var target = closest(e.target, CLICKABLE);
		if (!target) return;
		e.preventDefault();
		if (target.hasAttribute('data-pin-act')) {
			act(target.dataset.mid, target.dataset.pinAct);
			return;
		}
		if (target.hasAttribute('data-pin-menu')) {
			toggleMenu(target, e);
			return;
		}
		if (target.classList.contains('pb-more')) {
			state.open = !state.open;
			state.menu = '';
			draw(true);
			return;
		}
		if (target.classList.contains('pb-less')) {
			closeAll();
			draw(true);
			var bar = pinBar();
			var more = bar && bar.querySelector('.pb-more');
			if (more) more.focus();
			return;
		}
		if (state.open || state.menu) {
			closeAll();
			draw(true);
		}
		goTo(target.dataset.pinGo);
	}

	function onKey(e) {
		if (e.key !== 'Escape' || !(state.menu || state.open)) return;
		e.preventDefault();
		e.stopPropagation();
		var menuWas = state.menu;
		state.menu = '';
		if (!menuWas) state.open = false;
		draw(true);
		var bar = pinBar();
		var trigger = menuWas && bar && bar.querySelector('[data-pin-menu="' + menuWas + '"]');
		if (trigger) trigger.focus();
	}

	// Clicking anywhere else closes the menu and the expanded list.
	function onOutside(ev) {
		if (!(state.menu || state.open)) return;
		var bar = pinBar();
		if (!bar || !bar.contains(ev.target)) {
			closeAll();
			draw(true);
			return;
		}
		if (state.menu && !closest(ev.target, '.pb-menu, [data-pin-menu]')) {
			state.menu = '';
			draw(true);
		}
	}

	// #chatArea's children change when a chat opens, clears or redraws: a different chat is fetched
	// afresh, and the same chat gets its bar back if a redraw removed it.
	var mutateTimer = null;
	function onMutate() {
		clearTimeout(mutateTimer);
		mutateTimer = setTimeout(function () {
			if (hostSid() !== state.sid) load();
			else if (state.pins.length && !pinBar()) draw(true);
		}, 120);
	}

	function start() {
		var area = chatArea();
		if (!area || started) return;
		started = true;
		try {
			new MutationObserver(onMutate).observe(area, { childList: true });
		} catch (err) {
			/* old browser: no bar */
		}
		area.addEventListener('nt-pins-saved', function () {
			load();
		});
		document.addEventListener('mousedown', onOutside, true);
		load();
	}

	if (typeof document !== 'undefined') {
		if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
		else start();
	}
	if (typeof window !== 'undefined') {
		window.NaotaChatPins = {
			reload: function () {
				return load();
			},
		};
	}
})();
