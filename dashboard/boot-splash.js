/* boot-splash.js - the start-up screen.

   Goal: a single start-up screen from the first paint until the whole interface is loaded. The splash (#bootSplash)
   is plain HTML at the top of <body>, so it shows from the very first paint, before any script runs. This file
   removes it once the app can really be used:

   - console.js calls NaotaBoot.pageStarted() as soon as it has opened the first page;
   - after that, the splash waits until no "Loading..." line (.pg-loading) can be seen anywhere: the page then has its
     own data, not just its frame;
   - that wait has its own cap, DATA_MAX_MS (2026-11-12). A machine with slow lists used to stay behind the splash for
     the full MAX_MS, which read as "Naota loads slowly"; now the app appears after a few seconds and the slow list
     shows its own "Loading..." line, like on any later page;
   - whatever happens (a script error, a page that never starts), it never stays past MAX_MS;
   - only a loader that is actually on screen counts (2026-11-12): the "Loading more..." line at the end of the endless
     chat list sits below the fold of its list and used to hold the splash for the full DATA_MAX_MS on every start;
   - the dictionary belongs to the first page (2026-11-12): within the same DATA_MAX_MS the splash also waits for the
     words, so an app that shows early never shows bare keys.

   How fast the hand-over is (2026-11-12, on a local server: data ready at 0.29 s, splash gone at 0.70 s): the page is
   checked every CHECK_MS, the splash leaves after QUIET_MS with no loader (it was two 120 ms checks in a row), and the
   fade lasts FADE_MS (it was 250 ms; console.css uses the same number).

   If the server started less than JUST_STARTED_S ago (an update, a restart: `up` in the naota-fresh block), a second
   line explains that the first open takes a little longer while the server warms up. Pure helpers are exported for
   tests. */
(function () {
	'use strict';

	var MAX_MS = 12000; // the longest the splash may ever hide the app
	var DATA_MAX_MS = 4000; // after the first page opens, its data gets this long before the app shows regardless
	var CHECK_MS = 40; // how often to look for a visible "Loading..." line
	var QUIET_MS = 80; // time with no visible loader before the splash leaves (two lists may load back to back)
	var FADE_MS = 150; // the fade, equal to the .boot-splash transition in console.css
	var JUST_STARTED_S = 120;

	function viewport(env, key, fallback) {
		if (env[key] != null) return env[key];
		return typeof window !== 'undefined' ? window[fallback] : 0;
	}

	function scrolls(node) {
		try {
			var style = getComputedStyle(node);
			return style.overflowY !== 'visible' || style.overflowX !== 'visible';
		} catch (e) {
			return false;
		}
	}

	function apart(a, b) {
		return a.bottom <= b.top || a.top >= b.bottom || a.right <= b.left || a.left >= b.right;
	}

	// Is the node truly visible? (2026-11-12) A loader can have a box and still be out of sight: a line below the fold
	// of its scrolling list is not something the owner is waiting on. `env` is for tests: { w, h, clips(el) }. A node
	// whose geometry cannot be read counts as visible.
	function onScreen(n, env) {
		if (!n.getBoundingClientRect) return true;
		var box = n.getBoundingClientRect();
		if (!box) return true;
		var opts = env || {};
		var width = viewport(opts, 'w', 'innerWidth');
		var height = viewport(opts, 'h', 'innerHeight');
		if (width && height && apart(box, { top: 0, left: 0, bottom: height, right: width }))
			return false;
		var clips = opts.clips || scrolls;
		for (var parent = n.parentElement; parent; parent = parent.parentElement) {
			if (
				parent.getBoundingClientRect &&
				clips(parent) &&
				apart(box, parent.getBoundingClientRect())
			) {
				return false;
			}
		}
		return true;
	}

	// Is any "Loading..." line visible outside the splash? `nodes` is a list of elements. A line marked data-boot-skip
	// is meant to stay forever (the "Loading more..." line at the end of an endless list), so nobody waits for it.
	function ignored(n) {
		return !!(n.closest && (n.closest('#bootSplash') || n.closest('[data-boot-skip]')));
	}
	function loaderVisible(nodes, env) {
		for (var i = 0; i < nodes.length; i++) {
			var n = nodes[i];
			if (ignored(n)) continue;
			if (n.getClientRects && n.getClientRects().length && onScreen(n, env)) return true;
		}
		return false;
	}

	function justStarted(fresh) {
		var uptime = fresh && Number(fresh.up);
		return isFinite(uptime) && uptime >= 0 && uptime < JUST_STARTED_S;
	}

	// Is it time for the splash to go? `startedAt` is when the first page opened (0 = not yet), `quietSince` is since
	// when no loader has been visible (0 = one is visible now). All three are milliseconds on one clock.
	function shouldHide(now, startedAt, quietSince) {
		if (!startedAt) return false;
		if (now - startedAt >= DATA_MAX_MS) return true;
		return quietSince ? now - quietSince >= QUIET_MS : false;
	}

	// Have the words loaded? Without the dictionary every label a script draws is a bare key (`page.chat.label`).
	// Unknown (no i18n module) counts as loaded; like the wait for the lists, this wait is capped by DATA_MAX_MS.
	function wordsReady(w) {
		try {
			var i18n = w && w.NaotaI18n;
			if (!i18n || typeof i18n.ready !== 'function') return true;
			return !!i18n.ready();
		} catch (e) {
			return true;
		}
	}

	var api = {
		loaderVisible: loaderVisible,
		onScreen: onScreen,
		wordsReady: wordsReady,
		justStarted: justStarted,
		shouldHide: shouldHide,
		MAX_MS: MAX_MS,
		DATA_MAX_MS: DATA_MAX_MS,
		QUIET_MS: QUIET_MS,
		FADE_MS: FADE_MS,
		JUST_STARTED_S: JUST_STARTED_S,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof window === 'undefined' || typeof document === 'undefined') return;

	var splash = document.getElementById('bootSplash');
	var finished = !splash;
	var openedAt = 0;
	var calmSince = 0;
	var ticker = 0;

	function hide() {
		if (finished) return;
		finished = true;
		clearInterval(ticker);
		splash.classList.add('boot-out');
		splash.setAttribute('aria-busy', 'false');
		setTimeout(function () {
			if (splash.parentNode) splash.parentNode.removeChild(splash);
		}, FADE_MS + 10);
	}

	function busy() {
		return loaderVisible(document.querySelectorAll('.pg-loading')) || !wordsReady(window);
	}

	function check() {
		if (finished || !openedAt) return;
		var now = Date.now();
		if (busy()) calmSince = 0;
		else if (!calmSince) calmSince = now;
		if (shouldHide(now, openedAt, calmSince)) hide();
	}

	api.pageStarted = function () {
		if (finished || openedAt) return;
		openedAt = Date.now();
		check(); // if the page opened with nothing to load, the quiet time starts now
		ticker = setInterval(check, CHECK_MS);
	};
	api.hide = hide;
	window.NaotaBoot = api;

	if (!finished) {
		setTimeout(hide, MAX_MS);
		try {
			var block = document.getElementById('naota-fresh') || {};
			if (justStarted(JSON.parse(block.textContent || '{}'))) {
				var subLine = document.getElementById('bootSub');
				if (subLine) subLine.hidden = false;
			}
		} catch (e) {
			/* no fingerprint block: nothing more to say */
		}
	}
})();
