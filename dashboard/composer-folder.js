/* composer-folder.js
   Lets the user pin a working folder to the open conversation; the server then runs that
   conversation's turns inside it (coding_store binding, POST /coding/session/{sid}/pin).

   The "+" menu gains a "Pin working folder" panel: folders of the brain, a search box, and
   "Browse another folder..." through NaotaFolderPicker. When a folder is pinned, a chip in the
   composer tray shows it; with nothing pinned the chip is absent.

   The pure helpers are exported for the node tests. No em dash anywhere in this file. */
(function () {
	'use strict';

	// Dot folders and the usual dependency or cache folders are never offered.
	const SKIPPED_FOLDER = /^(\.|node_modules$|__pycache__$)/;

	const folderRows = (items, listPath) => {
		const prefix = listPath ? listPath + '/' : '';
		const rows = [];
		for (const item of items || []) {
			if (!item || item.type !== 'dir') continue;
			if (SKIPPED_FOLDER.test(String(item.name || ''))) continue;
			rows.push({
				name: item.name,
				path: item.path || prefix + item.name,
				dirs: Boolean(item.dirs),
			});
		}
		return rows;
	};

	// Hint under a row: the path relative to the brain root ("home" from /files/list).
	const displayPath = (path, home) => {
		const full = String(path || '');
		const root = String(home || '');
		if (!root || !full.startsWith(root + '/')) return full;
		return full.slice(root.length + 1);
	};

	const chipLabel = (name, max) => {
		const text = String(name || '');
		if (text.length <= max) return text;
		return text.slice(0, max - 1) + '\u2026';
	};

	// Request bookkeeping: only the latest request for the conversation still on screen may
	// update the chip. Also holds a pin chosen before the conversation had an id.
	const createPinState = () => {
		let latest = 0;
		let activeSid = '';
		let heldPath = null;
		const api = {
			request(sessionId) {
				activeSid = sessionId;
				latest += 1;
				return latest;
			},
			accept: (ticket, sessionId) => ticket === latest && sessionId === activeSid,
			hold(path) {
				heldPath = path;
			},
			takePending() {
				const path = heldPath;
				heldPath = null;
				return path;
			},
		};
		return api;
	};

	const pureApi = { folderRows, displayPath, chipLabel, createPinState };
	if (typeof module !== 'undefined' && module.exports) module.exports = pureApi;
	if (typeof document === 'undefined') return;

	const tracker = createPinState();
	let folder = null; // the pinned folder as the server reports it, or null
	let insideBrain = false;
	let extraNames = []; // further folders bound earlier, still visible to the prompt
	// A pin chosen on an empty chat waits here until the first message creates a session id.
	let heldPath = null;
	let heldForBrain = '';

	const CLOSE_ICON =
		'<svg class="cp-ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg>';
	const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };

	const tr = (key, vars) => (window.t ? window.t(key, vars) : key);
	const escapeHtml = (value) =>
		String(value == null ? '' : value).replace(/[&<>"]/g, (ch) => ESCAPES[ch]);

	const currentBrain = () => {
		try {
			const sessions = window.NaotaSessions;
			return (sessions && sessions.brain()) || 'brain';
		} catch (err) {
			return 'brain';
		}
	};

	const currentSid = () => {
		try {
			const sessions = window.NaotaSessions;
			return (sessions && sessions.current()) || '';
		} catch (err) {
			return '';
		}
	};

	const folderIcon = () => {
		const menu = window.NaotaComposerMenu;
		return (menu && menu.icon && menu.icon.folder) || '';
	};

	const isNarrow = () =>
		Boolean(window.matchMedia && window.matchMedia('(max-width: 860px)').matches);

	const requestJson = (url, options) => {
		const settings = Object.assign({ credentials: 'same-origin' }, options || {});
		return fetch(url, settings)
			.then((res) => res.json().catch(() => ({})))
			.catch(() => ({ ok: false, error: tr('cp.pin_failed') }));
	};

	const sessionUrl = (id) => '/coding/session/' + encodeURIComponent(id);

	const postPin = (sessionId, path) => {
		const form = new FormData();
		form.append('path', path);
		form.append('brain', currentBrain());
		return requestJson(sessionUrl(sessionId) + '/pin', { method: 'POST', body: form });
	};

	const isAbsolute = (path) => /^([A-Za-z]:[\\/]|\/|\\\\)/.test(String(path || ''));
	const comparable = (path) =>
		String(path || '')
			.replace(/\\/g, '/')
			.replace(/\/+$/, '')
			.toLowerCase();

	// Whether a path lies inside the open brain. Relative paths come from the brain's own list or
	// search, so they do. Absolute paths are compared with an absolute brain path; when the brain is
	// only known by an alias the answer is unknown and the chip raises no warning.
	const isInsideBrain = (path) => {
		if (!isAbsolute(path)) return true;
		const brainPath = currentBrain();
		if (!isAbsolute(brainPath)) return true;
		const target = comparable(path);
		const root = comparable(brainPath);
		return target === root || target.startsWith(root + '/');
	};

	const broadcast = () => {
		try {
			const detail = { sid: currentSid(), folder };
			window.dispatchEvent(new CustomEvent('naota:pinned-folder-changed', { detail }));
		} catch (err) {
			// very old browsers without CustomEvent
		}
	};

	// #cpCtx is the tray above the composer card: the folder chip first, GitHub repos after it.
	// Hidden while empty; .is-two marks a folder and repos together (github-connect.js does the same).
	const updateTray = (tray) => {
		const count = tray.children.length;
		tray.hidden = count === 0;
		tray.classList.toggle('is-two', count > 1);
	};

	const unpinFromChip = () => {
		pin('').then((message) => {
			if (message && window.NaotaAttach) window.NaotaAttach.note(message);
		});
	};

	const createChip = () => {
		const chip = document.createElement('span');
		chip.id = 'pinChip';
		chip.className = 'cp-pin';
		// One group like the repo chip beside it: the name opens the panel, the X at the end unpins.
		chip.addEventListener('click', (event) => {
			event.stopPropagation();
			const target = event.target;
			if (target && target.closest && target.closest('.cp-pin-x')) {
				unpinFromChip();
				return;
			}
			if (window.NaotaComposerMenu) window.NaotaComposerMenu.openItem('folder');
		});
		return chip;
	};

	const chipTitle = () => {
		const lines = [folder.path];
		if (folder.exists === false) lines.push(tr('cp.pin_gone'));
		if (!insideBrain) lines.push(tr('cp.pin_outside'));
		if (extraNames.length) lines.push(tr('cp.pin_extra', { names: extraNames.join(', ') }));
		return lines.join('\n');
	};

	const chipHtml = () => {
		const label = escapeHtml(chipLabel(folder.name, isNarrow() ? 28 : 44));
		const openLabel = escapeHtml(tr('cp.pin_folder') + ': ' + folder.name);
		const unpinLabel = escapeHtml(tr('cp.pin_unpin'));
		// Extra bound folders show as +N rather than being hidden.
		const more = extraNames.length ? `<span class="cp-pin-more">+${extraNames.length}</span>` : '';
		return (
			`<button type="button" class="cp-pin-open" aria-label="${openLabel}">${folderIcon()}<span>${label}</span>${more}</button>` +
			`<button type="button" class="cp-pin-x" title="${unpinLabel}" aria-label="${unpinLabel}">${CLOSE_ICON}</button>`
		);
	};

	const renderChip = () => {
		const tray = document.getElementById('cpCtx');
		if (!tray) return;
		let chip = document.getElementById('pinChip');
		if (!folder) {
			if (chip) chip.remove();
			updateTray(tray);
			return;
		}
		if (!chip) chip = createChip();
		const misplaced = chip.parentElement !== tray || chip.previousElementSibling;
		if (misplaced) tray.insertBefore(chip, tray.firstChild);
		updateTray(tray);
		chip.classList.toggle('cp-pin-gone', folder.exists === false);
		chip.title = chipTitle();
		chip.innerHTML = chipHtml();
	};

	const apply = (view) => {
		folder = (view && view.folder) || null;
		insideBrain = Boolean(view && view.in_brain);
		const extra = view && view.extra_folders;
		extraNames = folder && Array.isArray(extra) ? extra : [];
		renderChip();
		broadcast();
	};

	const forgetHeld = () => {
		heldPath = null;
		heldForBrain = '';
		tracker.takePending();
	};

	const heldView = () => {
		if (!heldPath) return null;
		const lastPart = String(heldPath).split(/[\\/]/).filter(Boolean).pop();
		return {
			folder: { name: lastPart || heldPath, path: heldPath, exists: true },
			in_brain: isInsideBrain(heldPath),
		};
	};

	const refresh = () => {
		const sessionId = currentSid();
		const ticket = tracker.request(sessionId);
		if (!sessionId) {
			// A held pin belongs to the brain it was chosen in.
			if (heldPath && heldForBrain !== currentBrain()) forgetHeld();
			apply(heldView());
			return Promise.resolve();
		}
		// An existing conversation was opened: the pin held for the empty chat no longer applies.
		heldPath = null;
		tracker.takePending();
		const url = sessionUrl(sessionId) + '?brain=' + encodeURIComponent(currentBrain());
		return requestJson(url).then((view) => {
			if (tracker.accept(ticket, sessionId)) apply(view);
		});
	};

	const pin = (path) => {
		const sessionId = currentSid();
		if (!sessionId) {
			forgetHeld();
			heldPath = path || null;
			if (heldPath) {
				heldForBrain = currentBrain();
				tracker.hold(heldPath);
			}
			apply(heldView());
			return Promise.resolve('');
		}
		const ticket = tracker.request(sessionId);
		return postPin(sessionId, path).then((reply) => {
			if (!reply || reply.ok === false) return (reply && reply.error) || tr('cp.pin_failed');
			if (tracker.accept(ticket, sessionId)) apply(reply);
			return '';
		});
	};

	// Called by app.js with the id the first message just created. It waits for the returned
	// promise before sending that first turn, so the turn already runs inside the folder.
	const claimPending = (newSid) => {
		// Without a real session id the held pin stays where it is.
		if (!newSid) return null;
		const sameBrain = heldForBrain === currentBrain();
		const path = tracker.takePending();
		heldPath = null;
		heldForBrain = '';
		// Nothing was held, so the caller can send right away.
		if (!path) return null;
		if (!sameBrain) {
			apply(null);
			return null;
		}
		const ticket = tracker.request(newSid);
		return postPin(newSid, path).then((reply) => {
			if (reply && reply.ok !== false) {
				if (tracker.accept(ticket, newSid)) apply(reply);
				return;
			}
			// The folder is gone or unreadable: drop the chip, explain, and let the turn run in the brain.
			apply(null);
			const reason = (reply && reply.error) || tr('cp.pin_failed');
			if (window.NaotaAttach) window.NaotaAttach.note(reason);
		});
	};

	/* Builds the folder panel for any conversation: the main chat uses the defaults, a team chat
	   (teams.js) passes its own brain, current folder and pin function. Rows with subfolders get a
	   ">" button that goes inside; the name itself pins. Inside a folder the first rows go back and
	   pin the folder being viewed. */
	const makePanel = (options) => {
		const opts = options || {};
		const brainOf = opts.brain || currentBrain;
		const currentOf = opts.current || (() => folder);
		const pinTo = opts.pin || pin;

		return function (box, menuApi) {
			const pinned = currentOf();
			box.innerHTML = panelSkeleton(pinned);
			const search = box.querySelector('.cp-search');
			const results = box.querySelector('.cp-results');
			const errorLine = box.querySelector('.cp-pin-err');
			let shown = [];
			let debounce = 0;
			let loadSeq = 0;
			let brainRoot = '';
			const trail = []; // folders entered so far, as {name, path}
			const here = () => trail[trail.length - 1] || null;

			// Plain rows need no hint; search results also say where they sit in the brain.
			function render(rows, withHint) {
				shown = rows;
				const current = here();
				let top = '';
				if (current) {
					const backName = trail.length > 1 ? trail[trail.length - 2].name : tr('cp.pin_top');
					top =
						`<button type="button" class="cp-mi cp-back" data-back="1"><span class="cp-mi-lbl">\u2039 ${escapeHtml(backName)}</span></button>` +
						`<button type="button" class="cp-mi cp-pin-here" data-pin-here="1">${folderIcon()}<span class="cp-mi-lbl">${escapeHtml(tr('cp.pin_here', { name: current.name }))}</span></button>`;
				}
				if (!rows.length) {
					const emptyKey = current ? 'cp.pin_no_sub' : 'cp.pin_empty';
					results.innerHTML = top + `<div class="cp-empty">${escapeHtml(tr(emptyKey))}</div>`;
					return;
				}
				const body = rows.map((row, idx) =>
					rowHtml(row, idx, withHint ? displayPath(row.path, brainRoot) : ''),
				);
				results.innerHTML = top + body.join('');
			}

			function reload() {
				const query = search.value.trim();
				const seq = ++loadSeq;
				const current = here();
				const brainParam = encodeURIComponent(brainOf());
				let url;
				if (query) {
					url =
						'/files/search?mode=name&only_dirs=true&limit=30&brain=' +
						brainParam +
						'&q=' +
						encodeURIComponent(query);
				} else {
					url = '/files/list?subdirs=1&brain=' + brainParam;
					if (current) url += '&path=' + encodeURIComponent(current.path);
				}
				requestJson(url).then((reply) => {
					if (!query && reply && reply.home) brainRoot = reply.home;
					if (seq !== loadSeq) return;
					render(
						folderRows((reply && reply.items) || [], (reply && reply.path) || ''),
						Boolean(query),
					);
				});
			}

			function finish(message) {
				if (message) {
					errorLine.textContent = message;
					return;
				}
				menuApi.close();
				if (opts.focus) {
					opts.focus();
					return;
				}
				const chatInput = document.getElementById('chatInput');
				if (chatInput) chatInput.focus();
			}

			function openPicker() {
				menuApi.close();
				if (!window.NaotaFolderPicker) return;
				const label = tr('cp.pin_folder');
				window.NaotaFolderPicker.open({
					tieuDe: label,
					nhanDung: label,
					demMd: false,
					brain: brainOf(),
					batDau: pinned && isAbsolute(pinned.path) ? pinned.path : '',
					chon: (path) => pinTo(path),
				});
			}

			function enter(row) {
				trail.push({ name: row.name, path: row.path });
				search.value = '';
				reload();
			}

			box.addEventListener('click', (event) => {
				const button = event.target.closest ? event.target.closest('button') : null;
				if (!button) return;
				const data = button.dataset;
				if (data.unpin) {
					pinTo('').then(finish);
				} else if (data.browse) {
					openPicker();
				} else if (data.back) {
					trail.pop();
					search.value = '';
					reload();
				} else if (data.pinHere) {
					const current = here();
					if (current) pinTo(current.path).then(finish);
				} else if (data.in !== undefined) {
					const row = shown[Number(data.in)];
					if (row) enter(row);
				} else if (data.pin !== undefined) {
					const row = shown[Number(data.pin)];
					if (row) pinTo(row.path).then(finish);
				}
			});
			search.addEventListener('input', () => {
				clearTimeout(debounce);
				debounce = setTimeout(reload, 180);
			});
			search.focus();
			reload();
		};
	};

	const panelSkeleton = (pinned) => {
		// The pinned folder is a plain, non-clickable row; Unpin is a separate button below it.
		const currentBlock = pinned
			? `<div class="cp-mi cp-pin-current" aria-current="true">${folderIcon()}<span class="cp-mi-lbl">${escapeHtml(pinned.name)}</span><span class="cp-mi-hint">${escapeHtml(tr('cp.pin_current'))}</span></div>` +
				`<button type="button" class="cp-mi" data-unpin="1"><span class="cp-mi-lbl">${escapeHtml(tr('cp.pin_unpin'))}</span></button>` +
				'<div class="cp-sep"></div>'
			: '';
		const placeholder = escapeHtml(tr('cp.pin_search_ph'));
		return (
			currentBlock +
			`<input type="search" class="cp-search" placeholder="${placeholder}" aria-label="${placeholder}">` +
			'<div class="cp-results"></div><div class="cp-sep"></div>' +
			`<button type="button" class="cp-mi" data-browse="1">${folderIcon()}<span class="cp-mi-lbl">${escapeHtml(tr('cp.pin_browse'))}</span></button>` +
			'<div class="cp-pin-err" role="status"></div>'
		);
	};

	const rowHtml = (row, idx, hint) => {
		const hintHtml =
			hint && hint !== row.name ? `<span class="cp-mi-hint">${escapeHtml(hint)}</span>` : '';
		const pinButton = `<button type="button" class="cp-mi" data-pin="${idx}">${folderIcon()}<span class="cp-mi-lbl">${escapeHtml(row.name)}</span>${hintHtml}</button>`;
		let enterButton = '';
		if (row.dirs) {
			const openLabel = escapeHtml(tr('cp.pin_open', { name: row.name }));
			enterButton = `<button type="button" class="cp-in" data-in="${idx}" title="${openLabel}" aria-label="${openLabel}">\u203a</button>`;
		}
		return `<div class="cp-row">${pinButton}${enterButton}</div>`;
	};

	const panel = makePanel();

	const init = () => {
		const menu = window.NaotaComposerMenu;
		if (!menu) return;
		menu.register({
			id: 'folder',
			order: 20,
			icon: folderIcon(),
			label: 'cp.pin_folder',
			hint: () => (folder ? chipLabel(folder.name, 18) : ''),
			panel,
		});
		window.addEventListener('naota:sessions-changed', refresh);
		window.addEventListener('resize', renderChip);
		window.addEventListener('naota:i18n', renderChip);
		refresh();
	};

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
	else init();

	window.NaotaPinnedFolder = {
		claimPending,
		current: () => folder,
		refresh,
		pin,
		panelFor: makePanel,
	};
})();
