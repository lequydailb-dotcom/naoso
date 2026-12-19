/* install-nudge.js - asks phone users to add Naota to the Home Screen, ONCE A DAY.

   Why it matters: on a phone, Naota in a browser tab and Naota as an installed app are two very
   different things, and the biggest difference is invisible. iOS ONLY delivers push
   notifications to a page added to the Home Screen (iOS 16.4+). Someone using Naota in plain
   Safari never gets background results and nothing tells them why. The "Open as app" button on
   the status bar only appears in browsers with beforeinstallprompt (Chrome/Edge), so iOS, where
   it matters most, has no button at all.

   Three rules keep the reminder from becoming a nuisance:

   1. ONCE A DAY, with a way to switch it off for good. "Don't remind me" is the exit for someone
      who decided not to install: nag them forever and they learn to close it unread, and a real
      notice later suffers the same fate.
   2. Not the moment the page opens. Wait until people have done what they came for; a popup over
      the screen in the first second gets closed by reflex.
      17/11/2026 (repo owner: "phải vào được màn sử dụng mới hiện chứ vừa mới đăng nhập đã hiện gây
      khó chịu, dùng một chút rồi hãng hiện ra"): 12 seconds after load was not enough, it covered
      the sign-in screen and the first-run setup. Now only REAL USE counts: the page is visible, no
      sign-in, setup or other dialog is open, and the user touched or typed within the last minute.
      After 3 minutes of such use (added up across visits, kept in localStorage) it may show, and
      never while the user is typing.
   3. Give EACH browser's own install path. iOS has no install button to press, so drawing an
      "Install" button in Safari promises something that does not exist; there the steps go
      through Share, then Add to Home Screen.

   The "Install on phone" button at the foot of the menu: with a once-a-day reminder, whoever
   pressed "Don't remind me" or closed it by accident would have no way back to the steps. The
   button is always there on a phone while Naota is NOT running as an app and opens the same
   popup. Once installed (opened from the Home Screen) it does not show, and installing during
   the session removes it. It ignores the "Don't remind me" flag: that flag silences the reminder
   that pops up by itself, not the user looking for the steps on purpose.
*/
(function () {
	'use strict';
	var LAST_SHOWN_KEY = 'naota.install.nhac_luc'; // when it last showed (epoch ms)
	var OPTED_OUT_KEY = 'naota.install.tat_nhac'; // "1" = the user said not to remind again
	var ONE_DAY_MS = 24 * 60 * 60 * 1000;
	var USED_KEY = 'naota.install.da_dung_ms'; // real use so far, added up (ms), see rule 2
	var NEEDED_USE_MS = 3 * 60 * 1000; // 3 minutes of use before the first reminder
	var TICK_MS = 5000; // look every 5 seconds
	var ACTIVE_WINDOW_MS = 60 * 1000; // a touch or key in the last minute still counts as use
	var lastTouch = 0; // last touch or keypress in this session

	function load(key) {
		try {
			return localStorage.getItem(key);
		} catch (e) {
			return null;
		}
	}
	function save(key, value) {
		try {
			localStorage.setItem(key, value);
		} catch (e) {}
	}
	function tr(key) {
		return window.t(key);
	}

	function runningAsApp() {
		try {
			if (window.matchMedia('(display-mode: standalone)').matches) return true;
			return window.navigator.standalone === true; // older iOS standalone flag
		} catch (e) {
			return false;
		}
	}
	// iPadOS 13+ reports itself as a Mac and only maxTouchPoints gives it away; without this an
	// iPad would get the Android steps, pointing at a menu that is not there.
	function isIOS() {
		if (/iP(hone|ad|od)/.test(navigator.userAgent || '')) return true;
		return navigator.platform === 'MacIntel' && (navigator.maxTouchPoints || 0) > 1;
	}
	function isPhone() {
		try {
			if (window.matchMedia('(max-width: 860px)').matches) return true;
			return window.matchMedia('(pointer: coarse)').matches;
		} catch (e) {
			return false;
		}
	}

	function isDue() {
		if (load(OPTED_OUT_KEY) === '1') return false;
		var shownAt = Number(load(LAST_SHOWN_KEY) || 0);
		if (!shownAt) return true;
		return Date.now() - shownAt >= ONE_DAY_MS;
	}

	function removeNode(node) {
		if (node && node.parentNode) node.parentNode.removeChild(node);
	}

	function step(before, bold, after) {
		return '<li>' + before + ' <b>' + bold + '</b>' + after + '</li>';
	}

	function stepsHtml(ios, canPrompt) {
		if (ios) {
			return (
				'<ol class="inud-buoc">' +
				step(tr('instl.ios1_a'), tr('instl.ios1_b'), ' ' + tr('instl.ios1_c')) +
				step(tr('instl.ios2_a'), tr('instl.ios2_b'), '.') +
				step(tr('instl.tap'), tr('instl.ios3_b'), ' ' + tr('instl.ios3_c')) +
				'</ol>'
			);
		}
		if (canPrompt) {
			return (
				'<p class="inud-mo">' +
				tr('instl.tap') +
				' <b>' +
				tr('instl.cai') +
				'</b>, ' +
				tr('instl.tap_note') +
				'</p>'
			);
		}
		var orOther = ' ' + tr('instl.menu2_or') + ' <b>' + tr('instl.menu2_c') + '</b>.';
		return (
			'<ol class="inud-buoc">' +
			step(tr('instl.menu1_a'), 'menu', ' ' + tr('instl.menu1_b')) +
			step(tr('instl.menu2_a'), tr('instl.menu2_b'), orOther) +
			'</ol>'
		);
	}

	function button(cls, id, key) {
		return '<button type="button" class="' + cls + '" id="' + id + '">' + tr(key) + '</button>';
	}

	function showGuide(fromMenu) {
		var ios = isIOS();
		var canPrompt = !!(window.NaotaInstall && window.NaotaInstall.coHopCai());
		var box = document.createElement('div');
		box.className = 'inud-wrap';
		box.setAttribute('role', 'dialog');
		box.setAttribute('aria-label', tr('instl.title'));
		var actions =
			// Opened from the menu on purpose: no "Don't remind me", the user is asking.
			(fromMenu ? '' : button('inud-tat', 'inudTat', 'instl.tat')) +
			'<span class="inud-day"></span>' +
			button('inud-sau', 'inudSau', 'instl.sau') +
			(canPrompt && !ios ? button('inud-cai', 'inudCai', 'instl.cai') : '');
		box.innerHTML =
			'<div class="inud-nen"></div><div class="inud-hop"><div class="inud-dau">' +
			'<img class="inud-icon" src="/static/icon-192.png" alt=""><div class="inud-tieude">' +
			'<b>' +
			tr('instl.title') +
			'</b><span>' +
			tr('instl.sub_a') +
			' <b>' +
			tr('instl.sub_b') +
			'</b> ' +
			tr('instl.sub_c') +
			'</span></div></div>' +
			stepsHtml(ios, canPrompt) +
			'<div class="inud-nut">' +
			actions +
			'</div></div>';
		document.body.appendChild(box);

		// Record the time AS SOON AS it shows, before any press: closing by swipe or reload also
		// counts as "reminded today", or every refresh would pop it again. Opening it from the
		// menu counts too, since a reminder right after reading the steps would be redundant.
		save(LAST_SHOWN_KEY, String(Date.now()));

		var close = function () {
			removeNode(box);
		};
		var later = box.querySelector('#inudSau');
		var never = box.querySelector('#inudTat');
		var install = box.querySelector('#inudCai');
		if (later) later.onclick = close;
		if (never)
			never.onclick = function () {
				save(OPTED_OUT_KEY, '1');
				close();
			};
		if (install)
			install.onclick = async function () {
				install.disabled = true;
				var accepted = await window.NaotaInstall.moHopCai();
				close();
				// Installed: stop for good. Declined: remind again tomorrow as usual.
				if (accepted) {
					save(OPTED_OUT_KEY, '1');
					removeMenuButton();
				}
			};
		var backdrop = box.querySelector('.inud-nen');
		if (backdrop) backdrop.onclick = close;
		document.addEventListener('keydown', function onEscape(e) {
			if (e.key !== 'Escape') return;
			close();
			document.removeEventListener('keydown', onEscape);
		});
	}

	// The sign-in screen, the first-run setup, any open .modal-overlay, or the menu drawer: not
	// yet real use of the app.
	function isCovered() {
		if (document.querySelector('.modal-overlay.open')) return true;
		return document.body.classList.contains('nav-open');
	}
	function isTyping() {
		var focused = document.activeElement;
		if (!focused) return false;
		return (
			focused.tagName === 'INPUT' || focused.tagName === 'TEXTAREA' || focused.isContentEditable
		);
	}
	function usedMs() {
		return Number(load(USED_KEY) || 0);
	}
	function wanted() {
		return isPhone() && !runningAsApp() && isDue();
	}

	// One 5-second tick: add to the use time when the user is really using the app, then see
	// whether the reminder is due.
	function tick() {
		if (!wanted()) return;
		var visible = document.visibilityState !== 'hidden';
		var active = lastTouch && Date.now() - lastTouch < ACTIVE_WINDOW_MS;
		if (visible && !isCovered() && active && usedMs() < NEEDED_USE_MS) {
			save(USED_KEY, String(usedMs() + TICK_MS));
		}
		tryShow();
	}

	function tryShow() {
		if (!wanted()) return;
		if (usedMs() < NEEDED_USE_MS) return;
		if (isCovered() || isTyping()) return;
		if (document.querySelector('.inud-wrap')) return;
		showGuide();
	}

	/** Open the steps right away, skipping the once-a-day rhythm (the menu button). */
	function openGuide() {
		if (runningAsApp()) return;
		removeNode(document.querySelector('.inud-wrap'));
		// Close the phone menu drawer first so the steps do not sit on top of it. Close it
		// directly instead of tapping the backdrop: the backdrop ignores taps in its first 400ms
		// (mobile-chat.js).
		document.body.classList.remove('nav-open');
		var backdrop = document.getElementById('navBackdrop');
		if (backdrop) backdrop.hidden = true;
		showGuide(true);
	}

	// The "Install on phone" button at the foot of the menu.
	function paintMenuButton(btn) {
		var label = tr('instl.rail');
		var icon = typeof window.ic === 'function' ? window.ic('download') : '';
		// A touch tablet or laptop shows this in the 160px computer rail, where "Install on
		// phone" does not fit; CSS shows the short label there and the long one in the drawer.
		btn.innerHTML =
			icon +
			'<span class="rf-install-chu">' +
			label +
			'</span><span class="rf-install-short">' +
			tr('instl.rail_short') +
			'</span>';
		btn.title = label;
		btn.setAttribute('aria-label', label);
	}
	function addMenuButton() {
		if (!isPhone() || runningAsApp()) return;
		var foot = document.querySelector('.rail-foot');
		if (!foot || foot.querySelector('.rf-install')) return;
		var btn = document.createElement('button');
		btn.type = 'button';
		btn.className = 'rf-install';
		paintMenuButton(btn);
		btn.onclick = openGuide;
		// Sits above "Give a star" when that button exists (script order must not decide it).
		foot.insertBefore(btn, foot.querySelector('.rf-star'));
	}
	function removeMenuButton() {
		removeNode(document.querySelector('.rail-foot .rf-install'));
	}

	// Installed means never remind again, even if a later visit comes through a browser tab.
	window.addEventListener('appinstalled', function () {
		save(OPTED_OUT_KEY, '1');
		removeMenuButton();
	});
	window.addEventListener('naota:i18n', function () {
		var btn = document.querySelector('.rail-foot .rf-install');
		if (btn) paintMenuButton(btn);
	});

	function markTouch() {
		lastTouch = Date.now();
	}
	function start() {
		addMenuButton();
		['pointerdown', 'keydown', 'touchstart'].forEach(function (type) {
			document.addEventListener(type, markTouch, { capture: true, passive: true });
		});
		setInterval(tick, TICK_MS);
	}
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
	else start();

	window.NaotaInstallNudge = {
		thu: tryShow,
		nhip: tick,
		moHuongDan: openGuide,
		denHen: isDue,
		laIOS: isIOS,
		laDienThoai: isPhone,
		dangBiChe: isCovered,
	};
})();
