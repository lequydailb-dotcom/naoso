/*
 * NAOTA Browser page.
 * Spec: docs/dev/2026-12-trinh-duyet-tren-naota-spec.txt. Approved look: docs/design/browser-page.html.
 *
 * The Chromium itself lives on the Naota machine (server/browser_panel.py). This page only paints the
 * pictures it streams and forwards the owner's mouse, touch and keyboard, so a site can be signed in to
 * from a phone or a laptop and the sign-in kept in the Cookies vault for the AI to reuse.
 *
 * Transport: a single WebSocket. Binary messages are page pictures, text messages are small JSON objects.
 * Entry points for console.js: window.NaotaBrowser.render(el) on open, window.NaotaBrowser.leave() on close.
 * The DOM-free helpers below are also exported for tests/js/test_browser_panel_input.js.
 */
(function () {
	'use strict';

	/* ===================== DOM-free helpers ===================== */

	// The hidden typing box always holds one zero-width space in front. A phone keyboard that erases it has
	// pressed Backspace on an "empty" box: that is a real Backspace for the page.
	const SENT = '\u200b';

	const isHighSurrogate = (code) => code >= 0xd800 && code <= 0xdbff;
	const isLowSurrogate = (code) => code >= 0xdc00 && code <= 0xdfff;

	/**
	 * Turn two snapshots of the typing box into an edit for the page: erase `back` characters, then type
	 * `text`. Input methods (Telex, autocorrect) rewrite the tail of a word, so everything after the shared
	 * prefix is replaced.
	 */
	function diffInput(before, after) {
		const prev = String(before || '');
		const next = String(after || '');
		const limit = Math.min(prev.length, next.length);
		let shared = 0;
		while (shared < limit && prev.charCodeAt(shared) === next.charCodeAt(shared)) shared += 1;
		// Do not cut an emoji in half: if the split lands inside a surrogate pair, move to its start.
		const splitsPair =
			shared > 0 &&
			shared < prev.length &&
			isLowSurrogate(prev.charCodeAt(shared)) &&
			isHighSurrogate(prev.charCodeAt(shared - 1));
		if (splitsPair) shared -= 1;
		// Count erased code points, so one emoji costs one Backspace.
		const erased = [...prev.slice(shared)].length;
		return { back: erased, text: next.slice(shared).replaceAll(SENT, '') };
	}

	const atLeastOne = (value) => Math.max(1, +value || 1);
	const clamp = (value, low, high) => Math.min(high, Math.max(low, value));

	/**
	 * Unzoomed placement of the page picture inside the frame: shrunk to fit if needed (never enlarged),
	 * centred horizontally, pinned to the top.
	 */
	function fitRect(frameW, frameH, pageW, pageH) {
		const fw = atLeastOne(frameW);
		const fh = atLeastOne(frameH);
		const pw = atLeastOne(pageW);
		const ph = atLeastOne(pageH);
		const scale = Math.min(1, fw / pw, fh / ph);
		const width = pw * scale;
		return { s: scale, w: width, h: ph * scale, x: (fw - width) / 2, y: 0 };
	}

	/** Zoomed placement: a picture larger than the frame may pan, but never so far that a gap shows. */
	function clampView(frameW, frameH, base, zoom, left, top) {
		const width = base.w * zoom;
		const height = base.h * zoom;
		const x = width > frameW ? clamp(left, frameW - width, 0) : (frameW - width) / 2;
		const y = height > frameH ? clamp(top, frameH - height, 0) : base.y;
		return { left: x, top: y, w: width, h: height };
	}

	/** Screen coordinates to page CSS pixels (one decimal), or null when the point misses the picture. */
	function toPage(clientX, clientY, rect, pageW, pageH) {
		if (!rect || rect.width <= 0 || rect.height <= 0) return null;
		const u = (clientX - rect.left) / rect.width;
		const v = (clientY - rect.top) / rect.height;
		if (u < 0 || v < 0 || u > 1 || v > 1) return null;
		const tenth = (n) => Math.round(n * 10) / 10;
		return { x: tenth(u * pageW), y: tenth(v * pageH) };
	}

	/** Binary picture message layout: uint32 big-endian header size, the JSON header, then JPEG data. */
	function parseFrame(buffer) {
		if (!buffer || buffer.byteLength < 4) return null;
		const headerSize = new DataView(buffer).getUint32(0);
		if (headerSize <= 0 || headerSize + 4 > buffer.byteLength) return null;
		let header;
		try {
			const bytes = new Uint8Array(buffer, 4, headerSize);
			header = JSON.parse(new TextDecoder().decode(bytes));
		} catch (err) {
			return null;
		}
		return { head: header, jpeg: new Uint8Array(buffer, 4 + headerSize) };
	}

	/** Modifier bit mask in the order Chrome DevTools expects: Alt 1, Ctrl 2, Meta 4, Shift 8. */
	function modsOf(e) {
		let bits = 0;
		if (e.altKey) bits |= 1;
		if (e.ctrlKey) bits |= 2;
		if (e.metaKey) bits |= 4;
		if (e.shiftKey) bits |= 8;
		return bits;
	}

	// Keys that travel as key presses rather than text, with their Windows virtual key codes.
	const NAMED_KEYS = {
		Backspace: 8,
		Tab: 9,
		Enter: 13,
		Escape: 27,
		PageUp: 33,
		PageDown: 34,
		End: 35,
		Home: 36,
		ArrowLeft: 37,
		ArrowUp: 38,
		ArrowRight: 39,
		ArrowDown: 40,
		Insert: 45,
		Delete: 46,
		F5: 116,
	};

	// Editor commands Chromium needs alongside a shortcut, or the page only sees the bare key event.
	function shortcutCommands(letter, shift) {
		switch (letter) {
			case 'a':
				return ['selectAll'];
			case 'z':
				return [shift ? 'redo' : 'undo'];
			case 'y':
				return ['redo'];
			case 'x':
				return ['cut'];
			default:
				return [];
		}
	}

	/** Describe a keydown the page must receive as a key (shortcut or named key); null means "plain text". */
	function keyFor(e) {
		const mods = modsOf(e);
		const key = e.key || '';
		const isShortcut = (e.ctrlKey || e.metaKey) && !e.altKey;
		if (isShortcut && key.length === 1) {
			const letter = key.toLowerCase();
			return {
				key,
				code: e.code || '',
				key_code: letter.toUpperCase().charCodeAt(0),
				mods,
				commands: shortcutCommands(letter, e.shiftKey),
			};
		}
		const virtualCode = NAMED_KEYS[key];
		if (!virtualCode) return null;
		return { key, code: e.code || key, key_code: virtualCode, mods, commands: [] };
	}

	/** Address bar text when not focused: drop "https://" and a slash that ends a bare host. */
	function displayUrl(url) {
		const text = String(url || '');
		if (text === '' || text === 'about:blank') return '';
		return text.replace(/^https:\/\//, '').replace(/^([^/?#]+)\/$/, '$1');
	}

	function hostOf(url) {
		const found = /^[a-z]+:\/\/([^/?#:]+)/i.exec(String(url || ''));
		return found ? found[1] : '';
	}

	/**
	 * Should the start page (the centred address box) cover the picture? Only for a blank tab that Naota
	 * itself opened (`nav.own`), while nothing typed for it is loading (`going`). Blank popups opened by a
	 * site stay visible: the site may have written content into them.
	 */
	function showsHome(st) {
		const nav = st.nav || {};
		if (st.state !== 'live' || !st.active || !nav.own || nav.crashed || st.going) return false;
		const url = nav.url || '';
		return url === '' || url === 'about:blank';
	}

	/**
	 * Read a tab's nav message against an address typed on its start page.
	 *   page    - a real page answered; the typed text is used up
	 *   loading - the load is under way
	 *   back    - it ended blank (a download), or the tab came back blank and idle: show the start page again
	 *   wait    - nothing has started yet
	 */
	function homeAnswer(sawLoading, nav, switched) {
		const blank = !nav.url || nav.url === 'about:blank';
		if (!blank) return 'page';
		if (nav.loading) return 'loading';
		if (sawLoading || switched) return 'back';
		return 'wait';
	}

	/** A nav for a Naota-opened tab that was not around when New tab was pressed, while one is awaited. */
	function isNewTab(awaited, known, nav) {
		if (!(awaited > 0) || !nav.own) return false;
		return !known[nav.tab];
	}

	const api = {
		SENT,
		diffInput,
		fitRect,
		clampView,
		toPage,
		parseFrame,
		keyFor,
		modsOf,
		displayUrl,
		hostOf,
		showsHome,
		homeAnswer,
		isNewTab,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof window === 'undefined') return;

	/* ===================== constants and small utilities ===================== */

	const PHONE_QUERY = '(max-width: 860px)';
	const VIEW_MODE_KEY = 'naota.browser.mode';
	// login-vault.js parks a "sign in again here" request under this key before switching to this page.
	const HANDOFF_KEY = 'naota.browser.open';
	const SOCKET_ORIGIN = (location.protocol === 'https:' ? 'wss' : 'ws') + '://' + location.host;
	const MAX_ZOOM = 4;
	// While New tab is pending, the start box belongs to "the tab that is coming", marked by this id.
	const PENDING_NEW_TAB = '+';
	const NEW_TAB_REFUSALS = new Set(['tab_limit', 'low_memory', 'cdp', 'not_running']);
	const MOUSE_BUTTONS = ['left', 'middle', 'right'];

	const tr = (key, vars) => (window.t ? window.t(key, vars) : key);
	const glyph = (name, opts) => (window.ic ? window.ic(name, opts) : '');

	const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function escapeHtml(value) {
		const text = value === null || value === undefined ? '' : String(value);
		return text.replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);
	}

	const infoButton = () => (window.NaotaInfo ? window.NaotaInfo.btn(tr('info.more')) : '');
	function infoPanel(html) {
		if (window.NaotaInfo) return window.NaotaInfo.body(html);
		return '<div class="bw-note">' + html + '</div>';
	}

	function brainPath() {
		try {
			return (window.currentBrainPath && window.currentBrainPath()) || 'brain';
		} catch (err) {
			return 'brain';
		}
	}

	function currentLocale() {
		try {
			return window.NaotaI18n.locale();
		} catch (err) {
			return 'vi-VN';
		}
	}

	const MB = 1024 * 1024;
	function formatBytes(raw) {
		const bytes = +raw || 0;
		if (bytes >= MB) {
			return (bytes / MB).toLocaleString(currentLocale(), { maximumFractionDigits: 1 }) + ' MB';
		}
		return Math.max(1, Math.round(bytes / 1024)).toLocaleString(currentLocale()) + ' KB';
	}

	const twoDigits = (n) => String(n).padStart(2, '0');

	const DAY_MS = 86400000;
	function dayHeading(seconds) {
		const stamp = new Date(seconds * 1000).getTime();
		const today = new Date();
		const midnight = new Date(today.getFullYear(), today.getMonth(), today.getDate()).getTime();
		if (stamp >= midnight) return tr('brw.today');
		if (stamp >= midnight - DAY_MS) return tr('brw.yesterday');
		return new Date(stamp).toLocaleDateString(currentLocale(), {
			day: '2-digit',
			month: '2-digit',
		});
	}

	const SHEET_EXTENSIONS = ['xls', 'xlsx', 'csv', 'ods', 'tsv'];
	const TEXT_EXTENSIONS = ['pdf', 'doc', 'docx', 'txt', 'md', 'rtf', 'odt'];
	function fileGlyph(name) {
		const ext = (String(name).split('.').pop() || '').toLowerCase();
		if (SHEET_EXTENSIONS.includes(ext)) return 'file-spreadsheet';
		if (TEXT_EXTENSIONS.includes(ext)) return 'file-text';
		return 'file';
	}

	const colorTheme = () =>
		document.documentElement.getAttribute('data-theme') === 'light' ? 'light' : 'dark';

	function storedViewMode(phone) {
		let stored = '';
		try {
			stored = localStorage.getItem(VIEW_MODE_KEY) || '';
		} catch (err) {
			/* storage blocked: fall back to the device default */
		}
		if (stored === 'desktop' || stored === 'mobile') return stored;
		return phone ? 'mobile' : 'desktop';
	}

	function getJson(url) {
		return fetch(url).then((res) => res.json());
	}

	function postJson(url, payload) {
		return fetch(url, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		}).then((res) => res.json());
	}

	/* ===================== page state ===================== */

	// State of the open page, or null once it has been left.
	let ui = null;

	function newPageState(host) {
		return {
			host,
			socket: null,
			connId: 0, // bumped for every new socket; events from older sockets are ignored
			retryCount: 0,
			reconnectTimer: 0,
			disposed: false,
			phase: 'connecting', // connecting | live | reconnecting | error | taken | off
			error: null,
			offReason: '',
			tabs: [],
			activeTab: '',
			nav: {},
			login: { site: '', login: null },
			tabLimit: 6,
			idleMinutes: 10,
			memoryMb: null,
			phone: window.matchMedia(PHONE_QUERY).matches,
			viewMode: 'desktop',
			pageWidth: 0,
			pageHeight: 0,
			hasFrame: false, // a picture of the current tab and size has been painted
			everPainted: false, // any picture at all since the page opened
			zoom: 1,
			panX: 0,
			panY: 0,
			pageDialog: null,
			dialogFocused: false,
			popup: '',
			popupData: null,
			downloads: null,
			newDownload: false,
			editableFocused: false,
			overlayHtml: null,
			hintSeen: false,
			hintTimer: 0,
			toastTimer: 0,
			sinkSnapshot: SENT,
			composing: false,
			pressing: false,
			lastPoint: null,
			// Start page bookkeeping
			pendingNav: {}, // tab id -> { saw }: an address was sent from that tab; saw = its load began
			startText: {}, // tab id -> text typed in its start box
			startOwner: '', // tab whose text the start box currently shows
			newTabsAwaited: 0, // New tab presses the server has not answered yet
			tabsBeforeNew: {}, // tab ids that existed when the first of those presses happened
			lastNewTab: '', // newest tab that answered one of those presses
			startWantsFocus: false, // the newest New tab arrived: its start box should take the keyboard
			startGoQueued: false, // Go was pressed before the New tab arrived
			disposers: [],
		};
	}

	const isLive = () => ui && ui.phase === 'live';

	function listen(target, type, handler, options) {
		target.addEventListener(type, handler, options);
		ui.disposers.push(() => target.removeEventListener(type, handler, options));
	}

	/* ===================== mount and unmount ===================== */

	function startPageMarkup() {
		const hint = escapeHtml(tr('brw.home_ph'));
		const goLabel = escapeHtml(tr('brw.home_go'));
		return (
			'<div class="bw-home" hidden>' +
			'<form class="bw-home-in" role="search">' +
			'<div class="bw-big">' +
			glyph('globe') +
			'</div>' +
			'<div class="bw-home-box">' +
			glyph('search') +
			'<input type="text" enterkeyhint="go" autocapitalize="off" autocomplete="off" spellcheck="false" ' +
			`aria-label="${hint}" placeholder="${hint}">` +
			`<button type="submit" class="bw-home-go" title="${goLabel}" aria-label="${goLabel}">` +
			glyph('arrow-right') +
			'</button></div></form></div>'
		);
	}

	function shellMarkup() {
		return [
			'<div class="brw">',
			'<div class="bw-tb"></div><div class="bw-tabs"></div>',
			'<div class="bw-frame">',
			'<canvas class="bw-canvas" tabindex="-1"></canvas>',
			'<textarea class="bw-sink" autocapitalize="off" autocomplete="off" autocorrect="off" ',
			'spellcheck="false" aria-hidden="true" tabindex="-1"></textarea>',
			startPageMarkup(),
			'<div class="bw-fx"></div>',
			'</div>',
			'<div class="bw-over"></div>',
			'</div>',
		].join('');
	}

	function render(el) {
		leave();
		decodeBusy = false;
		queuedFrame = null;
		ui = newPageState(el);
		ui.viewMode = storedViewMode(ui.phone);
		el.innerHTML = shellMarkup();
		const pick = (selector) => el.querySelector(selector);
		ui.root = pick('.brw');
		ui.toolbar = pick('.bw-tb');
		ui.tabStrip = pick('.bw-tabs');
		ui.frame = pick('.bw-frame');
		ui.canvas = pick('.bw-canvas');
		ui.ctx = ui.canvas.getContext('2d');
		ui.sink = pick('.bw-sink');
		ui.overlay = pick('.bw-fx');
		ui.layer = pick('.bw-over');
		ui.startPage = pick('.bw-home');
		ui.startInput = ui.startPage.querySelector('input');
		ui.sink.value = SENT;
		buildToolbar();
		bindPicture();
		bindControls();
		redrawAll();
		openSocket();
	}

	function leave() {
		if (!ui) return;
		const old = ui;
		ui = null;
		old.disposed = true;
		[old.reconnectTimer, old.toastTimer, old.hintTimer].forEach((id) => clearTimeout(id));
		for (const dispose of old.disposers) {
			try {
				dispose();
			} catch (err) {
				/* listener already gone */
			}
		}
		if (old.socket) {
			try {
				old.socket.close(1000);
			} catch (err) {
				/* already closing */
			}
		}
	}

	/* ===================== toolbar ===================== */

	function iconButton(act, iconName, labelKey) {
		const label = escapeHtml(tr(labelKey));
		return (
			`<button type="button" class="bw-ib" data-act="${act}" title="${label}" aria-label="${label}">` +
			glyph(iconName) +
			'</button>'
		);
	}

	function addressMarkup(phone) {
		const placeholder = escapeHtml(tr(phone ? 'brw.addr_ph_short' : 'brw.addr_ph'));
		let html =
			'<div class="bw-addr"><span class="bw-addr-ic">' +
			glyph('search') +
			'</span>' +
			'<input type="text" enterkeyhint="go" autocapitalize="off" autocomplete="off" spellcheck="false" ' +
			`aria-label="${escapeHtml(tr('brw.addr_ph'))}" placeholder="${placeholder}">`;
		if (phone) {
			html +=
				`<button type="button" class="bw-key" data-act="save" title="${escapeHtml(tr('brw.save_login'))}">` +
				glyph('key-round') +
				'</button>';
		}
		return html + '</div>';
	}

	function buildToolbar() {
		const phone = ui.phone;
		ui.root.classList.toggle('bw-phone', phone);
		const address = addressMarkup(phone);
		let parts;
		if (phone) {
			parts = [
				iconButton('back', 'arrow-left', 'brw.back'),
				address,
				`<button type="button" class="bw-tabcount" data-act="tabs" title="${escapeHtml(tr('brw.tabs'))}">` +
					'<span>0</span></button>',
				iconButton('kbd', 'keyboard', 'brw.keyboard'),
				iconButton('menu', 'ellipsis', 'brw.more'),
			];
		} else {
			parts = [
				iconButton('back', 'arrow-left', 'brw.back'),
				iconButton('forward', 'arrow-right', 'brw.forward'),
				iconButton('reload', 'rotate-cw', 'brw.reload'),
				address,
				'<button type="button" class="bw-chip" data-act="save"><span class="bw-chip-ic">' +
					glyph('key-round') +
					'</span><span>' +
					escapeHtml(tr('brw.save_login')) +
					'</span></button>',
				iconButton('dl', 'download', 'brw.downloads'),
				iconButton('menu', 'ellipsis', 'brw.more'),
			];
		}
		ui.toolbar.innerHTML = parts.join('');
		ui.address = ui.toolbar.querySelector('.bw-addr input');
		ui.tabStrip.hidden = phone;
	}

	// Replacing a button's content between mousedown and mouseup swallows the click, and focus changes
	// redraw the toolbar at exactly that moment. So content is only written when it actually differs.
	function patchHtml(node, html) {
		if (!node || node.__bwMarkup === html) return;
		node.__bwMarkup = html;
		node.innerHTML = html;
	}

	const dotMarkup = (style) => '<i class="bw-dot"' + (style ? ` style="${style}"` : '') + '></i>';

	function refreshToolbar() {
		if (!ui) return;
		const nav = ui.nav || {};
		const live = isLive();
		const canAct = live && !!ui.activeTab;
		const button = (act) => ui.toolbar.querySelector(`[data-act="${act}"]`);
		const disable = (act, off) => {
			const node = button(act);
			if (node) node.disabled = !!off;
		};

		disable('back', !canAct || !nav.can_back);
		disable('forward', !canAct || !nav.can_forward);

		const reload = button('reload');
		if (reload) {
			const stopping = !!nav.loading && !nav.crashed;
			reload.disabled = !canAct;
			patchHtml(reload, glyph(stopping ? 'x' : 'rotate-cw'));
			reload.title = tr(stopping ? 'brw.stop' : 'brw.reload');
			reload.dataset.stop = stopping ? '1' : '';
		}

		if (ui.address && document.activeElement !== ui.address) ui.address.value = displayUrl(nav.url);
		ui.address.disabled = !live;
		let addressIcon = 'search';
		if (nav.url && /^https:/.test(nav.url)) addressIcon = 'lock';
		else if (nav.url && nav.url !== 'about:blank') addressIcon = 'globe';
		patchHtml(ui.toolbar.querySelector('.bw-addr-ic'), glyph(addressIcon));

		const saved = ui.login && ui.login.login;
		const site = ui.login && ui.login.site;
		const chip = ui.toolbar.querySelector('.bw-chip');
		if (chip) {
			chip.hidden = !live || !site;
			chip.classList.toggle('bw-on', !!saved);
			chip.classList.toggle('bw-open', ui.popup === 'save');
			const text = saved ? saved.name : tr('brw.save_login');
			if (chip.lastChild.textContent !== text) chip.lastChild.textContent = text;
			chip.title = saved ? tr('brw.saved_as', { name: saved.name }) : tr('brw.save_login');
		}
		const keyButton = ui.toolbar.querySelector('.bw-key');
		if (keyButton) {
			keyButton.hidden = !live || !site;
			keyButton.classList.toggle('bw-on', !!saved);
			patchHtml(keyButton, glyph('key-round') + (saved ? dotMarkup() : ''));
		}

		const downloads = button('dl');
		if (downloads) {
			downloads.classList.toggle('bw-open', ui.popup === 'dl' || ui.popup === 'clean');
			patchHtml(downloads, glyph('download') + (ui.newDownload ? dotMarkup() : ''));
		}
		const menu = button('menu');
		if (menu) {
			menu.classList.toggle('bw-open', ui.popup === 'menu');
			patchHtml(menu, glyph('ellipsis') + (ui.phone && ui.newDownload ? dotMarkup() : ''));
		}
		const tabCount = ui.toolbar.querySelector('.bw-tabcount span');
		if (tabCount) tabCount.textContent = String(ui.tabs.length);

		const keyboard = button('kbd');
		if (keyboard) {
			const typing = document.activeElement === ui.sink;
			keyboard.disabled = !canAct;
			keyboard.classList.toggle('bw-open', typing);
			const hint = ui.editableFocused && !typing ? dotMarkup('background:var(--green)') : '';
			patchHtml(keyboard, glyph('keyboard') + hint);
		}
	}

	/* ===================== tab strip ===================== */

	// Chromium names a blank tab "about:blank"; the page calls it New tab, matching its start page.
	function tabLabel(tab) {
		if (tab.title && tab.title !== 'about:blank') return tab.title;
		return hostOf(tab.url) || tr('brw.new_tab');
	}

	function tabGlyph(tab) {
		if (tab.loading) return glyph('loader-circle', { cls: 'bw-spin' });
		return glyph(tab.crashed ? 'triangle-alert' : 'globe');
	}

	function renderTabStrip() {
		if (!ui || ui.phone) return;
		if (!isLive()) {
			patchHtml(ui.tabStrip, '');
			ui.tabStrip.hidden = true;
			return;
		}
		ui.tabStrip.hidden = false;
		const closeLabel = escapeHtml(tr('brw.close_tab'));
		const tabsHtml = ui.tabs
			.map((tab) => {
				const id = escapeHtml(tab.id);
				let cls = 'bw-tab';
				if (tab.id === ui.activeTab) cls += ' bw-on';
				if (tab.sleeping) cls += ' bw-sleep';
				return (
					`<div class="${cls}" data-tab="${id}" title="${escapeHtml(tab.title || tab.url)}">` +
					tabGlyph(tab) +
					`<span class="bw-tt">${escapeHtml(tabLabel(tab))}</span>` +
					`<button type="button" class="bw-x" data-close="${id}" title="${closeLabel}">` +
					glyph('x') +
					'</button></div>'
				);
			})
			.join('');
		const full = ui.tabs.length >= ui.tabLimit ? ' disabled' : '';
		const addButton =
			`<button type="button" class="bw-ib bw-add" data-act="newtab" title="${escapeHtml(tr('brw.new_tab'))}"` +
			full +
			'>' +
			glyph('plus') +
			'</button>';
		patchHtml(ui.tabStrip, tabsHtml + addButton);
	}

	function redrawAll() {
		refreshToolbar();
		renderTabStrip();
		renderOverlay();
		renderPopup();
	}

	/* ===================== start page ===================== */
	// The start page is a real dashboard input, not a page in the remote browser, so phone keyboards,
	// autocorrect settings and the Go key behave like any address bar, and the text never passes through
	// the picture.

	function startPageVisible() {
		if (!ui) return false;
		return showsHome({
			state: ui.phase,
			active: ui.activeTab,
			nav: ui.nav,
			going: !!ui.pendingNav[ui.activeTab],
		});
	}

	function syncStartPage() {
		if (!ui || !ui.startPage) return;
		// The tab list may announce a new active tab before its nav arrives; hold the current state until then.
		if (ui.phase === 'live' && (ui.nav || {}).tab !== ui.activeTab) return;
		const visible = startPageVisible();
		const wantsFocus = visible && ui.startWantsFocus;
		// A single box serves every tab, but each tab keeps its own text. While a New tab is pending the
		// box keeps whatever is being typed, for that coming tab (see adoptNewTab).
		if (visible && ui.startOwner !== ui.activeTab && ui.startOwner !== PENDING_NEW_TAB) {
			ui.startOwner = ui.activeTab;
			ui.startInput.value = ui.startText[ui.activeTab] || '';
		}
		if (wantsFocus) ui.startWantsFocus = false;
		if (ui.startPage.hidden === !visible && !wantsFocus) return;
		ui.startPage.hidden = !visible;
		const focused = document.activeElement;
		if (!visible) {
			if (focused === ui.startInput) ui.startInput.blur();
			return;
		}
		// A computer gives the box the keyboard right away, like a fresh tab. A phone waits for a tap (or
		// New tab), or its keyboard would pop up on every visit.
		const focusIsIdle =
			!focused ||
			focused === document.body ||
			focused === ui.sink ||
			focused === ui.canvas ||
			(focused.tagName === 'BUTTON' && ui.root.contains(focused));
		if (wantsFocus || (!ui.phone && !ui.popup && focusIsIdle)) focusStartBox();
	}

	/**
	 * New tab was pressed. Each press clears the box (keeping the keyboard if the start page is up).
	 * Whatever is typed until the last pending press is answered belongs to that newest tab only.
	 */
	function beginNewTab() {
		if (!ui.newTabsAwaited) {
			ui.tabsBeforeNew = {};
			ui.lastNewTab = '';
			for (const tab of ui.tabs) ui.tabsBeforeNew[tab.id] = 1;
			if (ui.activeTab) ui.tabsBeforeNew[ui.activeTab] = 1;
		}
		ui.newTabsAwaited++;
		ui.startOwner = PENDING_NEW_TAB;
		ui.startInput.value = '';
		ui.startGoQueued = false;
		focusStartBox();
	}

	function adoptNewTab(tabId) {
		ui.startOwner = tabId;
		ui.startText[tabId] = ui.startInput.value;
		ui.startWantsFocus = true;
		if (ui.startGoQueued) {
			// Go was pressed before the tab existed: send it now that it does.
			ui.startGoQueued = false;
			setTimeout(submitStartBox, 0);
		}
	}

	/** The pending New tab presses ended with no tab to give the text to (refused, or a reconnect). */
	function abandonNewTab() {
		ui.newTabsAwaited = 0;
		ui.startGoQueued = false;
		if (ui.startOwner === PENDING_NEW_TAB) ui.startOwner = ''; // the visible tab gets its own text back
	}

	function focusStartBox() {
		if (!ui || !ui.startInput || ui.startPage.hidden) return false;
		if (document.activeElement === ui.startInput) return true; // keep caret and text where they are
		try {
			ui.startInput.focus({ preventScroll: true });
		} catch (err) {
			ui.startInput.focus();
		}
		ui.startInput.select(); // like an address bar: typing replaces the old text
		return true;
	}

	/** Drop start page data of tabs that no longer exist (closed, or woken from sleep under a new id). */
	function forgetClosedTabs() {
		const alive = new Set(ui.tabs.map((tab) => tab.id));
		for (const store of [ui.pendingNav, ui.startText]) {
			for (const id of Object.keys(store)) {
				if (!alive.has(id)) delete store[id];
			}
		}
	}

	function submitStartBox() {
		if (!ui || !ui.startInput) return;
		const typed = ui.startInput.value.trim();
		// Until the new tab exists the server would load this in the old tab, so it is held back.
		if (ui.startOwner === PENDING_NEW_TAB) {
			ui.startGoQueued = !!typed;
			return;
		}
		if (!typed || !navigateTo(typed)) return;
		ui.startInput.blur();
		if (!ui.phone) focusTyping();
	}

	/** Send an address typed in either box; this tab's start page hides until the browser answers. */
	function navigateTo(typed) {
		if (!ui || !isLive()) return false;
		if (!sendMsg({ type: 'navigate', url: typed })) return false;
		ui.pendingNav[ui.activeTab] = { saw: false };
		renderOverlay();
		return true;
	}

	/* ===================== overlay over the picture ===================== */

	// `paragraphs` is a list: empty for a card with no text line, one item for a card with one.
	function emptyCard(iconHtml, title, paragraphs, action) {
		let html =
			'<div class="bw-empty"><div class="bw-big">' +
			iconHtml +
			'</div><b>' +
			escapeHtml(title) +
			'</b>';
		for (const text of paragraphs) html += '<p>' + escapeHtml(text) + '</p>';
		if (action) {
			html +=
				`<div class="bw-row2"><button type="button" class="bw-btn bw-pri" data-act="${action.act}">` +
				glyph(action.icon) +
				escapeHtml(action.label) +
				'</button></div>';
		}
		return html + '</div>';
	}

	const spinner = () => glyph('loader-circle', { cls: 'bw-spin' });

	// The centred status card: starting, reconnecting, error, switched off or crashed tab.
	function statusCard(nav, startShown) {
		const live = isLive();
		if (ui.phase === 'connecting' || (live && !ui.everPainted && !nav.crashed && !startShown)) {
			const key = ui.phase === 'connecting' ? 'brw.starting' : 'common.loading';
			return emptyCard(spinner(), tr(key), [], null);
		}
		if (ui.phase === 'reconnecting') return emptyCard(spinner(), tr('brw.reconnecting'), [], null);
		if (ui.phase === 'error') {
			const err = ui.error || {};
			if (err.code === 'missing') {
				return emptyCard(glyph('globe'), tr('brw.missing_t'), [err.message], {
					act: 'tools',
					icon: 'download',
					label: tr('brw.missing_btn'),
				});
			}
			const fatal = err.code === 'auth' || err.code === 'disabled';
			const retry = fatal ? null : { act: 'retry', icon: 'rotate-cw', label: tr('brw.retry') };
			return emptyCard(glyph('triangle-alert'), tr('brw.error_t'), [err.message || ''], retry);
		}
		if (ui.phase === 'off') {
			let reason = tr('brw.off_manual');
			if (ui.offReason === 'idle') reason = tr('brw.off_idle', { min: ui.idleMinutes });
			else if (ui.offReason === 'crashed') reason = tr('brw.off_crash');
			return emptyCard(glyph('power'), tr('brw.off_t'), [reason], {
				act: 'start',
				icon: 'power',
				label: tr('brw.turn_on'),
			});
		}
		if (live && nav.crashed) {
			return emptyCard(glyph('triangle-alert'), tr('brw.crashed_t'), [], {
				act: 'reload',
				icon: 'rotate-cw',
				label: tr('brw.reload'),
			});
		}
		return '';
	}

	function takenVeil() {
		return (
			'<div class="bw-veil"><div class="bw-card"><div class="bw-big">' +
			glyph('monitor-smartphone') +
			'</div><b>' +
			escapeHtml(tr('brw.other_t')) +
			'</b><p>' +
			escapeHtml(tr('brw.other_p')) +
			'</p><button type="button" class="bw-btn bw-pri" data-act="takeback">' +
			escapeHtml(tr('brw.use_here')) +
			'</button></div></div>'
		);
	}

	function zoomOrHint(startShown) {
		if (!isLive()) return '';
		if (ui.zoom > 1.01) {
			return (
				'<button type="button" class="bw-zoom" data-act="unzoom">' +
				glyph('search') +
				Math.round(ui.zoom * 100) +
				'% · ' +
				escapeHtml(tr('brw.zoom_reset')) +
				'</button>'
			);
		}
		const hintFits =
			ui.phone && ui.viewMode === 'desktop' && ui.hasFrame && !ui.hintSeen && !startShown;
		if (!hintFits) return '';
		if (!ui.hintTimer) {
			ui.hintTimer = setTimeout(() => {
				if (!ui) return;
				ui.hintSeen = true;
				renderOverlay();
			}, 5000);
		}
		return '<div class="bw-hint">' + escapeHtml(tr('brw.pinch_hint')) + '</div>';
	}

	/** Everything layered on the picture: load bar, status cards, the taken-over veil, zoom badge, dialogs. */
	function renderOverlay() {
		if (!ui) return;
		syncStartPage();
		const nav = ui.nav || {};
		const startShown = !ui.startPage.hidden;
		let html = '';
		if (isLive() && nav.loading && !startShown) html += '<div class="bw-loadbar"></div>';
		html += statusCard(nav, startShown);
		if (ui.phase === 'taken') html += takenVeil();
		html += zoomOrHint(startShown);
		if (ui.pageDialog) html += pageDialogMarkup(ui.pageDialog);
		if (html === ui.overlayHtml) return;
		ui.overlayHtml = html;

		// Rebuilding would drop a visible toast and whatever was typed in a prompt dialog: carry them over.
		const box = ui.overlay;
		const liveToast = box.querySelector('.bw-toast');
		const oldField = box.querySelector('.bw-pagedlg input');
		const keptValue = oldField && ui.pageDialog ? oldField.value : null;
		const keptFocus = oldField && document.activeElement === oldField;
		box.innerHTML = html;
		if (liveToast) box.appendChild(liveToast);
		const field = box.querySelector('.bw-pagedlg input');
		if (!field) return;
		if (keptValue !== null) {
			field.value = keptValue;
			if (keptFocus) field.focus();
		}
		if (!ui.dialogFocused) {
			ui.dialogFocused = true;
			field.focus();
			field.select();
		}
	}

	function pageDialogMarkup(dlg) {
		const owner = ui.tabs.find((tab) => tab.id === dlg.tab) || {};
		const host = hostOf(owner.url) || hostOf(ui.nav.url);
		const leaving = dlg.kind === 'beforeunload';
		const actionButton = (answer, primary, key) =>
			`<button type="button" class="bw-btn${primary ? ' bw-pri' : ''}" data-dlg="${answer}">` +
			escapeHtml(tr(key)) +
			'</button>';
		const footer =
			dlg.kind === 'alert'
				? actionButton(1, true, 'brw.ok')
				: actionButton(0, false, leaving ? 'brw.stay' : 'brw.cancel') +
					actionButton(1, true, leaving ? 'brw.leave_page' : 'brw.ok');
		const field =
			dlg.kind === 'prompt'
				? `<input class="bw-field" type="text" value="${escapeHtml(dlg.default_text || '')}">`
				: '';
		return (
			'<div class="bw-scrim"></div><div class="bw-pagedlg" role="dialog"><div class="bw-from">' +
			glyph('globe') +
			escapeHtml(tr('brw.dlg_from', { host: host || '?' })) +
			'</div><div class="bw-msg">' +
			escapeHtml(leaving ? tr('brw.leave_q') : dlg.message) +
			'</div>' +
			field +
			'<div class="bw-actions">' +
			footer +
			'</div></div>'
		);
	}

	function showToast(message, options) {
		if (!ui) return;
		const opts = options || {};
		clearTimeout(ui.toastTimer);
		const previous = ui.overlay.querySelector('.bw-toast');
		if (previous) previous.remove();
		const note = document.createElement('div');
		note.className = opts.warn ? 'bw-toast bw-warn' : 'bw-toast';
		let html =
			glyph(opts.warn ? 'triangle-alert' : 'circle-check') +
			'<span>' +
			escapeHtml(message) +
			'</span>';
		if (opts.action) {
			html +=
				'<button type="button" class="bw-btn bw-sm" data-toast="1">' +
				escapeHtml(opts.action) +
				'</button>';
		}
		note.innerHTML = html;
		if (opts.action) {
			note.querySelector('[data-toast]').onclick = () => {
				note.remove();
				opts.run();
			};
		}
		ui.overlay.appendChild(note);
		ui.toastTimer = setTimeout(() => note.remove(), opts.action ? 7000 : 4000);
	}

	const warn = (message) => showToast(message, { warn: true });

	/* ===================== popovers, sheets and modals ===================== */

	function togglePopup(name, data) {
		if (!ui) return;
		if (ui.popup === name && !data) return closePopup();
		ui.popup = name;
		ui.popupData = data || {};
		if (name === 'dl') ui.newDownload = false;
		renderPopup();
		refreshToolbar();
		if (name === 'menu') fetchMemory();
		else if (name === 'dl') fetchDownloads();
		else if (name === 'save') fetchSavePreview();
	}

	function closePopup() {
		if (!ui) return;
		ui.popup = '';
		ui.popupData = null;
		renderPopup();
		refreshToolbar();
	}

	const POPUP_BODIES = {
		menu: () => menuMarkup(),
		save: () => saveMarkup(),
		dl: () => downloadsMarkup(),
		clean: () => cleanupMarkup(),
		tabs: () => tabListMarkup(),
		copy: () => copyMarkup(),
	};

	function renderPopup() {
		if (!ui) return;
		const layer = ui.layer;
		if (!ui.popup) {
			layer.innerHTML = '';
			return;
		}
		const body = Object.prototype.hasOwnProperty.call(POPUP_BODIES, ui.popup)
			? POPUP_BODIES[ui.popup]()
			: '';
		const centred = ui.popup === 'clean' || ui.popup === 'copy';
		if (centred) {
			layer.innerHTML =
				'<div class="bw-scrim" data-act="closepop"></div><div class="bw-modal">' + body + '</div>';
		} else if (ui.phone) {
			layer.innerHTML =
				'<div class="bw-scrim" data-act="closepop"></div><div class="bw-sheet"><div class="bw-grab"></div>' +
				body +
				'</div>';
		} else {
			layer.innerHTML =
				'<div class="bw-scrim bw-clear" data-act="closepop"></div><div class="bw-pop">' +
				body +
				'</div>';
			positionPopup();
		}
		const nameField = layer.querySelector('[data-name]');
		if (nameField && ui.popupData && ui.popupData.focusName) {
			ui.popupData.focusName = false;
			nameField.focus();
			nameField.select();
		}
	}

	// A desktop popover hangs under the toolbar button that opened it, aligned to its right edge.
	function positionPopup() {
		const pop = ui.layer.querySelector('.bw-pop');
		if (!pop) return;
		const anchorAct = ui.popup === 'save' || ui.popup === 'menu' ? ui.popup : 'dl';
		const anchor = ui.toolbar.querySelector(`[data-act="${anchorAct}"]`);
		const outer = ui.root.getBoundingClientRect();
		const box = anchor
			? anchor.getBoundingClientRect()
			: { right: outer.right - 12, bottom: outer.top + 56 };
		pop.style.top = Math.round(box.bottom - outer.top + 6) + 'px';
		pop.style.right = Math.max(12, Math.round(outer.right - box.right)) + 'px';
	}

	function closeButton() {
		return (
			`<button type="button" class="bw-ib" data-act="closepop" title="${escapeHtml(tr('brw.close'))}">` +
			glyph('x') +
			'</button>'
		);
	}

	function popupHeader(titleKey, beforeSpacer, afterSpacer) {
		return (
			'<div class="bw-h"><b>' +
			escapeHtml(tr(titleKey)) +
			'</b>' +
			(beforeSpacer || '') +
			'<span class="bw-sp"></span>' +
			(afterSpacer || '') +
			closeButton() +
			'</div>'
		);
	}

	const noteLine = (text) => '<div class="bw-note">' + escapeHtml(text) + '</div>';
	const riskLine = (text) =>
		'<div class="bw-risk">' +
		glyph('triangle-alert') +
		'<span>' +
		escapeHtml(text) +
		'</span></div>';
	const loadingLine = () => noteLine(tr('common.loading'));

	function foldButton(act, open, label, tail) {
		return (
			`<button type="button" class="bw-fold${open ? ' bw-open' : ''}" data-act="${act}">` +
			glyph('chevron-right') +
			escapeHtml(label) +
			(tail || '') +
			'</button>'
		);
	}

	/* ----- the "..." menu ----- */

	function menuRow(act, iconName, label, disabled, tail, extraClass) {
		return (
			`<button type="button" class="bw-mrow${extraClass || ''}" data-act="${act}"` +
			(disabled ? ' disabled' : '') +
			'>' +
			glyph(iconName) +
			'<span class="bw-grow">' +
			escapeHtml(label) +
			'</span>' +
			(tail || '') +
			'</button>'
		);
	}

	function viewModeSwitch() {
		const choice = (mode, iconName, key) =>
			`<button type="button" data-mode="${mode}" class="${ui.viewMode === mode ? 'bw-on' : ''}">` +
			glyph(iconName) +
			escapeHtml(tr(key)) +
			'</button>';
		return (
			'<div class="bw-segrow"><span class="bw-grow">' +
			escapeHtml(tr('brw.view')) +
			'</span><span class="bw-seg">' +
			choice('desktop', 'monitor', 'brw.view_desktop') +
			choice('mobile', 'smartphone', 'brw.view_mobile') +
			'</span></div>'
		);
	}

	function menuMarkup() {
		const nav = ui.nav || {};
		const canAct = isLive() && !!ui.activeTab;
		const divider = '<div class="bw-sepl"></div>';
		let html = '';
		if (ui.phone) {
			// On a phone these toolbar buttons have no room, so they live at the top of the menu.
			const dot = ui.newDownload ? '<i class="bw-dot" style="position:static"></i>' : '';
			html +=
				menuRow('forward', 'arrow-right', tr('brw.forward'), !canAct || !nav.can_forward) +
				menuRow('reload', 'rotate-cw', tr('brw.reload'), !canAct) +
				menuRow('dl', 'download', tr('brw.downloads'), false, dot) +
				divider;
		}
		const tabsInfo = { n: ui.tabs.length, max: ui.tabLimit };
		const memoryText = ui.memoryMb
			? tr('brw.mem', Object.assign({ mb: ui.memoryMb }, tabsInfo))
			: tr('brw.mem_tabs', tabsInfo);
		html +=
			viewModeSwitch() +
			menuRow('copy', 'copy', tr('brw.copy_sel'), !canAct) +
			menuRow('cookies', 'cookie', tr('brw.open_cookies'), false) +
			divider +
			'<div class="bw-memline"><span>' +
			escapeHtml(memoryText) +
			'</span>' +
			infoButton() +
			'</div>' +
			infoPanel(escapeHtml(tr('brw.mem_info', { min: ui.idleMinutes, max: ui.tabLimit }))) +
			menuRow('poweroff', 'power', tr('brw.power_off'), !isLive(), '', ' bw-danger');
		return html;
	}

	/* ----- the phone's tab sheet ----- */

	function tabListMarkup() {
		const closeLabel = escapeHtml(tr('brw.close_tab'));
		const rows = ui.tabs
			.map((tab) => {
				const id = escapeHtml(tab.id);
				return (
					`<div class="bw-trow${tab.id === ui.activeTab ? ' bw-on' : ''}" data-tab="${id}">` +
					'<span class="bw-fi">' +
					tabGlyph(tab) +
					'</span><div class="bw-grow"><div class="bw-nm">' +
					escapeHtml(tabLabel(tab)) +
					'</div><div class="bw-url">' +
					escapeHtml(displayUrl(tab.url)) +
					'</div></div>' +
					`<button type="button" class="bw-act" data-close="${id}" title="${closeLabel}">` +
					glyph('x') +
					'</button></div>'
				);
			})
			.join('');
		const full = ui.tabs.length >= ui.tabLimit ? ' disabled' : '';
		return (
			'<div class="bw-h"><b>' +
			escapeHtml(tr('brw.tabs')) +
			'</b><span class="bw-muted">' +
			ui.tabs.length +
			'/' +
			ui.tabLimit +
			'</span><span class="bw-sp"></span>' +
			'<button type="button" class="bw-btn bw-sm" data-act="newtab"' +
			full +
			'>' +
			glyph('plus') +
			escapeHtml(tr('brw.new_tab')) +
			'</button></div>' +
			rows
		);
	}

	/* ----- manual copy box, when the clipboard API refuses ----- */

	function copyMarkup() {
		return (
			popupHeader('brw.copy_title') +
			'<div class="bw-flabel">' +
			escapeHtml(tr('brw.copy_manual')) +
			'</div><textarea class="bw-copybox" readonly>' +
			escapeHtml(ui.popupData.text || '') +
			'</textarea><div class="bw-actions"><button type="button" class="bw-btn" data-act="closepop">' +
			escapeHtml(tr('brw.close')) +
			'</button></div>'
		);
	}

	/* ----- save the sign-in into the Cookies vault (spec 5.8) ----- */

	function fetchSavePreview() {
		const stillOpen = () => ui && ui.popup === 'save';
		getJson('/browser/save-login/preview?tab=' + encodeURIComponent(ui.activeTab))
			.then((preview) => {
				if (!stillOpen()) return;
				if (!preview.ok) {
					ui.popupData = { error: preview.error || 'error' };
					renderPopup();
					return;
				}
				const firstMatch = preview.matches[0];
				const chosen = preview.selected || (firstMatch && firstMatch.id) || '';
				const picked = {};
				for (const entry of preview.sites) picked[entry.site] = !!entry.checked;
				ui.popupData = { pv: preview, sel: chosen, name: preview.site, picked, fold: false };
				renderPopup();
			})
			.catch(() => {
				if (!stillOpen()) return;
				ui.popupData = { error: tr('brw.net_error') };
				renderPopup();
			});
	}

	function loginChoice(id, active, title, subtitle) {
		return (
			`<button type="button" class="bw-radio${active ? ' bw-on' : ''}" data-pick-login="${id}">` +
			'<span class="bw-rd"></span><div><b>' +
			escapeHtml(title) +
			'</b><small>' +
			escapeHtml(subtitle) +
			'</small></div></button>'
		);
	}

	function extraSiteRow(entry, chosen) {
		return (
			`<div class="bw-srow${chosen ? ' bw-picked' : ''}"><div class="bw-grow">` +
			escapeHtml(entry.site) +
			'<br><small>' +
			escapeHtml(tr('brw.n_cookies', { n: entry.count })) +
			'</small></div>' +
			`<button type="button" class="bw-act" data-site="${escapeHtml(entry.site)}" ` +
			`title="${escapeHtml(tr(chosen ? 'brw.remove' : 'brw.add'))}">` +
			glyph(chosen ? 'x' : 'plus') +
			'</button></div>'
		);
	}

	function saveMarkup() {
		const data = ui.popupData || {};
		const preview = data.pv;
		let html =
			popupHeader('brw.save_login', infoButton()) + infoPanel(escapeHtml(tr('brw.save_info')));
		if (data.error) return html + riskLine(data.error);
		if (!preview) return html + loadingLine();

		html +=
			'<div class="bw-siteline">' +
			glyph('globe') +
			'<div><b>' +
			escapeHtml(preview.site) +
			'</b><small>' +
			escapeHtml(displayUrl(preview.url)) +
			'</small></div></div>';
		if (preview.matches.length) {
			for (const match of preview.matches) {
				html += loginChoice(
					escapeHtml(match.id),
					data.sel === match.id,
					tr('brw.save_update', { name: match.name }),
					match.sites.join(', '),
				);
			}
			html += loginChoice('', !data.sel, tr('brw.save_new'), tr('brw.save_new_sub'));
		}
		if (!data.sel) {
			html +=
				'<div class="bw-flabel">' +
				escapeHtml(tr('brw.save_name')) +
				'</div>' +
				`<input class="bw-field" data-name maxlength="80" value="${escapeHtml(data.name || '')}">`;
		}
		const otherSites = preview.sites.filter((entry) => entry.site !== preview.site);
		if (otherSites.length) {
			const count = '<span class="bw-cnt">' + otherSites.length + '</span>';
			html += foldButton('fold', data.fold, tr('brw.save_more_sites'), count);
			if (data.fold) {
				html += otherSites.map((entry) => extraSiteRow(entry, !!data.picked[entry.site])).join('');
			}
		}
		const noCrypto = preview.encryption === false;
		html += riskLine(tr(noCrypto ? 'lv.no_crypto' : 'brw.save_risk'));
		html +=
			'<div class="bw-actions"><button type="button" class="bw-btn bw-pri" data-act="dosave"' +
			(data.busy || noCrypto ? ' disabled' : '') +
			'>' +
			glyph('check') +
			escapeHtml(tr(data.busy ? 'brw.saving' : 'brw.save_btn')) +
			'</button></div>';
		return html;
	}

	function submitSave() {
		const data = ui.popupData || {};
		const preview = data.pv;
		if (!preview || data.busy) return;
		const nameField = ui.layer.querySelector('[data-name]');
		if (nameField) data.name = nameField.value.trim();
		const sites = Object.keys(data.picked).filter((site) => data.picked[site]);
		if (!sites.length) {
			warn(tr('brw.save_pick_one'));
			return;
		}
		const settle = () => {
			data.busy = false;
			renderPopup();
		};
		data.busy = true;
		renderPopup();
		postJson('/browser/save-login', {
			tab: ui.activeTab,
			sites,
			login_id: data.sel || '',
			name: data.sel ? '' : data.name || preview.site,
		})
			.then((result) => {
				if (!ui) return;
				if (!result.ok) {
					settle();
					warn(result.error || tr('brw.net_error'));
					return;
				}
				closePopup();
				showToast(tr('brw.saved'), {
					action: tr('brw.view_btn'),
					run: () => {
						if (window.NaotaNav) window.NaotaNav.go('logins');
					},
				});
			})
			.catch(() => {
				if (!ui) return;
				settle();
				warn(tr('brw.net_error'));
			});
	}

	/* ----- downloads (spec 5.9) ----- */

	function fetchDownloads() {
		getJson('/browser/downloads?brain=' + encodeURIComponent(brainPath()))
			.then((listing) => {
				if (!ui || (ui.popup !== 'dl' && ui.popup !== 'clean')) return;
				ui.downloads = listing.ok ? listing : { files: [], total_bytes: 0, error: listing.error };
				if (ui.popup === 'dl') renderPopup();
			})
			.catch(() => {
				if (!ui || ui.popup !== 'dl') return;
				ui.downloads = { files: [], error: tr('brw.net_error') };
				renderPopup();
			});
	}

	function downloadRow(file, confirming) {
		const when = new Date(file.mtime * 1000);
		const name = escapeHtml(file.name);
		const path = escapeHtml(file.path);
		const deleteLabel = escapeHtml(tr('brw.delete'));
		const inUse = file.in_use
			? '<span class="bw-tag">' + glyph('link') + escapeHtml(tr('brw.in_use')) + '</span>'
			: '';
		let html =
			'<div class="bw-dlrow"><span class="bw-fi">' +
			glyph(fileGlyph(file.name)) +
			`</span><div class="bw-grow"><div class="bw-nm" title="${name}">${name}</div>` +
			'<div class="bw-mt"><span>' +
			escapeHtml(formatBytes(file.size)) +
			' · ' +
			twoDigits(when.getHours()) +
			':' +
			twoDigits(when.getMinutes()) +
			'</span>' +
			inUse +
			'</div></div>' +
			`<button type="button" class="bw-act" data-open="${path}" title="${escapeHtml(tr('brw.open'))}">` +
			glyph('external-link') +
			`</button><button type="button" class="bw-act" data-del="${path}" title="${deleteLabel}">` +
			glyph('trash-2') +
			'</button></div>';
		if (confirming) {
			html +=
				'<div class="bw-confirm"><span class="bw-grow">' +
				escapeHtml(tr(file.in_use ? 'brw.del_confirm_used' : 'brw.del_confirm')) +
				'</span><button type="button" class="bw-btn bw-sm" data-act="nodel">' +
				escapeHtml(tr('brw.keep')) +
				'</button>' +
				`<button type="button" class="bw-btn bw-sm bw-danger" data-dodel="${path}">${deleteLabel}</button>` +
				'</div>';
		}
		return html;
	}

	function autoCleanFooter(listing) {
		const on = listing.auto_clean_days > 0;
		const label = escapeHtml(tr('brw.auto_clean'));
		return (
			'<div class="bw-foot"><div class="bw-swrow"><span>' +
			label +
			'</span>' +
			infoButton() +
			'<span class="bw-grow"></span>' +
			`<button type="button" class="bw-sw${on ? ' bw-on' : ''}" data-act="autoclean" role="switch" ` +
			`aria-checked="${on}" aria-label="${label}"></button></div>` +
			infoPanel(escapeHtml(tr('brw.auto_clean_info'))) +
			'<div class="bw-pathline">' +
			glyph('folder-tree') +
			escapeHtml(listing.folder || 'attachments/browser') +
			'</div></div>'
		);
	}

	const SHOWN_DOWNLOADS = 200;

	function downloadsMarkup() {
		const listing = ui.downloads;
		const summary =
			listing && !listing.error
				? '<span class="bw-muted">' +
					escapeHtml(
						tr('brw.dl_summary', {
							n: listing.files.length,
							size: formatBytes(listing.total_bytes),
						}),
					) +
					'</span>'
				: '';
		const cleanButton =
			listing && listing.files && listing.files.length
				? '<button type="button" class="bw-btn bw-sm" data-act="clean">' +
					glyph('eraser') +
					escapeHtml(tr('brw.dl_clean')) +
					'</button>'
				: '';
		let html = popupHeader('brw.downloads', summary, cleanButton);
		if (!listing) return html + loadingLine();
		if (listing.error) return html + riskLine(listing.error);

		const files = listing.files;
		if (!files.length) html += noteLine(tr('brw.dl_empty'));
		const confirmPath = ui.popupData && ui.popupData.confirm;
		const visible = files.slice(0, SHOWN_DOWNLOADS);
		let currentDay = '';
		for (const file of visible) {
			const day = dayHeading(file.mtime);
			if (day !== currentDay) {
				html += '<div class="bw-dlgrp">' + escapeHtml(day) + '</div>';
				currentDay = day;
			}
			html += downloadRow(file, confirmPath === file.path);
		}
		const hidden = files.length - visible.length;
		if (hidden > 0) html += noteLine(tr('brw.dl_more', { n: hidden }));
		if (listing.scan_complete === false) html += noteLine(tr('brw.dl_scan_partial'));
		return html + autoCleanFooter(listing);
	}

	function removeDownload(path) {
		postJson('/browser/downloads/delete', { brain: brainPath(), paths: [path] })
			.then((result) => {
				if (!ui) return;
				ui.popupData = {};
				if (!result.ok || !result.deleted.length) warn(result.error || tr('brw.del_failed'));
				fetchDownloads();
			})
			.catch(() => {
				if (ui) warn(tr('brw.net_error'));
			});
	}

	function toggleAutoClean() {
		const listing = ui.downloads;
		if (!listing) return;
		const days = listing.auto_clean_days > 0 ? 0 : 30;
		postJson('/browser/downloads/auto-clean', { days })
			.then((result) => {
				if (!ui || !ui.downloads) return;
				if (!result.ok) {
					warn(result.error);
					return;
				}
				ui.downloads.auto_clean_days = result.auto_clean_days;
				renderPopup();
			})
			.catch(() => {
				if (ui) warn(tr('brw.net_error'));
			});
	}

	/* ----- clean up old downloads (spec 5.9); the server always decides which files go ----- */

	const CLEANUP_AGES = [7, 30, 90, 0];
	const CLEANUP_URL = '/browser/downloads/cleanup';

	function startCleanup() {
		ui.popup = 'clean';
		ui.popupData = { days: 30, plan: null, show: false };
		renderPopup();
		refreshToolbar();
		previewCleanup();
	}

	function previewCleanup() {
		const data = ui.popupData;
		const days = data.days;
		data.plan = null;
		renderPopup();
		postJson(CLEANUP_URL, { brain: brainPath(), older_than_days: days, dry_run: true })
			.then((result) => {
				const current = ui && ui.popup === 'clean' && ui.popupData === data && data.days === days;
				if (!current) return;
				data.plan = result.ok ? result : { error: result.error || 'error' };
				renderPopup();
			})
			.catch(() => {
				if (!ui || ui.popupData !== data) return;
				data.plan = { error: tr('brw.net_error') };
				renderPopup();
			});
	}

	function cleanupMarkup() {
		const data = ui.popupData;
		const ageChips = CLEANUP_AGES.map(
			(age) =>
				`<button type="button" class="bw-rchip${data.days === age ? ' bw-on' : ''}" data-days="${age}">` +
				'<span class="bw-rd"></span>' +
				escapeHtml(age ? tr('brw.older', { n: age }) : tr('brw.all')) +
				'</button>',
		).join('');
		let html = popupHeader('brw.clean_title') + '<div class="bw-chips">' + ageChips + '</div>';
		const plan = data.plan;
		if (!plan) return html + loadingLine();
		if (plan.error) return html + riskLine(plan.error);

		const count = plan.files.length;
		const keptNote = plan.kept_in_use
			? '<small>' + escapeHtml(tr('brw.clean_kept', { n: plan.kept_in_use })) + '</small>'
			: '';
		const headline = count
			? tr('brw.clean_will', { n: count, size: formatBytes(plan.freed_bytes) })
			: tr('brw.clean_none');
		html += '<div class="bw-sum"><b>' + escapeHtml(headline) + '</b>' + keptNote + '</div>';
		if (count) {
			html += foldButton('showfiles', data.show, tr('brw.clean_show', { n: count }));
			if (data.show) {
				const list = plan.files
					.slice(0, 300)
					.map(
						(file) =>
							'<div><span>' +
							escapeHtml(file.name) +
							'</span><span>' +
							escapeHtml(formatBytes(file.size)) +
							'</span></div>',
					)
					.join('');
				html += '<div class="bw-flist">' + list + '</div>';
			}
		}
		html +=
			'<div class="bw-actions"><button type="button" class="bw-btn" data-act="backdl">' +
			escapeHtml(tr('brw.cancel')) +
			'</button>';
		if (count) {
			html +=
				'<button type="button" class="bw-btn bw-danger" data-act="doclean"' +
				(data.busy ? ' disabled' : '') +
				'>' +
				glyph('trash-2') +
				escapeHtml(tr('brw.clean_go', { n: count })) +
				'</button>';
		}
		return html + '</div>';
	}

	function runCleanup() {
		const data = ui.popupData;
		if (!data || data.busy || !data.plan || !data.plan.files) return;
		const settle = () => {
			data.busy = false;
			renderPopup();
		};
		data.busy = true;
		renderPopup();
		postJson(CLEANUP_URL, {
			brain: brainPath(),
			older_than_days: data.days,
			dry_run: false,
			only: data.plan.files.map((file) => file.path),
		})
			.then((result) => {
				if (!ui) return;
				if (!result.ok) {
					settle();
					warn(result.error);
					return;
				}
				showToast(
					tr('brw.deleted', { n: result.deleted || 0, size: formatBytes(result.freed_bytes) }),
				);
				ui.popup = 'dl';
				ui.popupData = {};
				ui.downloads = null;
				renderPopup();
				refreshToolbar();
				fetchDownloads();
			})
			.catch(() => {
				if (!ui) return;
				settle();
				warn(tr('brw.net_error'));
			});
	}

	function fetchMemory() {
		getJson('/browser/status')
			.then((status) => {
				if (!ui || !status.ok) return;
				ui.memoryMb = status.mem_mb || null;
				if (ui.popup === 'menu') renderPopup();
			})
			.catch(() => {});
	}

	/* ===================== socket ===================== */

	function openSocket() {
		if (!ui || ui.disposed) return;
		ui.connId += 1;
		const myId = ui.connId;
		const isCurrent = () => ui && ui.connId === myId;
		let socket;
		try {
			socket = new WebSocket(
				SOCKET_ORIGIN + '/ws/browser?brain=' + encodeURIComponent(brainPath()),
			);
		} catch (err) {
			return scheduleReconnect();
		}
		socket.binaryType = 'arraybuffer';
		ui.socket = socket;
		socket.onopen = () => {
			if (isCurrent()) ui.retryCount = 0;
		};
		socket.onmessage = (event) => {
			if (!isCurrent()) return;
			if (typeof event.data !== 'string') {
				acceptFrame(event.data);
				return;
			}
			let message;
			try {
				message = JSON.parse(event.data);
			} catch (err) {
				return;
			}
			handleMessage(message);
		};
		socket.onclose = (event) => {
			if (!isCurrent() || ui.disposed) return;
			ui.socket = null;
			if (event.code === 1008) {
				// Policy violation: the dashboard session is not signed in.
				ui.phase = 'error';
				ui.error = { code: 'auth', message: tr('brw.signin_needed') };
				redrawAll();
				return;
			}
			if (ui.phase === 'taken' || ui.phase === 'error') return;
			ui.phase = 'reconnecting';
			redrawAll();
			scheduleReconnect();
		};
	}

	// Back off 1s, 2s, 4s, then every 8s.
	function scheduleReconnect() {
		if (!ui) return;
		clearTimeout(ui.reconnectTimer);
		const delay = 1000 * 2 ** Math.min(3, ui.retryCount);
		ui.retryCount += 1;
		ui.reconnectTimer = setTimeout(openSocket, delay);
	}

	function sendMsg(message) {
		const socket = ui && ui.socket;
		if (!socket || socket.readyState !== 1) return false;
		socket.send(JSON.stringify(message));
		return true;
	}

	function reportSize() {
		if (!ui || !ui.frame) return;
		const width = ui.frame.clientWidth;
		const height = ui.frame.clientHeight;
		if (width < 50 || height < 50) return;
		sendMsg({
			type: 'resize',
			w: width,
			h: height,
			dpr: window.devicePixelRatio || 1,
			mode: ui.viewMode,
			phone: ui.phone,
			theme: colorTheme(),
		});
	}

	/* ----- incoming JSON messages ----- */

	function onHello(msg) {
		ui.phase = 'live';
		ui.error = null;
		ui.offReason = '';
		ui.pendingNav = {};
		ui.startWantsFocus = false;
		ui.tabs = msg.tabs || [];
		ui.activeTab = msg.active || '';
		ui.tabLimit = msg.max_tabs || 6;
		ui.idleMinutes = msg.idle_min || 10;
		// Reconnected while New tab was pending: if the active tab is that new tab, it inherits the typing
		// (and a queued Go). Otherwise the wait is over.
		const active = ui.tabs.find((tab) => tab.id === ui.activeTab);
		const arrived = active && active.own && !ui.tabsBeforeNew[ui.activeTab];
		if (ui.newTabsAwaited && arrived) {
			ui.newTabsAwaited = 0;
			adoptNewTab(ui.activeTab);
		} else {
			abandonNewTab();
		}
		forgetClosedTabs();
		ui.memoryMb = msg.mem_mb || ui.memoryMb;
		redrawAll(); // the tab strip shows up first, so the frame has its final size before reporting it
		reportSize();
		if (document.visibilityState === 'hidden') sendMsg({ type: 'pause' });
		takeHandoff();
	}

	function onTabs(msg) {
		ui.tabs = msg.list || [];
		ui.activeTab = msg.active || ui.activeTab;
		forgetClosedTabs();
		renderTabStrip();
		refreshToolbar();
		if (ui.popup === 'tabs') renderPopup();
	}

	function onNav(nav) {
		const switched = nav.tab !== ui.activeTab;
		const pending = ui.pendingNav[nav.tab];
		if (switched) {
			ui.activeTab = nav.tab;
			ui.hasFrame = false;
		}
		ui.nav = nav;
		if (isNewTab(ui.newTabsAwaited, ui.tabsBeforeNew, nav)) {
			ui.tabsBeforeNew[nav.tab] = 1;
			ui.lastNewTab = nav.tab;
			ui.newTabsAwaited -= 1;
			if (ui.newTabsAwaited === 0) adoptNewTab(nav.tab);
		}
		if (pending) {
			const verdict = homeAnswer(pending.saw, nav, switched);
			if (verdict === 'page') {
				delete ui.pendingNav[nav.tab];
				delete ui.startText[nav.tab];
				if (ui.startOwner === nav.tab) ui.startInput.value = '';
			} else if (verdict === 'loading') {
				pending.saw = true;
			} else if (verdict === 'back') {
				delete ui.pendingNav[nav.tab];
			}
		}
		refreshToolbar();
		renderOverlay();
		renderTabStrip();
	}

	function onServerError(msg) {
		const blocking = msg.code === 'missing' || msg.code === 'disabled';
		if (ui.phase !== 'live' || blocking) {
			ui.phase = 'error';
			ui.error = msg;
			redrawAll();
			return;
		}
		// Refused before loading began: the start page returns with its text. After the load began the
		// error concerns something else (say a download), so the load bar stays.
		const pending = ui.pendingNav[ui.activeTab];
		if (pending && !pending.saw) {
			delete ui.pendingNav[ui.activeTab];
			renderOverlay();
		}
		// A refused New tab. Once no press is left pending, the text goes to the newest tab that did open
		// if it is on screen; otherwise the visible tab gets its own text back.
		if (ui.newTabsAwaited && NEW_TAB_REFUSALS.has(String(msg.code))) {
			ui.newTabsAwaited -= 1;
			if (ui.newTabsAwaited === 0) {
				if (ui.lastNewTab && ui.lastNewTab === ui.activeTab) adoptNewTab(ui.lastNewTab);
				else abandonNewTab();
				renderOverlay();
			}
		}
		warn(msg.message || msg.code);
	}

	function onClosed(msg) {
		if (msg.reason === 'server') {
			ui.phase = 'reconnecting';
			redrawAll();
			return;
		}
		ui.phase = 'off';
		ui.offReason = msg.reason || 'manual';
		ui.tabs = [];
		ui.activeTab = '';
		ui.nav = {};
		ui.pageDialog = null;
		ui.login = { site: '', login: null };
		ui.hasFrame = false;
		redrawAll();
	}

	const MESSAGE_HANDLERS = {
		hello: onHello,
		tabs: onTabs,
		nav: onNav,
		login(msg) {
			if (msg.tab !== ui.activeTab) return;
			ui.login = msg;
			refreshToolbar();
		},
		dialog(msg) {
			ui.pageDialog = msg;
			ui.dialogFocused = false;
			renderOverlay();
		},
		dialog_closed(msg) {
			if (!ui.pageDialog || ui.pageDialog.tab !== msg.tab) return;
			ui.pageDialog = null;
			renderOverlay();
		},
		download: (msg) => onDownloadEvent(msg),
		focus_editable(msg) {
			ui.editableFocused = !!msg.editable;
			if (ui.phone && !ui.editableFocused && document.activeElement === ui.sink) ui.sink.blur();
			refreshToolbar();
		},
		copy: (msg) => onCopiedText(msg.text || ''),
		notice: (msg) => warn(msg.message || ''),
		error: onServerError,
		taken_over() {
			ui.phase = 'taken';
			redrawAll();
		},
		closed: onClosed,
	};

	function handleMessage(msg) {
		const type = msg.type;
		if (Object.prototype.hasOwnProperty.call(MESSAGE_HANDLERS, type)) MESSAGE_HANDLERS[type](msg);
	}

	// "Sign in again in the Browser" on the Cookies page (login-vault.js) leaves its request in session
	// storage before switching here; pick it up once and forward it.
	function takeHandoff() {
		let raw = '';
		try {
			raw = sessionStorage.getItem(HANDOFF_KEY) || '';
			sessionStorage.removeItem(HANDOFF_KEY);
		} catch (err) {
			/* storage blocked */
		}
		if (!raw) return;
		try {
			const request = JSON.parse(raw);
			if (!request || typeof request !== 'object') return;
			sendMsg({
				type: 'open',
				url: String(request.url || ''),
				login_id: String(request.login_id || ''),
				fresh: !!request.fresh,
			});
		} catch (err) {
			/* malformed request: ignore */
		}
	}

	function onDownloadEvent(msg) {
		switch (msg.state) {
			case 'done':
				ui.newDownload = ui.popup !== 'dl';
				refreshToolbar();
				showToast(tr('brw.dl_done', { name: msg.name }), {
					action: tr('brw.open'),
					run: () => openDownloaded(msg.path),
				});
				if (ui.popup === 'dl') fetchDownloads();
				break;
			case 'too_big':
				warn(tr('brw.dl_too_big', { mb: msg.limit_mb }));
				break;
			case 'cancelled':
				warn(tr('brw.dl_cancelled', { name: msg.name }));
				break;
		}
	}

	function openDownloaded(path) {
		if (path && window.NaotaOpenFiles) window.NaotaOpenFiles(path);
	}

	function onCopiedText(text) {
		if (!text) {
			warn(tr('brw.copy_empty'));
			return;
		}
		const showManualCopy = () => {
			if (ui) togglePopup('copy', { text });
		};
		const clipboard = navigator.clipboard;
		if (!clipboard || !clipboard.writeText) {
			showManualCopy();
			return;
		}
		clipboard.writeText(text).then(() => showToast(tr('brw.copied')), showManualCopy);
	}

	/* ===================== painting the picture ===================== */

	// One picture decodes at a time. A picture arriving meanwhile waits; if another arrives after it, the
	// waiting one is skipped (and acknowledged so the server keeps streaming).
	let decodeBusy = false;
	let queuedFrame = null;

	function acceptFrame(buffer) {
		const frame = parseFrame(buffer);
		if (!frame) return;
		if (!decodeBusy) {
			paintFrame(frame);
			return;
		}
		if (queuedFrame && ui) sendMsg({ type: 'ack', seq: queuedFrame.head.seq });
		queuedFrame = frame;
	}

	function paintFrame(frame) {
		decodeBusy = true;
		const finish = () => {
			decodeBusy = false;
			if (ui) sendMsg({ type: 'ack', seq: frame.head.seq });
			if (!queuedFrame) return;
			const next = queuedFrame;
			queuedFrame = null;
			paintFrame(next);
		};
		if (!window.createImageBitmap) {
			finish();
			return;
		}
		const blob = new Blob([frame.jpeg], { type: 'image/jpeg' });
		createImageBitmap(blob).then((bitmap) => {
			const release = () => {
				if (bitmap.close) bitmap.close();
			};
			if (!ui) {
				release();
				return finish();
			}
			const canvas = ui.canvas;
			if (canvas.width !== bitmap.width || canvas.height !== bitmap.height) {
				canvas.width = bitmap.width;
				canvas.height = bitmap.height;
			}
			ui.ctx.drawImage(bitmap, 0, 0);
			release();
			const width = +frame.head.w || ui.pageWidth;
			const height = +frame.head.h || ui.pageHeight;
			const firstOne = !ui.hasFrame;
			if (firstOne || width !== ui.pageWidth || height !== ui.pageHeight) {
				ui.pageWidth = width;
				ui.pageHeight = height;
				ui.hasFrame = true;
				ui.everPainted = true;
				placePicture();
			}
			if (firstOne) renderOverlay();
			finish();
		}, finish);
	}

	const baseRect = () =>
		fitRect(ui.frame.clientWidth, ui.frame.clientHeight, ui.pageWidth || 1, ui.pageHeight || 1);

	/** Size and position the canvas for the current zoom and pan. */
	function placePicture() {
		if (!ui || !ui.pageWidth) return;
		const base = baseRect();
		if (ui.zoom <= 1.001) {
			ui.zoom = 1;
			ui.panX = base.x;
			ui.panY = base.y;
		}
		const view = clampView(
			ui.frame.clientWidth,
			ui.frame.clientHeight,
			base,
			ui.zoom,
			ui.panX,
			ui.panY,
		);
		ui.panX = view.left;
		ui.panY = view.top;
		Object.assign(ui.canvas.style, {
			width: view.w + 'px',
			height: view.h + 'px',
			left: view.left + 'px',
			top: view.top + 'px',
		});
	}

	const toPagePoint = (x, y) =>
		toPage(x, y, ui.canvas.getBoundingClientRect(), ui.pageWidth, ui.pageHeight);

	function currentScale() {
		const shown = ui.canvas.getBoundingClientRect();
		return ui.pageWidth ? shown.width / ui.pageWidth : 1;
	}

	/* ===================== mouse and wheel ===================== */

	// Mouse moves are coalesced to one per animation frame.
	let pendingMove = null;
	let moveFrame = 0;

	function flushMove() {
		moveFrame = 0;
		if (!pendingMove) return;
		sendMsg(pendingMove);
		pendingMove = null;
	}

	function mouseMessage(kind, point, e) {
		return {
			type: 'mouse',
			kind,
			x: point.x,
			y: point.y,
			button: MOUSE_BUTTONS[e.button] || 'left',
			clicks: e.detail || 1,
			mods: modsOf(e),
		};
	}

	function bindPicture() {
		const canvas = ui.canvas;
		const frame = ui.frame;
		listen(canvas, 'mousedown', (e) => {
			if (!isLive()) return;
			e.preventDefault();
			focusTyping();
			const point = toPagePoint(e.clientX, e.clientY);
			ui.pressing = !!point;
			if (!point) return;
			ui.lastPoint = point;
			sendMsg(mouseMessage('down', point, e));
		});
		listen(window, 'mouseup', (e) => {
			if (!isLive() || !ui.pressing) return;
			ui.pressing = false;
			const point = toPagePoint(e.clientX, e.clientY) || ui.lastPoint;
			if (point) sendMsg(mouseMessage('up', point, e));
		});
		listen(canvas, 'mousemove', (e) => {
			if (!isLive()) return;
			const point = toPagePoint(e.clientX, e.clientY);
			if (!point) return;
			ui.lastPoint = point;
			pendingMove = {
				type: 'mouse',
				kind: 'move',
				x: point.x,
				y: point.y,
				pressed: e.buttons > 0,
				button: e.buttons & 2 ? 'right' : 'left',
				mods: modsOf(e),
			};
			if (!moveFrame) moveFrame = requestAnimationFrame(flushMove);
		});
		const block = (e) => e.preventDefault();
		listen(canvas, 'contextmenu', block);
		listen(canvas, 'dragstart', block);
		listen(
			frame,
			'wheel',
			(e) => {
				if (!isLive() || !ui.pageWidth || e.target.closest('.bw-home')) return;
				e.preventDefault();
				const point = toPagePoint(e.clientX, e.clientY);
				if (!point) return;
				// deltaMode 1 counts lines, 2 counts pages; the page wants pixels.
				let unit = 1;
				if (e.deltaMode === 1) unit = 40;
				else if (e.deltaMode === 2) unit = ui.pageHeight;
				const scale = currentScale() || 1;
				sendMsg({
					type: 'wheel',
					x: point.x,
					y: point.y,
					dx: (e.deltaX * unit) / scale,
					dy: (e.deltaY * unit) / scale,
					mods: modsOf(e),
				});
			},
			{ passive: false },
		);
		bindGestures(frame);
		bindTyping();
		if (window.ResizeObserver) {
			let settleTimer = 0;
			const observer = new ResizeObserver(() => {
				placePicture();
				clearTimeout(settleTimer);
				settleTimer = setTimeout(reportSize, 200);
			});
			observer.observe(frame);
			ui.disposers.push(() => {
				observer.disconnect();
				clearTimeout(settleTimer);
			});
		}
	}

	/* ===================== touch ===================== */
	// "Phone" view: a single finger is forwarded as real touch, the page scrolls and taps on its own.
	// "Computer" view on a touch screen: tap = click, drag = wheel scroll (desktop pages ignore touch).
	// Two fingers always pinch-zoom the picture locally; while zoomed, one finger pans the picture first.

	const touchPoints = (e) => Array.from(e.touches, (t) => ({ x: t.clientX, y: t.clientY }));
	const midpoint = (a, b) => ({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 });
	const spread = (a, b) => Math.hypot(a.x - b.x, a.y - b.y) || 1;
	const TOUCH_IGNORED =
		'.bw-empty, .bw-veil, .bw-pagedlg, .bw-toast, .bw-zoom, .bw-scrim, .bw-home';
	const TAP_SLOP = 8;
	const TAP_MS = 600;

	function sendTouch(kind, points) {
		sendMsg({ type: 'touch', kind, points, mods: 0 });
	}

	function sendClickAt(point) {
		const press = (kind) => ({
			type: 'mouse',
			kind,
			x: point.x,
			y: point.y,
			button: 'left',
			clicks: 1,
			mods: 0,
		});
		sendMsg(press('down'));
		sendMsg(press('up'));
	}

	function bindGestures(frame) {
		let gesture = null;

		// Forward screen points as page touch points; only "end" may carry none.
		const forward = (kind, screenPoints) => {
			const mapped = [];
			for (const pt of screenPoints) {
				const onPage = toPagePoint(pt.x, pt.y);
				if (onPage) mapped.push(onPage);
			}
			if (kind !== 'end' && mapped.length === 0) return;
			sendTouch(kind, mapped);
		};

		const onStart = (e) => {
			if (!isLive() || e.target.closest(TOUCH_IGNORED)) return;
			e.preventDefault();
			const pts = touchPoints(e);
			if (pts.length >= 2) {
				if (gesture && gesture.remote) forward('end', []);
				const frameBox = frame.getBoundingClientRect();
				const centre = midpoint(pts[0], pts[1]);
				const picture = ui.canvas.getBoundingClientRect();
				gesture = {
					pinch: true,
					startSpread: spread(pts[0], pts[1]),
					startZoom: ui.zoom,
					// where the fingers sit on the picture, as fractions, so that spot stays under them
					anchorU: (centre.x - picture.left) / picture.width,
					anchorV: (centre.y - picture.top) / picture.height,
					frameBox,
				};
				ui.hintSeen = true;
				return;
			}
			const first = pts[0];
			gesture = {
				startX: first.x,
				startY: first.y,
				x: first.x,
				y: first.y,
				startedAt: Date.now(),
				moved: false,
				remote: false,
			};
			if (ui.viewMode === 'mobile' && ui.zoom <= 1.001) {
				gesture.remote = true;
				forward('start', pts);
			}
		};

		const pinchTo = (pts) => {
			if (pts.length < 2) return;
			const base = baseRect();
			const centre = midpoint(pts[0], pts[1]);
			ui.zoom = clamp(
				(gesture.startZoom * spread(pts[0], pts[1])) / gesture.startSpread,
				1,
				MAX_ZOOM,
			);
			ui.panX = centre.x - gesture.frameBox.left - gesture.anchorU * base.w * ui.zoom;
			ui.panY = centre.y - gesture.frameBox.top - gesture.anchorV * base.h * ui.zoom;
			placePicture();
		};

		const onMove = (e) => {
			if (!gesture || !isLive()) return;
			e.preventDefault();
			const pts = touchPoints(e);
			if (gesture.pinch) {
				pinchTo(pts);
				return;
			}
			const finger = pts[0];
			let dx = finger.x - gesture.x;
			let dy = finger.y - gesture.y;
			gesture.x = finger.x;
			gesture.y = finger.y;
			if (
				Math.abs(gesture.x - gesture.startX) > TAP_SLOP ||
				Math.abs(gesture.y - gesture.startY) > TAP_SLOP
			) {
				gesture.moved = true;
			}
			if (gesture.remote) {
				forward('move', pts);
				return;
			}
			if (!gesture.moved) return;
			if (ui.zoom > 1.001) {
				// Pan the zoomed picture; whatever movement it cannot absorb scrolls the page.
				const beforeX = ui.panX;
				const beforeY = ui.panY;
				ui.panX += dx;
				ui.panY += dy;
				placePicture();
				dx -= ui.panX - beforeX;
				dy -= ui.panY - beforeY;
			}
			if ((dx || dy) && ui.viewMode === 'desktop') {
				const point = toPagePoint(gesture.x, gesture.y);
				const scale = currentScale() || 1;
				if (point) {
					sendMsg({
						type: 'wheel',
						x: point.x,
						y: point.y,
						dx: -dx / scale,
						dy: -dy / scale,
						mods: 0,
					});
				}
			}
		};

		const onEnd = (e) => {
			if (!gesture) return;
			e.preventDefault();
			if (gesture.pinch) {
				if (e.touches.length !== 0) return;
				gesture = null;
				if (ui.zoom <= 1.05) {
					// Close enough to 1: snap back to the unzoomed fit.
					ui.zoom = 1;
					placePicture();
				}
				renderOverlay();
				return;
			}
			if (gesture.remote) {
				forward('end', []);
				gesture = null;
				return;
			}
			const isTap = !gesture.moved && Date.now() - gesture.startedAt < TAP_MS;
			const point = isTap ? toPagePoint(gesture.x, gesture.y) : null;
			if (point) {
				if (ui.viewMode === 'mobile') {
					sendTouch('start', [point]);
					sendTouch('end', []);
				} else {
					sendClickAt(point);
				}
			}
			gesture = null;
		};

		const active = { passive: false };
		listen(frame, 'touchstart', onStart, active);
		listen(frame, 'touchmove', onMove, active);
		listen(frame, 'touchend', onEnd, active);
		listen(frame, 'touchcancel', onEnd, active);
	}

	/* ===================== keyboard ===================== */

	function focusTyping() {
		if (!ui || !ui.sink || document.activeElement === ui.sink) return;
		try {
			ui.sink.focus({ preventScroll: true });
		} catch (err) {
			ui.sink.focus();
		}
	}

	function clearSink() {
		if (!ui || ui.composing) return;
		ui.sink.value = SENT;
		ui.sinkSnapshot = SENT;
		try {
			ui.sink.setSelectionRange(1, 1);
		} catch (err) {
			/* not focusable right now */
		}
	}

	function pressKey(desc) {
		const base = {
			type: 'key',
			key: desc.key,
			code: desc.code,
			key_code: desc.key_code,
			mods: desc.mods,
		};
		sendMsg(Object.assign({}, base, { kind: 'down', commands: desc.commands }));
		sendMsg(Object.assign({}, base, { kind: 'up' }));
	}

	const ENTER_KEY = { key: 'Enter', code: 'Enter', key_code: 13, mods: 0, commands: [] };

	/** Push whatever changed in the typing box to the page. */
	function forwardTyping() {
		const value = ui.sink.value;
		const edit = diffInput(ui.sinkSnapshot, value);
		ui.sinkSnapshot = value;
		if (edit.back) sendMsg({ type: 'backspace', count: edit.back });
		if (edit.text) {
			// Phone keyboards deliver a line break as text; on the page it is an Enter press.
			edit.text.split('\n').forEach((chunk, index) => {
				if (index > 0) pressKey(ENTER_KEY);
				if (chunk) sendMsg({ type: 'text', text: chunk });
			});
		}
		if (ui.composing) return;
		const drifted = !value.startsWith(SENT) || value.length > 200 || value.includes('\n');
		if (drifted) clearSink();
	}

	function bindTyping() {
		const sink = ui.sink;
		listen(sink, 'keydown', (e) => {
			if (!isLive()) return;
			if (e.isComposing || e.keyCode === 229) return;
			const desc = keyFor(e);
			if (!desc) return;
			const letter = (e.key || '').toLowerCase();
			const shortcut = (e.ctrlKey || e.metaKey) && !e.altKey;
			if (shortcut && letter === 'v') return; // the paste event carries the text
			e.preventDefault();
			if (shortcut && letter === 'c') {
				sendMsg({ type: 'copy_request' });
				return;
			}
			if (shortcut && letter === 'x') sendMsg({ type: 'copy_request' });
			pressKey(desc);
			clearSink();
		});
		listen(sink, 'input', () => {
			if (isLive()) forwardTyping();
		});
		listen(sink, 'compositionstart', () => {
			ui.composing = true;
		});
		listen(sink, 'compositionend', () => {
			ui.composing = false;
			if (isLive()) forwardTyping();
		});
		listen(sink, 'paste', (e) => {
			e.preventDefault();
			const pasted = (e.clipboardData && e.clipboardData.getData('text/plain')) || '';
			if (pasted && isLive()) sendMsg({ type: 'text', text: pasted.slice(0, 20000) });
		});
		listen(sink, 'focus', () => refreshToolbar());
		listen(sink, 'blur', () => {
			clearSink();
			refreshToolbar();
		});
	}

	/* ===================== toolbar, popups and page controls ===================== */

	function bindControls() {
		listen(ui.root, 'click', handleClick);
		listen(ui.root, 'auxclick', (e) => {
			// Middle click on a tab closes it, as in any browser.
			const tab = e.button === 1 && e.target.closest('.bw-tab[data-tab]');
			if (!tab || !isLive()) return;
			e.preventDefault();
			sendMsg({ type: 'tab_close', tab: tab.dataset.tab });
		});
		bindAddressBar();
		listen(ui.startInput, 'input', () => {
			const owner = ui.startOwner;
			if (owner && owner !== PENDING_NEW_TAB) ui.startText[owner] = ui.startInput.value;
		});
		listen(ui.startPage, 'submit', (e) => {
			e.preventDefault();
			submitStartBox();
		});
		listen(ui.layer, 'input', (e) => {
			if (e.target.matches('[data-name]') && ui.popupData) ui.popupData.name = e.target.value;
		});
		listen(ui.layer, 'keydown', (e) => {
			if (e.key !== 'Enter' || !e.target.matches('[data-name]')) return;
			e.preventDefault();
			submitSave();
		});
		listen(ui.overlay, 'keydown', (e) => {
			if (!e.target.closest('.bw-pagedlg')) return;
			if (e.key === 'Enter') {
				e.preventDefault();
				replyDialog(true);
			} else if (e.key === 'Escape') {
				e.preventDefault();
				replyDialog(false);
			}
		});
		listen(document, 'keydown', (e) => {
			if (e.key === 'Escape' && ui && ui.popup && !e.target.closest('.bw-pagedlg')) closePopup();
		});
		listen(document, 'visibilitychange', () => {
			if (!ui) return;
			const visible = document.visibilityState !== 'hidden';
			if (isLive()) {
				sendMsg({ type: visible ? 'resume' : 'pause' });
			} else if (visible && ui.phase === 'off' && ui.offReason === 'idle') {
				// Switched off for being idle: coming back to the page turns it on again.
				ui.phase = 'connecting';
				redrawAll();
				sendMsg({ type: 'start' });
			}
		});
		listen(window, 'naota-theme-change', () => reportSize());
		const phoneQuery = window.matchMedia(PHONE_QUERY);
		const onWidthChange = () => {
			if (!ui) return;
			ui.phone = phoneQuery.matches;
			ui.popup = '';
			ui.popupData = null;
			buildToolbar();
			bindAddressBar();
			redrawAll();
		};
		if (phoneQuery.addEventListener) {
			phoneQuery.addEventListener('change', onWidthChange);
			ui.disposers.push(() => phoneQuery.removeEventListener('change', onWidthChange));
		}
	}

	// The toolbar is rebuilt whenever the window crosses the phone width; the fresh address box is bound
	// here each time, and the old one leaves with its listeners.
	function bindAddressBar() {
		const box = ui.address;
		box.addEventListener('keydown', (e) => {
			if (e.key === 'Escape') {
				box.blur();
				return;
			}
			if (e.key !== 'Enter' || e.isComposing) return;
			e.preventDefault();
			const typed = box.value.trim();
			if (!typed || !ui || !navigateTo(typed)) return;
			box.blur();
			if (!ui.phone) focusTyping();
		});
		// Focus shows the full address and selects it straight away (a deferred select would eat a key
		// typed right after the click). The mouseup ending that click would collapse the selection, so
		// that single mouseup is cancelled.
		let justFocused = false;
		box.addEventListener('focus', () => {
			const url = ui && ui.nav && ui.nav.url;
			box.value = url && url !== 'about:blank' ? url : '';
			try {
				box.select();
			} catch (err) {
				/* nothing to select */
			}
			justFocused = true;
		});
		box.addEventListener('mouseup', (e) => {
			if (!justFocused) return;
			justFocused = false;
			e.preventDefault();
		});
		box.addEventListener(
			'keydown',
			() => {
				justFocused = false;
			},
			true,
		);
		box.addEventListener('blur', () => {
			if (ui) box.value = displayUrl(ui.nav.url);
		});
	}

	function replyDialog(accept) {
		const dlg = ui && ui.pageDialog;
		if (!dlg) return;
		const field = ui.overlay.querySelector('.bw-pagedlg input');
		sendMsg({
			type: 'dialog_answer',
			id: dlg.id,
			accept: !!accept,
			text: field ? field.value : '',
		});
		ui.pageDialog = null;
		renderOverlay();
	}

	function switchViewMode(mode) {
		if (!ui || (mode !== 'desktop' && mode !== 'mobile')) return;
		ui.viewMode = mode;
		try {
			localStorage.setItem(VIEW_MODE_KEY, mode);
		} catch (err) {
			/* not persisted, still applied */
		}
		ui.zoom = 1;
		ui.hasFrame = false;
		reportSize();
		redrawAll();
	}

	function closePopupOnPhone() {
		if (ui.phone && ui.popup) closePopup();
	}

	function reconnectNow() {
		ui.connId += 1;
		openSocket();
	}

	// Clicks on elements carrying data-* hooks other than data-act, checked in this order. A handler that
	// returns false lets the search continue.
	const CLICK_HOOKS = [
		[
			'[data-close]',
			(node, e) => {
				e.stopPropagation();
				sendMsg({ type: 'tab_close', tab: node.dataset.close });
			},
		],
		[
			'[data-tab]',
			(node) => {
				sendMsg({ type: 'tab_switch', tab: node.dataset.tab });
				if (ui.popup === 'tabs') closePopup();
			},
		],
		['[data-dlg]', (node) => replyDialog(node.dataset.dlg === '1')],
		[
			'[data-mode]',
			(node) => {
				switchViewMode(node.dataset.mode);
				closePopup();
			},
		],
		[
			'[data-pick-login]',
			(node) => {
				if (!ui.popupData) return false;
				ui.popupData.sel = node.dataset.pickLogin;
				if (!ui.popupData.sel) ui.popupData.focusName = true;
				renderPopup();
			},
		],
		[
			'[data-site]',
			(node) => {
				const data = ui.popupData;
				if (!data || !data.picked) return false;
				const site = node.dataset.site;
				data.picked[site] = !data.picked[site];
				renderPopup();
			},
		],
		['[data-open]', (node) => openDownloaded(node.dataset.open)],
		[
			'[data-del]',
			(node) => {
				ui.popupData = { confirm: node.dataset.del };
				renderPopup();
			},
		],
		['[data-dodel]', (node) => removeDownload(node.dataset.dodel)],
		[
			'[data-days]',
			(node) => {
				if (!ui.popupData) return false;
				ui.popupData.days = +node.dataset.days;
				ui.popupData.show = false;
				previewCleanup();
			},
		],
	];

	// data-act values and what they do. `button` is the element carrying the attribute.
	const ACTIONS = {
		back: () => sendMsg({ type: 'back' }),
		forward() {
			sendMsg({ type: 'forward' });
			closePopupOnPhone();
		},
		reload(button) {
			sendMsg({ type: button.dataset.stop ? 'stop' : 'reload' });
			closePopupOnPhone();
		},
		newtab() {
			if (ui.popup === 'tabs') closePopup();
			// The new tab opens blank, so its start page takes the keyboard; typing until it arrives is kept for it.
			if (sendMsg({ type: 'tab_new' })) beginNewTab();
		},
		tabs: () => togglePopup('tabs'),
		menu: () => togglePopup('menu'),
		dl: () => togglePopup('dl'),
		save() {
			if (isLive() && ui.login.site) togglePopup('save');
		},
		closepop: () => closePopup(),
		fold() {
			ui.popupData.fold = !ui.popupData.fold;
			renderPopup();
		},
		dosave: () => submitSave(),
		clean: () => startCleanup(),
		backdl() {
			ui.popup = 'dl';
			ui.popupData = {};
			renderPopup();
			refreshToolbar();
		},
		showfiles() {
			ui.popupData.show = !ui.popupData.show;
			renderPopup();
		},
		doclean: () => runCleanup(),
		nodel() {
			ui.popupData = {};
			renderPopup();
		},
		autoclean: () => toggleAutoClean(),
		copy() {
			sendMsg({ type: 'copy_request' });
			closePopup();
		},
		cookies() {
			closePopup();
			if (window.NaotaNav) window.NaotaNav.go('logins');
		},
		poweroff() {
			closePopup();
			fetch('/browser/close', { method: 'POST' }).catch(() => {});
		},
		kbd() {
			// While the start page shows, keys belong to its box; the blank page beneath takes no typing.
			if (!ui.startPage.hidden) {
				focusStartBox();
				return;
			}
			if (document.activeElement === ui.sink) ui.sink.blur();
			else focusTyping();
			refreshToolbar();
		},
		unzoom() {
			ui.zoom = 1;
			placePicture();
			renderOverlay();
		},
		start() {
			ui.phase = 'connecting';
			redrawAll();
			if (!sendMsg({ type: 'start' })) openSocket();
		},
		retry() {
			ui.phase = 'connecting';
			ui.error = null;
			redrawAll();
			if (ui.socket) {
				try {
					ui.socket.close();
				} catch (err) {
					/* already closed */
				}
			}
			reconnectNow();
		},
		takeback() {
			ui.phase = 'connecting';
			redrawAll();
			reconnectNow();
		},
		tools() {
			if (window.NaotaNav) window.NaotaNav.go('plugins');
		},
	};

	function handleClick(e) {
		if (!ui) return;
		const target = e.target;
		for (const [selector, run] of CLICK_HOOKS) {
			const node = target.closest(selector);
			if (node && run(node, e) !== false) return;
		}
		const button = target.closest('[data-act]');
		if (!button || button.disabled) return;
		const act = button.dataset.act;
		if (Object.prototype.hasOwnProperty.call(ACTIONS, act)) ACTIONS[act](button);
	}

	window.NaotaBrowser = { render, leave };
})();
