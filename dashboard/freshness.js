// Stale-copy guard: notices when this browser runs code that no longer matches the server.
//
// Why it exists: an owner once reported that a fix "did nothing" although it was merged and
// the server updated. The browser was still running an old sessions-ui.js while the label
// next to it was already new, because the two travel differently. Translations are fetched
// with `cache: no-cache` and are always current; .js/.css files carry `?v=` and a one-year
// immutable header, so any cache layer that ignores the query keeps them forever. The result
// is a silent failure nobody can reproduce.
//
// Why the version number is not enough: in that very case the version matched and the
// content did not. So the page embeds the crc32 of every asset, and this file fetches each
// asset again exactly as the page did (served from cache, no network), hashes it and
// compares.
//
// What it trusts: index.html is sent with `no-store`, so the <script id="naota-fresh"> block
// inside it is always current. This file itself is loaded without `?v=` and marked
// `no-cache` (see the static cache middleware), otherwise the guard could go stale too.
(function () {
	'use strict';

	const POLL_MS = 5 * 60 * 1000;
	const FIRST_CHECK_DELAY_MS = 1200;
	const EARLY_CHECK_DELAY_MS = 2500;
	const EARLY_RETRY_MS = 5000;
	const EARLY_MAX_TRIES = 24;
	const READY_GIVE_UP_MS = 90000;
	const YOUNG_PAGE_MS = 120000;
	const AUTO_RELOAD_GAP_MS = 30000;
	// Session flag that stops an endless reload loop.
	const RELOADED_KEY = 'naota-fresh-reloaded';
	// Fingerprint of an asset set already verified on this device. Hashing every asset (100+
	// files, close to 4 MB) right after opening is the heaviest thing a phone does while it
	// is still building the page, so a known-good set is not hashed again. An update changes
	// the fingerprint, which brings the check back.
	const CHECKED_KEY = 'naota-fresh-checked';
	const VERSION_KEY = 'naota-fresh-version';
	const AUTO_RELOAD_KEY = 'naota-fresh-autoreload';
	const BATCH_PREFIX = 'naota.batch.';

	// Run `work`, answering `fallback` if it throws (storage can be blocked, JSON can be bad).
	const quietly = (work, fallback) => {
		try {
			return work();
		} catch (_) {
			return fallback;
		}
	};
	const later = (work, ms) => setTimeout(work, ms);
	const reloadPage = () => location.reload();

	function readManifest() {
		const node = document.getElementById('naota-fresh');
		return node ? quietly(() => JSON.parse(node.textContent || '{}'), null) : null;
	}

	// Plain table-driven CRC-32, bit for bit the same as Python's zlib.crc32 used by the
	// server. Web Crypto is avoided on purpose: it only exists in a secure context, and Naota
	// often runs over plain http:// on a VPS address, where the guard is needed most.
	let crcTable = null;
	function getCrcTable() {
		if (crcTable) return crcTable;
		crcTable = new Uint32Array(256);
		for (let n = 0; n < 256; n++) {
			let value = n;
			for (let bit = 0; bit < 8; bit++)
				value = value & 1 ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
			crcTable[n] = value >>> 0;
		}
		return crcTable;
	}

	function crc32(bytes) {
		const table = getCrcTable();
		let acc = 0xffffffff;
		for (let i = 0; i < bytes.length; i++) acc = table[(acc ^ bytes[i]) & 0xff] ^ (acc >>> 8);
		const hex = ((acc ^ 0xffffffff) >>> 0).toString(16);
		return ('00000000' + hex).slice(-8);
	}

	// Fetch an asset the way the page loaded it, with the default cache mode, so the answer
	// is the copy the browser actually runs. Forcing a refresh would measure the server's
	// file instead, which is the wrong end.
	const fetchAsLoaded = (url) =>
		fetch(url, { credentials: 'same-origin' })
			.then((response) => (response.ok ? response.arrayBuffer() : null))
			.catch(() => null);

	const getJson = (url) =>
		fetch(url, { credentials: 'same-origin', cache: 'no-store' }).then((response) =>
			response.ok ? response.json() : null,
		);

	// Resolves to the assets whose running content differs from what the server holds.
	function findStaleAssets(manifest) {
		const assets = manifest.assets || {};
		const names = Object.keys(assets);
		if (names.length === 0) return Promise.resolve([]);
		const versionKey = encodeURIComponent(manifest.version || '0');
		const checkOne = (name) => {
			// The `?v=` must be exactly the key the page used, or this is a different URL: a
			// cache miss that measures the server's copy. The server stamps each asset with its
			// own crc (see `root()` in main.py); older servers used the version number.
			const cacheKey = encodeURIComponent(assets[name] || '') || versionKey;
			return fetchAsLoaded('/static/' + name + '?v=' + cacheKey).then((buffer) => {
				// Unreadable means unknown, and unknown is never reported as stale.
				if (!buffer) return null;
				return crc32(new Uint8Array(buffer)) === assets[name] ? null : name;
			});
		};
		return Promise.all(names.map(checkOne)).then((results) => results.filter(Boolean));
	}

	// ---- The banner ----------------------------------------------------------------------
	const BANNER_CSS = [
		'#naota-fresh-bar{position:fixed;left:50%;transform:translateX(-50%);top:14px;z-index:99999;',
		'display:flex;align-items:center;gap:12px;width:min(92vw,720px);box-sizing:border-box;padding:12px 16px;',
		'border-radius:12px;border:1px solid var(--yellow,#e0a800);background:var(--bg2,#1b1f2a);',
		'color:var(--text,#e8eaf0);font-size:16px;line-height:1.5;box-shadow:0 10px 30px rgba(0,0,0,.4)}',
		'#naota-fresh-bar .jf-txt{flex:1 1 auto;min-width:0;overflow-wrap:anywhere}',
		'#naota-fresh-bar .jf-sub{display:block;margin-top:3px;font-size:14px;opacity:.8}',
		// Both buttons share one height; the main one takes the theme's accent ink so it stays
		// readable on light and dark backgrounds alike.
		'#naota-fresh-bar button{flex:none;cursor:pointer;border-radius:8px;font-size:16px;line-height:1.25;',
		'padding:8px 16px;min-height:40px;font-family:inherit;font-weight:600;',
		'border:1px solid var(--btn-line,rgba(140,140,160,.5))}',
		'#naota-fresh-bar .jf-ok{background:var(--yellow,#e0a800);border-color:var(--yellow,#e0a800);',
		'color:var(--on-accent,#1a1a1a);font-weight:700}',
		'#naota-fresh-bar .jf-x{background:var(--btn-fill,transparent);color:var(--text,#e8eaf0)}',
		'#naota-fresh-bar .jf-x:hover{background:var(--btn-fill-hover,transparent)}',
		'@media(max-width:600px){#naota-fresh-bar{flex-wrap:wrap;gap:10px;top:max(12px,env(safe-area-inset-top))}',
		'#naota-fresh-bar .jf-txt{flex:1 0 100%}#naota-fresh-bar button{white-space:nowrap}}',
	].join('');

	function element(tag, className, text) {
		const node = document.createElement(tag);
		if (className) node.className = className;
		if (text != null) node.textContent = text;
		return node;
	}

	function showBanner(title, detail, actionLabel, onAction) {
		if (document.getElementById('naota-fresh-bar')) return;
		const style = element('style', '', BANNER_CSS);
		const banner = element('div');
		banner.id = 'naota-fresh-bar';
		banner.setAttribute('role', 'status');
		const message = element('div', 'jf-txt', title);
		if (detail) message.appendChild(element('span', 'jf-sub', detail));
		const action = element('button', 'jf-ok', actionLabel);
		action.onclick = onAction;
		const dismiss = element('button', 'jf-x', window.t('cs.fm_fix_later'));
		dismiss.onclick = () => banner.remove();
		[message, action, dismiss].forEach((child) => banner.appendChild(child));
		document.head.appendChild(style);
		document.body.appendChild(banner);
	}

	// Never reload on its own: the owner may be halfway through a long message, and losing it
	// to something they did not click is worse than the stale code. Offer, let them click.
	const offerNewVersion = (newVersion) =>
		showBanner(
			window.t('fresh.new_ver', { ver: newVersion }),
			window.t('fresh.new_ver_sub'),
			window.t('fresh.reload'),
			reloadPage,
		);

	function describeFiles(names) {
		const shown = names.slice(0, 3).join(', ');
		const hidden = names.length - 3;
		return hidden > 0 ? shown + ' ' + window.t('fresh.more_files', { count: hidden }) : shown;
	}

	function reportStaleCopy(names, alreadyReloaded) {
		const files = describeFiles(names);
		const markAndReload = () => {
			quietly(() => sessionStorage.setItem(RELOADED_KEY, '1'));
			reloadPage();
		};
		// After a reload that did not help, the cache sits outside the page (proxy, CDN): say
		// exactly what to press instead of offering the same button forever.
		const stuckKeys = { phim: 'Ctrl+Shift+R', phim_mac: 'Cmd+Shift+R', ds: files };
		const banner = alreadyReloaded
			? [
					window.t('fresh.stuck_title'),
					window.t('fresh.stuck_sub', stuckKeys),
					window.t('common.retry'),
					() => location.reload(true),
				]
			: [
					window.t('fresh.stale_title'),
					window.t('fresh.stale_sub', { ds: files }),
					window.t('fresh.reload'),
					markAndReload,
				];
		showBanner(...banner);
	}

	// Reload only once the server is really back. After an update the page used to reload
	// 1.5 s after /version changed; if the server or its tunnel was still flapping, the new
	// page came up broken and showed raw keys. Wait until /app-version and the base dictionary
	// both answer JSON twice in a row, or 90 s at most (i18n/index.js still recovers by itself
	// if that last attempt misses).
	function reloadWhenServerReady() {
		const waitingSince = Date.now();
		let goodRounds = 0;
		const softJson = (url) => getJson(url).catch(() => null);
		const probe = () =>
			Promise.all([softJson('/app-version'), softJson('/static/i18n/vi.json')]).then(
				([version, dictionary]) => {
					const healthy = version && version.version && dictionary;
					goodRounds = healthy ? goodRounds + 1 : 0;
					const giveUp = Date.now() - waitingSince > READY_GIVE_UP_MS;
					if (goodRounds >= 2 || giveUp) reloadPage();
					else later(probe, 1000);
				},
			);
		probe();
	}
	window.NaotaReloadWhenReady = reloadWhenServerReady;

	// ---- Startup -------------------------------------------------------------------------
	const manifest = readManifest();
	// Older servers do not embed the block: stay silent and touch nothing.
	if (!manifest) return;

	// Code and styles renew themselves (every asset URL carries its own hash and the page is
	// never cached). What a reload does not renew is what Naota keeps in localStorage, and
	// Ctrl+Shift+R leaves it alone too: the per-moment request batches of fetch-gop.js
	// ("naota.batch.*"), recorded by the previous version. The first page on a new version
	// drops them so this version records its own. This file runs before fetch-gop.js.
	function dropBatchLists() {
		const doomed = [];
		for (let index = 0; index < localStorage.length; index++) {
			const key = localStorage.key(index);
			if (key && key.startsWith(BATCH_PREFIX)) doomed.push(key);
		}
		doomed.forEach((key) => localStorage.removeItem(key));
	}
	function noteVersion() {
		const previous = localStorage.getItem(VERSION_KEY);
		if (previous !== manifest.version) {
			if (previous) quietly(dropBatchLists);
			localStorage.setItem(VERSION_KEY, String(manifest.version || ''));
		}
	}
	quietly(noteVersion);

	// Fingerprint of the whole asset set (names and crcs), hashed with the crc32 above.
	const setFingerprint = quietly(() => {
		const assets = manifest.assets || {};
		const pairs = Object.keys(assets)
			.sort()
			.map((name) => name + ':' + assets[name]);
		const summary = (manifest.version || '') + '|' + pairs.join(',');
		return crc32(new TextEncoder().encode(summary));
	}, '');

	const alreadyVerified = () =>
		quietly(() => !!setFingerprint && localStorage.getItem(CHECKED_KEY) === setFingerprint, false);

	const rememberVerified = (matched) =>
		quietly(() =>
			matched && setFingerprint
				? localStorage.setItem(CHECKED_KEY, setFingerprint)
				: localStorage.removeItem(CHECKED_KEY),
		);

	const reloadedBefore = quietly(() => sessionStorage.getItem(RELOADED_KEY) === '1', false);

	function handleCheckResult(stale) {
		const matched = stale.length === 0;
		rememberVerified(matched);
		if (matched) return quietly(() => sessionStorage.removeItem(RELOADED_KEY));
		console.warn('[naota fresh] running a stale copy of:', stale.join(', '));
		reportStaleCopy(stale, reloadedBefore);
	}

	function verifyContent() {
		if (alreadyVerified()) return;
		findStaleAssets(manifest).then(handleCheckResult);
	}

	// The content check is a safety net and runs after the page has loaded, never before.
	const scheduleContentCheck = () => later(verifyContent, FIRST_CHECK_DELAY_MS);
	if (document.readyState === 'complete') scheduleContentCheck();
	else window.addEventListener('load', scheduleContentCheck);

	// The server can be updated while this tab stays open: the version moves on, the page does
	// not. Ask on a timer, and also whenever the tab becomes visible again (often right after
	// the owner pressed update in another tab).
	let announced = false;
	function pollVersion() {
		if (announced || document.hidden) return;
		getJson('/app-version')
			.then((info) => {
				if (!info || !info.version || info.version === manifest.version) return;
				announced = true;
				// The owner is waiting on Update now: the new version is what they asked for, so
				// reload through the readiness wait instead of asking again.
				if (window.__naotaUpdating) reloadWhenServerReady();
				else offerNewVersion(info.version);
			})
			// One missed poll is no reason to bother anyone.
			.catch(() => {});
	}
	setInterval(pollVersion, POLL_MS);

	// Ask for the version right after opening and keep retrying until the server answers.
	// While the server is unreachable sw.js serves the page shell it kept, which may predate
	// an update. On a mismatch, a page younger than two minutes with an empty chat box and no
	// automatic reload in the last 30 s reloads straight away; otherwise it offers.
	const openedAt = Date.now();
	function canReloadQuietly() {
		const chatBox = document.getElementById('chatInput');
		const typing = !!(chatBox && chatBox.value.trim());
		const lastAuto = quietly(() => Number(sessionStorage.getItem(AUTO_RELOAD_KEY) || 0), 0);
		const now = Date.now();
		return now - openedAt < YOUNG_PAGE_MS && !typing && now - lastAuto > AUTO_RELOAD_GAP_MS;
	}
	function earlyVersionCheck(attempt) {
		getJson('/app-version')
			.then((info) => {
				if (!info || !info.version) throw new Error('not_ready');
				if (info.version === manifest.version || announced) return;
				if (!canReloadQuietly()) {
					announced = true;
					offerNewVersion(info.version);
				} else {
					quietly(() => sessionStorage.setItem(AUTO_RELOAD_KEY, String(Date.now())));
					reloadPage();
				}
			})
			.catch(() => {
				if (attempt < EARLY_MAX_TRIES) later(() => earlyVersionCheck(attempt + 1), EARLY_RETRY_MS);
			});
	}
	later(() => earlyVersionCheck(0), EARLY_CHECK_DELAY_MS);

	// The service worker is registered for everyone (it used to need push enabled) so the
	// fallback above exists. Browsers only allow it in a secure context (https or localhost);
	// on plain http by IP it is skipped without a word.
	const registerWorker = () =>
		navigator.serviceWorker.register('/sw.js', { scope: '/' }).catch(() => {});
	quietly(() => {
		if ('serviceWorker' in navigator && window.isSecureContext) {
			window.addEventListener('load', () => later(registerWorker, 3000));
		}
	});
	document.addEventListener('visibilitychange', () => {
		if (!document.hidden) pollVersion();
	});
})();
