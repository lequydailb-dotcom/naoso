/* push.js - browser Web Push sign-up for Naota.

   Ground rules:
   - Permission is requested only from a click on the Turn on button, never on page load.
     Browsers treat an unprompted request as spam and Chrome may block the site for good,
     which would also break the later time the owner really wants it.
   - Without a secure context (https, or localhost) the switch is hidden with the reason;
     plain http over a LAN IP has no workaround.
   - A missed push never loses a message: the inbox on the server holds it. This switch only
     controls the doorbell.
*/
(function () {
	'use strict';

	var registration = null;

	// Turning off only unsubscribes; the browser permission stays "granted" because a page
	// cannot revoke it. Without this marker the silent reconnect at load time would switch push
	// back on (seen in practice: "I turned push off on the computer and it came back").
	var OFF_MARKER = 'naota.push.off';

	function supported() {
		return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
	}

	function secure() {
		return window.isSecureContext === true;
	}

	function usable() {
		return supported() && secure();
	}

	function turnedOffHere() {
		try {
			return localStorage.getItem(OFF_MARKER) === '1';
		} catch (err) {
			return false;
		}
	}

	function rememberOff(off) {
		try {
			if (off) localStorage.setItem(OFF_MARKER, '1');
			else localStorage.removeItem(OFF_MARKER);
		} catch (err) {
			/* storage blocked: nothing to remember */
		}
	}

	function failure(err) {
		return { ok: false, error: (err && err.message) || String(err) };
	}

	// Why push cannot be switched on here, or "" when nothing stands in the way.
	function blocker() {
		if (!secure()) return window.t('push.err_khong_https');
		if (!supported()) return window.t('push.err_khong_ho_tro');
		return Notification.permission === 'denied' ? window.t('push.err_bi_chan') : '';
	}

	// base64url text to bytes, as pushManager.subscribe expects for the VAPID key.
	function keyBytes(text) {
		var padded = text + '===='.slice(0, (4 - (text.length % 4)) % 4);
		var binary = atob(padded.replace(/-/g, '+').replace(/_/g, '/'));
		var bytes = new Uint8Array(binary.length);
		for (var i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
		return bytes;
	}

	// Raw key bytes back to unpadded base64url, to compare with the server key.
	function keyText(buffer) {
		var binary = String.fromCharCode.apply(null, new Uint8Array(buffer));
		return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
	}

	async function workerRegistration() {
		if (registration) return registration;
		if (!usable()) return null;
		// Scope "/" is allowed because the server serves /sw.js at the root with Service-Worker-Allowed.
		registration = await navigator.serviceWorker.register('/sw.js', { scope: '/' });
		await navigator.serviceWorker.ready;
		return registration;
	}

	async function dangBat() {
		if (!usable() || Notification.permission !== 'granted') return false;
		try {
			var reg = await workerRegistration();
			return reg ? !!(await reg.pushManager.getSubscription()) : false;
		} catch (err) {
			return false;
		}
	}

	function postJson(url, payload) {
		return fetch(url, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		});
	}

	// An existing subscription made with an old server key (state wiped, machine rebuilt) never
	// receives anything, so drop it and subscribe again rather than keep it silently.
	async function currentSubscription(reg, serverKey) {
		var existing = await reg.pushManager.getSubscription();
		if (!existing) return null;
		var oldKey = existing.options && existing.options.applicationServerKey;
		if (oldKey && keyText(oldKey) === serverKey) return existing;
		try {
			await existing.unsubscribe();
		} catch (err) {
			/* already gone */
		}
		return null;
	}

	async function bat() {
		var reason = blocker();
		if (reason) return { ok: false, error: reason };
		try {
			var answer = await Notification.requestPermission();
			if (answer !== 'granted') return { ok: false, error: window.t('push.err_chua_cho_phep') };
			var reg = await workerRegistration();
			if (!reg) return { ok: false, error: window.t('push.err_service_worker') };
			var serverKey = (await (await fetch('/push/key')).json()).key;
			if (!serverKey) return { ok: false, error: window.t('push.err_thieu_vapid') };
			var subscription =
				(await currentSubscription(reg, serverKey)) ||
				(await reg.pushManager.subscribe({
					userVisibleOnly: true,
					applicationServerKey: keyBytes(serverKey),
				}));
			var reply = await (
				await postJson('/push/subscribe', {
					subscription: subscription.toJSON(),
					nhan: navigator.userAgent.slice(0, 110),
				})
			).json();
			if (!reply.ok)
				return { ok: false, error: reply.error || window.t('push.err_may_chu_tu_choi') };
			rememberOff(false);
			return { ok: true };
		} catch (err) {
			return failure(err);
		}
	}

	async function tat() {
		// Remember first: if unsubscribing breaks halfway, the next load still stays off.
		rememberOff(true);
		try {
			var reg = await workerRegistration();
			var subscription = reg && (await reg.pushManager.getSubscription());
			if (subscription) {
				await postJson('/push/unsubscribe', { endpoint: subscription.endpoint });
				await subscription.unsubscribe();
			}
			return { ok: true };
		} catch (err) {
			return failure(err);
		}
	}

	// Results per device: an early version only asked "did anything arrive", so a working
	// computer hid a broken phone.
	async function thu() {
		try {
			var report = await (await fetch('/push/test', { method: 'POST' })).json();
			var devices = report.devices || [];
			if (!devices.length) return { ok: false, error: window.t('push.err_chua_co_thiet_bi') };
			var failed = devices.filter(function (device) {
				return !device.ok;
			});
			if (!failed.length) return { ok: true, so: devices.length };
			var first = failed[0];
			var message = window.t('push.err_dv_khong_nhan', { dv: first.dich_vu });
			if (first.ma) message += ' (HTTP ' + first.ma + ')';
			if (first.loi) message += ': ' + String(first.loi).slice(0, 90);
			return { ok: false, so: devices.length, soHong: failed.length, error: message };
		} catch (err) {
			return failure(err);
		}
	}

	// Devices the server pushes to, so the switch can say "2 devices".
	async function thietBi() {
		try {
			var info = await (await fetch('/push/key')).json();
			return info.devices || [];
		} catch (err) {
			return [];
		}
	}

	function shownSession() {
		try {
			return (window.NaotaSessions && window.NaotaSessions.current()) || '';
		} catch (err) {
			return '';
		}
	}

	// Messages from sw.js: which chat is on screen (no "answered" notice for the chat being
	// read), and open the inbox after a notification tap focused this tab.
	function onWorkerMessage(evt) {
		var data = evt.data || {};
		if (data.type === 'naota-which-session') {
			var sid = shownSession();
			try {
				if (evt.ports && evt.ports[0]) evt.ports[0].postMessage({ session_id: sid });
			} catch (err) {
				/* port closed */
			}
			return;
		}
		if (data.type !== 'naota-open-inbox') return;
		try {
			if (window.NaotaInbox) window.NaotaInbox.moTu(data.url || '');
		} catch (err) {
			/* inbox not ready */
		}
	}
	if ('serviceWorker' in navigator) {
		navigator.serviceWorker.addEventListener('message', onWorkerMessage);
	}

	// Presence: sw.js only sees tabs on its own device, so each tab also tells the server which
	// chat it shows and whether the owner is there (visible, and focused or touched within two
	// minutes). An answer in a chat being read anywhere rings no device (push_presence.py).
	// Sent on change and every 30 s while active; "inactive" goes out as soon as the tab hides.
	var TAB_ID = Math.random().toString(36).slice(2) + Date.now().toString(36);
	var IDLE_AFTER_MS = 120000;
	var HEARTBEAT_MS = 30000;
	var presence = { lastInput: Date.now(), lastSent: 0, lastKey: '' };

	function presenceNow() {
		var sid = String(shownSession());
		var focused = false;
		try {
			focused = document.hasFocus();
		} catch (err) {
			focused = false;
		}
		var recent = Date.now() - presence.lastInput < IDLE_AFTER_MS;
		var visible = document.visibilityState === 'visible';
		return { session_id: sid, active: Boolean(sid && visible && (focused || recent)) };
	}

	function beacon(body) {
		navigator.sendBeacon('/push/presence', new Blob([body], { type: 'application/json' }));
	}

	function reportPresence(force) {
		var state = presenceNow();
		var key = state.session_id + '|' + state.active;
		var stamp = Date.now();
		if (!force) {
			var unchanged = key === presence.lastKey;
			if (unchanged && (!state.active || stamp - presence.lastSent < HEARTBEAT_MS)) return;
			// A tab that was never active has nothing to take back.
			if (!presence.lastKey && !state.active) {
				presence.lastKey = key;
				return;
			}
		}
		presence.lastKey = key;
		presence.lastSent = stamp;
		var body = JSON.stringify({ tab: TAB_ID, session_id: state.session_id, active: state.active });
		try {
			if (!state.active && navigator.sendBeacon) {
				beacon(body);
				return;
			}
			fetch('/push/presence', {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: body,
				keepalive: true,
			}).catch(function () {});
		} catch (err) {
			/* offline or unloading */
		}
	}

	function refresh() {
		reportPresence(false);
	}

	function onInput() {
		presence.lastInput = Date.now();
		refresh();
	}

	function watchPresence() {
		var inputEvents = ['pointerdown', 'keydown', 'wheel', 'touchstart'];
		for (var i = 0; i < inputEvents.length; i += 1) {
			window.addEventListener(inputEvents[i], onInput, { passive: true, capture: true });
		}
		document.addEventListener('visibilitychange', refresh);
		window.addEventListener('focus', refresh);
		window.addEventListener('blur', function () {
			setTimeout(refresh, 50);
		});
		window.addEventListener('pagehide', function () {
			presence.lastKey = 'x';
			presence.lastInput = 0;
			try {
				if (navigator.sendBeacon) {
					beacon(JSON.stringify({ tab: TAB_ID, session_id: '', active: false }));
				}
			} catch (err) {
				/* page is going away anyway */
			}
		});
		// Switching chats fires no single event: check locally every 5 s, send only on change or heartbeat.
		setInterval(refresh, 5000);
	}
	// Missing browser APIs (old engines, test harnesses) cost only presence, never the push switch.
	try {
		watchPresence();
	} catch (err) {
		/* presence unavailable */
	}

	// With permission granted earlier, rebuild the subscription quietly on load (after a cache
	// wipe or a server key change). No prompt here. Skipped when the owner turned push off on
	// this browser: only the Turn on button brings it back.
	function reconnect() {
		if (!usable() || Notification.permission !== 'granted' || turnedOffHere()) return;
		setTimeout(function () {
			bat();
		}, 2500);
	}
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', reconnect);
	else reconnect();

	window.NaotaPush = {
		batDuoc: usable,
		lyDo: blocker,
		dangBat: dangBat,
		bat: bat,
		tat: tat,
		thu: thu,
		thietBi: thietBi,
	};
})();
