/* Naota's service worker - here ONLY to receive push notifications.

   It deliberately caches NOTHING. Naota is self-hosted: owners update by pulling a new version and reloading the
   page, and a caching service worker would keep serving the old one, turning every upgrade into a hunt for "I fixed
   it, so why has nothing changed". So this file does just two things: it shows notifications, and it takes the owner
   to the right place when one is tapped.

   It is served from the site ROOT through the /sw.js route (see main.service_worker), so it controls "/" rather than
   "/static/".

   ONE NARROW EXCEPTION: a fallback for when the server CANNOT be reached. The bug it fixes: after pressing update, the
   page reloaded while the server (or the Cloudflare tunnel in front of it) was still starting, and broke completely.
   Opening "/" and loading the dictionaries (/static/i18n/*.json) still ALWAYS asks the server first and uses the fresh
   copy. Only when the server cannot answer (offline, 502, 503, 504, 520-530) is the last good copy served, so the
   owner sees Naota with its "Reconnecting" strip instead of an error page. That copy may be older than the server:
   freshness.js asks for the version as soon as the server is back and reloads the page on a mismatch. Every other
   request is left alone, so the "no cache" reason above still holds. */
const SHELL_CACHE = 'naota-khung-v1';
const SHELL_PREFIX = 'naota-khung-';
const DICTIONARY = /^\/static\/i18n\/[a-z]{2,3}\.json$/;
const ICON = '/static/icon-192.png';
const ASK_TIMEOUT_MS = 600;

// statuses that mean "the server is not up yet", as opposed to a real answer
function serverDown(status) {
	return status === 502 || status === 503 || status === 504 || (status >= 520 && status <= 530);
}

// The cache key of a request the fallback covers, or "" for any request it must leave alone.
function shellKey(req) {
	if (req.method !== 'GET') return '';
	const u = new URL(req.url);
	if (u.origin !== self.location.origin) return '';
	if (req.mode === 'navigate' && u.pathname === '/') return u.origin + '/';
	if (DICTIONARY.test(u.pathname)) return u.origin + u.pathname;
	return '';
}

async function dropOldShells() {
	// caches left by an earlier version (SHELL_CACHE renamed) are removed
	const names = await caches.keys();
	for (const name of names) {
		if (name.indexOf(SHELL_PREFIX) === 0 && name !== SHELL_CACHE) await caches.delete(name);
	}
}

async function networkFirst(request, key) {
	let fresh;
	try {
		fresh = await fetch(request);
	} catch (offline) {
		const kept = await caches.match(key);
		if (kept) return kept;
		throw offline;
	}
	if (fresh.ok && !fresh.redirected) {
		const shell = await caches.open(SHELL_CACHE);
		await shell.put(key, fresh.clone()).catch(() => {});
		return fresh;
	}
	if (serverDown(fresh.status)) {
		const kept = await caches.match(key);
		if (kept) return kept;
	}
	return fresh;
}

self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', (event) => {
	event.waitUntil(dropOldShells().then(() => self.clients.claim()));
});

self.addEventListener('fetch', (event) => {
	const key = shellKey(event.request);
	// no respondWith: the browser carries on as if there were no service worker
	if (key) event.respondWith(networkFirst(event.request, key));
});

// The chat a tab is showing (push.js replies); null when no reply comes within ASK_TIMEOUT_MS.
function askSession(client) {
	return new Promise((resolve) => {
		let settled = false;
		const settle = (value) => {
			if (settled) return;
			settled = true;
			resolve(value);
		};
		const channel = new MessageChannel();
		channel.port1.onmessage = (msg) => settle(String((msg.data && msg.data.session_id) || ''));
		setTimeout(() => settle(null), ASK_TIMEOUT_MS);
		try {
			client.postMessage({ type: 'naota-which-session' }, [channel.port2]);
		} catch (e) {
			settle(null);
		}
	});
}

function windows() {
	return self.clients.matchAll({ type: 'window', includeUncontrolled: true });
}

function readPush(data) {
	try {
		return data ? data.json() : {};
	} catch (e) {
		return { body: (data && data.text()) || '' };
	}
}

// quiet_if_visible: the server sets it for something the owner may already be watching (a long chat turn that has
// just ended). A device where Naota is open and in front of them needs no notification: the answer is on screen.
async function ownerIsWatching(d) {
	if (!d.quiet_if_visible) return false;
	const front = (await windows()).filter((c) => c.visibilityState === 'visible' && c.focused);
	if (!front.length) return false;
	// session_id (2026-11-17): only a tab showing THAT chat counts as watching, so another chat on screen still gets
	// the notice. A tab that does not reply (an older page) keeps the old rule: in front means watching.
	if (!d.session_id) return true;
	const shown = await Promise.all(front.map(askSession));
	return shown.some((sid) => sid === null || sid === d.session_id);
}

self.addEventListener('push', (event) => {
	const d = readPush(event.data);
	const options = {
		body: d.body || '',
		icon: ICON,
		badge: ICON,
		// a notification with the same tag REPLACES the older one instead of stacking; the server tags by inbox item,
		// so every result is one line and a resend never doubles it
		tag: d.tag || 'naota',
		data: { url: d.url || '/', nid: d.nid || '' },
		renotify: true,
	};
	event.waitUntil(
		ownerIsWatching(d).then((watching) => {
			if (!watching) return self.registration.showNotification(d.title || 'Naota', options);
		}),
	);
});

// What the owner did with a push: taps and swipes teach Naota which kinds deserve a buzz (server/push_policy.py).
// Fire and forget; a lost report is only one data point fewer.
function engage(notification, ev) {
	const nid = notification && notification.data && notification.data.nid;
	if (!nid) return Promise.resolve();
	return fetch('/push/engage', {
		method: 'POST',
		headers: { 'Content-Type': 'application/json' },
		body: JSON.stringify({ nid: nid, ev: ev }),
	}).catch(() => {});
}

self.addEventListener('notificationclose', (event) => {
	event.waitUntil(engage(event.notification, 'close'));
});

async function openFrom(notification, url) {
	await engage(notification, 'open');
	// If Naota is already open somewhere, FOCUS that tab and tell it to open the inbox item. A second tab would leave
	// the owner with two copies of Naota side by side, each on its own chat, and no idea why.
	for (const c of await windows()) {
		if (!c.url || new URL(c.url).origin !== self.location.origin) continue;
		try {
			c.postMessage({ type: 'naota-open-inbox', url: url });
		} catch (e) {}
		return c.focus();
	}
	return self.clients.openWindow(url);
}

self.addEventListener('notificationclick', (event) => {
	const note = event.notification;
	note.close();
	event.waitUntil(openFrom(note, (note.data && note.data.url) || '/'));
});
