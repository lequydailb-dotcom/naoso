// composer-plus.js: the "+" menu of the chat composer.
//
// Everything goes through one registry: a new feature calls NaotaComposerMenu.register({...})
// and never touches the composer itself. An item either has `run` (click it and the menu
// closes), `submenu` (returns rows) or `panel` (draws its own body). The pure helpers are
// exported so node tests can load them.
(() => {
	'use strict';

	const byOrder = (a, b) => (a.order || 0) - (b.order || 0);
	const createRegistry = () => {
		let entries = [];
		return {
			register: (entry) => {
				entries = entries.filter((known) => known.id !== entry.id);
				entries.push(entry);
				entries.sort(byOrder);
			},
			list: () => entries.slice(),
		};
	};

	// The left arrow returns to the top menu, except inside a search box where it moves the cursor.
	const shouldGoBack = (event, hasBack) => {
		const tag = event && event.target && event.target.tagName;
		const typing = tag === 'INPUT' || tag === 'TEXTAREA';
		return !!event && event.key === 'ArrowLeft' && !!hasBack && !typing;
	};

	// A file picked from the brain. An image needs a /files/raw url (its path relative to the
	// browse ceiling, the way /files/search returns it), otherwise the bubble shows it as an
	// expired image.
	const brainAttachment = (found, rel, brainPath) => {
		const kind = found.kind || 'file';
		const file = { path: found.path, name: found.name, size: found.size || 0, kind };
		if (kind === 'image') {
			const query = 'brain=' + encodeURIComponent(brainPath) + '&path=' + encodeURIComponent(rel);
			file.url = '/files/raw?' + query;
		}
		return file;
	};

	const pure = { createRegistry, shouldGoBack, brainAttachment };
	if (typeof module !== 'undefined' && module.exports) module.exports = pure;
	if (typeof document === 'undefined') return;

	const reg = createRegistry();
	const tw = (key, vars) => (window.t ? window.t(key, vars) : key);
	const byId = (id) => document.getElementById(id);
	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"]/g, (ch) => HTML_ESCAPES[ch]);
	const brain = () => {
		try {
			return (window.NaotaSessions && window.NaotaSessions.brain()) || 'brain';
		} catch (err) {
			return 'brain';
		}
	};
	const getJson = (url) =>
		fetch(url, { credentials: 'same-origin' })
			.then((res) => (res.ok ? res.json() : null))
			.catch(() => null);
	const input = () => byId('chatInput');
	const attach = () => window.NaotaAttach;

	// Put `text` at the caret of the chat box, with a space before it when the word before needs
	// one, then fire an input event so the / menu and friends react.
	const insertToken = (text) => {
		const box = input();
		if (!box) return;
		box.focus();
		const value = box.value;
		const head = value.slice(0, box.selectionStart || 0);
		const spacer = head && !/\s$/.test(head) ? ' ' : '';
		const upTo = head + spacer + text;
		box.value = upTo + value.slice(box.selectionEnd || 0);
		box.setSelectionRange(upTo.length, upTo.length);
		box.dispatchEvent(new Event('input', { bubbles: true }));
	};

	const svg = (cls, body) =>
		`<svg class="${cls}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">` +
		body +
		'</svg>';
	const ICON = {
		clip: svg(
			'cp-ic',
			'<path d="M21.44 11.05l-9.19 9.19a6 6 0 0 1-8.49-8.49l9.19-9.19a4 4 0 0 1 5.66 5.66l-9.2 9.19a2 2 0 0 1-2.83-2.83l8.49-8.48"/>',
		),
		folder: svg(
			'cp-ic',
			'<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
		),
		file: svg(
			'cp-ic',
			'<path d="M14 3H6a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V9z"/><path d="M14 3v6h6M8 13h8M8 17h5"/>',
		),
		slash: svg('cp-ic', '<rect x="3" y="3" width="18" height="18" rx="3"/><path d="M14 7l-4 10"/>'),
		plug: svg('cp-ic', '<path d="M9 2v6M15 2v6M7 8h10v3a5 5 0 0 1-10 0zM12 16v6"/>'),
		users: svg(
			'cp-ic',
			'<circle cx="9" cy="8" r="3.5"/><path d="M2.5 20a6.5 6.5 0 0 1 13 0M16 4.5a3.5 3.5 0 0 1 0 7M18 14a5 5 0 0 1 3.5 6"/>',
		),
		chevron: svg('cp-chev', '<path d="M9 6l6 6-6 6"/>'),
		back: svg('cp-ic', '<path d="M15 6l-6 6 6 6"/>'),
	};

	// The menu frame.
	let menu = null;
	let plusButton = null;
	let view = [];
	let active = 0;
	let brokenConnections = 0;

	const isOpen = () => !!menu && !menu.hidden;
	const setExpanded = (on) => plusButton && plusButton.setAttribute('aria-expanded', String(on));
	const close = () => {
		if (!menu) return;
		menu.hidden = true;
		menu.innerHTML = '';
		setExpanded(false);
	};
	// Close the model picker and the effort popup, which share the composer row.
	const closeOthers = () => {
		try {
			const models = byId('mbPop');
			if (models) models.hidden = true;
		} catch (err) {
			// Missing on this page.
		}
		try {
			const effort = byId('effPop');
			const toggle = effort && !effort.hidden && byId('effBtn');
			if (toggle) toggle.click();
		} catch (err) {
			// Missing on this page.
		}
	};

	const backRow = (title) =>
		`<button type="button" class="cp-mi cp-back" data-back="1">${ICON.back}<span>${esc(title)}</span></button>`;
	const SEP = '<div class="cp-sep"></div>';

	const rowHtml = (row, at) => {
		if (row.sep) return SEP;
		const lead = row.icon || (row.dot ? `<span class="cp-dot cp-dot-${row.dot}"></span>` : '');
		const hintClass = 'cp-mi-hint' + (row.warn ? ' cp-warn' : '');
		const hint = row.hint ? `<span class="${hintClass}">${esc(row.hint)}</span>` : '';
		return (
			`<button type="button" class="cp-mi" role="menuitem" data-i="${at}">${lead}` +
			`<span class="cp-mi-lbl">${esc(row.label)}</span>${hint}` +
			(row.sub ? ICON.chevron : '') +
			'</button>'
		);
	};

	const menuRows = () => (menu ? [...menu.querySelectorAll('.cp-mi')] : []);
	const focusRow = (at) => {
		const rows = menuRows();
		if (rows.length === 0) return;
		active = (at + rows.length) % rows.length;
		rows[active].focus();
	};

	const render = (rows, title) => {
		view = rows;
		active = 0;
		menu.innerHTML = (title ? backRow(title) + SEP : '') + rows.map(rowHtml).join('');
		focusRow(0);
	};

	const topRows = () =>
		reg.list().map((entry) => ({
			icon: entry.icon,
			label: tw(entry.label),
			hint: entry.hint ? entry.hint() : '',
			warn: !!entry.warn,
			sub: !!(entry.submenu || entry.panel),
			item: entry,
		}));
	const showTop = () => render(topRows());
	const onTopMenu = () => isOpen() && !menu.querySelector('[data-back]');

	const reveal = () => {
		closeOthers();
		menu.hidden = false;
		setExpanded(true);
	};

	// The "Connections" hint counts connections that need reconnecting. It is read again each
	// time the menu opens (cheap, the server caches it) and the top rows are redrawn on a change.
	const refreshConnHealth = () =>
		getJson('/connect/health').then((data) => {
			const h = (data && data.health) || {};
			// A source still in its first start (kind "starting") is not broken, so it is not counted.
			const broken = Object.keys(h).filter(
				(k) => h[k] && h[k].ok === false && h[k].kind !== 'starting',
			).length;
			if (broken === brokenConnections) return;
			brokenConnections = broken;
			if (onTopMenu()) showTop();
		});

	function open() {
		if (!menu || !plusButton) return;
		reveal();
		showTop();
		refreshConnHealth();
	}

	// A panel item draws its own body (a search box, custom rows) under a back row.
	const openPanel = (entry) => {
		view = [];
		active = 0;
		menu.innerHTML = backRow(tw(entry.label)) + SEP + '<div class="cp-panel"></div>';
		entry.panel(menu.querySelector('.cp-panel'), { close, back: showTop, brain });
	};

	// Open the menu straight on one item; the pinned-folder chip opens its panel this way.
	const openItem = (id) => {
		const entry = reg.list().find((known) => known.id === id);
		if (!entry || !menu) return;
		reveal();
		if (entry.panel) openPanel(entry);
		else showTop();
	};

	const openSubmenu = (entry) => {
		const title = tw(entry.label);
		render([{ label: tw('cp.loading') }], title);
		Promise.resolve(entry.submenu()).then((rows) => {
			if (!isOpen()) return;
			const filled = rows && rows.length ? rows : [{ label: tw(entry.emptyKey || 'cp.empty') }];
			render(filled, title);
		});
	};

	const choose = (row) => {
		if (!row) return;
		const entry = row.item;
		if (entry && entry.panel) return openPanel(entry);
		if (entry && entry.submenu) return openSubmenu(entry);
		const action = row.run || (entry && entry.run);
		if (!action) return;
		close();
		action();
	};

	const goPage = (id) => {
		try {
			window.Alpine.store('nav').go(id);
		} catch (err) {
			location.hash = '#p=' + id;
		}
	};

	// The default items.
	reg.register({
		id: 'attach',
		order: 10,
		icon: ICON.clip,
		label: 'cp.attach',
		hint: () => (/Mac/.test(navigator.platform) ? 'Cmd+U' : 'Ctrl+U'),
		run: () => attach() && attach().pick(),
	});
	// Order 20 ("folder", pin a working folder) is registered by composer-folder.js.
	reg.register({
		id: 'brain_file',
		order: 30,
		icon: ICON.file,
		label: 'cp.brain_file',
		emptyKey: 'cp.brain_empty',
		submenu: () => Promise.resolve(brainSearchRows('')),
	});
	reg.register({
		id: 'commands',
		order: 40,
		icon: ICON.slash,
		label: 'cp.commands',
		hint: () => '/',
		run: () => insertToken('/'),
	});

	const connectionRow = (conn, names, health) => {
		const state = health[conn.id];
		let dot = 'bad';
		if (!state || state.kind === 'starting') dot = 'unknown';
		else if (state.ok) dot = 'ok';
		return {
			label: conn.label || names[conn.connector_id] || conn.name || conn.id,
			dot,
			hint: state && !state.ok ? state.message || '' : '',
			run: () => goPage('mcp'),
		};
	};
	reg.register({
		id: 'connections',
		order: 50,
		icon: ICON.plug,
		label: 'cp.connections',
		emptyKey: 'cp.conn_none',
		hint: () => (brokenConnections ? tw('cp.conn_bad', { n: brokenConnections }) : ''),
		submenu: () =>
			Promise.all([getJson('/connect/catalog'), getJson('/connect/health')]).then(
				([catalogData, healthData]) => {
					const names = {};
					((catalogData && catalogData.catalog) || []).forEach((entry) => {
						names[entry.id] = entry.name;
					});
					const health = (healthData && healthData.health) || {};
					const conns = (catalogData && catalogData.connections) || [];
					const rows = conns.map((conn) => connectionRow(conn, names, health));
					if (rows.length) rows.push({ sep: true });
					rows.push({ label: tw('cp.conn_open'), run: () => goPage('mcp') });
					return rows;
				},
			),
	});

	const listOf = (data, key) => {
		const found = data && (data[key] || data);
		return Array.isArray(found) ? found : [];
	};
	reg.register({
		id: 'partners',
		order: 60,
		icon: ICON.users,
		label: 'cp.partners',
		emptyKey: 'cp.partners_none',
		submenu: () => {
			const where = encodeURIComponent(brain());
			return Promise.all([
				getJson('/agents?prompt=0&brain=' + where),
				getJson('/workflows?brain=' + where),
			]).then(([agentData, workflowData]) => {
				const agents = listOf(agentData, 'agents').filter((agent) => agent && agent.slug);
				const flows = listOf(workflowData, 'workflows').filter(
					(flow) => flow && flow.slug && flow.status === 'active',
				);
				return [
					...agents.map((agent) => ({
						label: agent.name || agent.slug,
						hint: agent.role || '',
						run: () => insertToken('/agent-' + agent.slug + ' '),
					})),
					...flows.map((flow) => ({
						label: flow.name || flow.slug,
						hint: tw('cp.workflow'),
						run: () => insertToken('/workflow-' + flow.slug + ' '),
					})),
				];
			});
		},
	});

	// Picking a file from the brain: a search box inside the menu.
	let searchSeq = 0;
	function brainSearchRows(term) {
		setTimeout(() => mountBrainSearch(term), 0);
		return [{ label: tw('cp.brain_search_hint') }];
	}

	const resultsHtml = (found) => {
		if (found.length === 0) return `<div class="cp-empty">${esc(tw('cp.brain_empty'))}</div>`;
		return found
			.map(
				(file, at) =>
					`<button type="button" class="cp-mi" data-file="${at}">${ICON.file}` +
					`<span class="cp-mi-lbl">${esc(file.name || file.path)}</span>` +
					`<span class="cp-mi-hint">${esc(file.path || '')}</span></button>`,
			)
			.join('');
	};

	// Attach one search hit: resolve it on the server, hand it to the composer, close the menu.
	const pickFile = (file) => {
		const where = encodeURIComponent(brain());
		getJson('/files/resolve?brain=' + where + '&path=' + encodeURIComponent(file.path)).then(
			(resolved) => {
				const composer = attach();
				if (composer && resolved && resolved.ok) {
					composer.addBrainFile(brainAttachment(resolved, file.path, brain()));
				} else if (composer) {
					composer.note(tw('cp.brain_failed'));
				}
				close();
				const box = input();
				if (box) box.focus();
			},
		);
	};

	function mountBrainSearch(term) {
		if (!isOpen()) return;
		const placeholder = esc(tw('cp.brain_search_ph'));
		menu.innerHTML =
			backRow(tw('cp.brain_file')) +
			`<input type="search" class="cp-search" placeholder="${placeholder}" aria-label="${placeholder}">` +
			'<div class="cp-results"></div>';
		const box = menu.querySelector('.cp-search');
		const results = menu.querySelector('.cp-results');
		box.value = term || '';
		box.focus();
		const search = () => {
			const words = box.value.trim();
			searchSeq += 1;
			const mine = searchSeq;
			if (!words) {
				results.innerHTML = '';
				return;
			}
			const url =
				'/files/search?mode=name&limit=20&brain=' +
				encodeURIComponent(brain()) +
				'&q=' +
				encodeURIComponent(words);
			getJson(url).then((data) => {
				if (mine !== searchSeq || !isOpen()) return;
				const found = (data && data.items) || [];
				results.innerHTML = resultsHtml(found);
				results.querySelectorAll('[data-file]').forEach((hit) => {
					hit.addEventListener('click', () => pickFile(found[+hit.getAttribute('data-file')]));
				});
			});
		};
		let timer = 0;
		box.addEventListener('input', () => {
			clearTimeout(timer);
			timer = setTimeout(search, 180);
		});
		if (term) search();
	}

	// Ctrl+U (Cmd+U) attaches a file, but only while the composer can be used: on a page without
	// it, or while Workspace has disabled the + button, the file would land in a composer nobody
	// can see. Typing in another field keeps the browser's own shortcut.
	const onShortcut = (event) => {
		const key = String(event.key || '').toLowerCase();
		const combo = (event.ctrlKey || event.metaKey) && !event.altKey && !event.shiftKey;
		if (key !== 'u' || !combo) return;
		const pb = byId('plusBtn');
		const card = byId('hudVoice');
		if (!pb || pb.disabled || !card || card.offsetParent === null) return;
		const focus = document.activeElement;
		const elsewhere =
			focus &&
			focus !== input() &&
			(focus.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(focus.tagName));
		if (elsewhere) return;
		event.preventDefault();
		if (attach()) attach().pick();
	};

	const MENU_KEYS = {
		ArrowDown: () => focusRow(active + 1),
		ArrowUp: () => focusRow(active - 1),
		Escape: () => {
			close();
			plusButton.focus();
		},
	};

	const init = () => {
		menu = byId('plusMenu');
		plusButton = byId('plusBtn');
		if (!menu || !plusButton) return;
		plusButton.addEventListener('click', (event) => {
			event.stopPropagation();
			if (isOpen()) close();
			else open();
		});
		menu.addEventListener('click', (event) => {
			event.stopPropagation();
			if (event.target.closest('[data-back]')) return showTop();
			const row = event.target.closest('[data-i]');
			if (row) choose(view[+row.getAttribute('data-i')]);
		});
		menu.addEventListener('keydown', (event) => {
			const known = Object.prototype.hasOwnProperty.call(MENU_KEYS, event.key);
			const handler = known && MENU_KEYS[event.key];
			const back = !handler && shouldGoBack(event, !!menu.querySelector('[data-back]'));
			if (!handler && !back) return;
			event.preventDefault();
			(handler || showTop)();
		});
		document.addEventListener('click', (event) => {
			if (isOpen() && !menu.contains(event.target)) close();
		});
		document.addEventListener('keydown', onShortcut);
		// The first count at page load; it is read again each time the menu opens.
		refreshConnHealth();
	};
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
	else init();

	window.NaotaComposerMenu = {
		register: reg.register,
		list: reg.list,
		open,
		close,
		isOpen,
		openItem,
		icon: ICON,
	};
})();
