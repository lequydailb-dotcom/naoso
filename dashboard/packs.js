/* Naota Store page: browse the catalog, install from the Store or from a .zip, pause and uninstall
 * packs, plus the single-plugin .zip install of the Plugins page.
 *
 * Kept out of console.js on purpose: console.js only builds the page frame and then calls
 * window.NaotaPacks.render(el), the same split studio.js and chatbots.js use.
 *
 * Every confirmation screen is drawn from what the server says after opening the file
 * (/packs/inspect, /plugins/inspect). A list written by hand here would drift away from what the
 * installer really does, and it would drift the dangerous way: the owner would read less than
 * what is about to happen.
 */
(function () {
	'use strict';

	// ---- Small helpers ----

	// Dashboard icon set. Never emoji: those render differently on every OS and font.
	const icon = (name, opts) => (window.ic ? window.ic(name, opts) : '');

	const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const escapeHtml = (value) => String(value || '').replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);

	// The node tests load this file through `new Function`, where there is no window.t and where
	// `require` (a module variable) is out of reach, so the main module's require is borrowed. Where
	// this file sits is unknown from there, hence a few candidate paths. A browser has no `process`
	// and simply ends in the catch.
	let viDictionary = null;
	function nodeDictionary() {
		if (viDictionary) return viDictionary;
		viDictionary = {};
		try {
			const load = process.mainModule.require;
			const path = load('path');
			const testDir = path.dirname(process.mainModule.filename);
			const candidates = [
				path.join(process.cwd(), 'dashboard/i18n/vi.json'),
				path.join(testDir, '../../dashboard/i18n/vi.json'),
				path.join(testDir, 'i18n/vi.json'),
			];
			for (const file of candidates) {
				try {
					viDictionary = load(file) || {};
				} catch (e) {
					continue;
				}
				if (Object.keys(viDictionary).length) break;
			}
		} catch (e) {
			/* in a browser there is no process, and no need for it */
		}
		return viDictionary;
	}

	// UI text. In the browser it is window.t (i18n/index.js loads first); under node it is the real
	// Vietnamese sentence from vi.json, so the Store tests can compare what a card actually says.
	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		const text = nodeDictionary()[key];
		if (text == null) return key;
		return String(text).replace(/\{(\w+)\}/g, (whole, name) =>
			vars && vars[name] != null ? String(vars[name]) : whole,
		);
	}

	// The (i) button and its hidden text come from info-tip.js. Without it (node tests) the text is
	// drawn inline instead.
	const infoTip = () => (typeof window !== 'undefined' && window.NaotaInfo) || null;
	function infoButton() {
		const tip = infoTip();
		return tip ? tip.btn(tw('info.more')) : '';
	}
	function infoBlock(html) {
		const tip = infoTip();
		return tip ? tip.body(html) : `<div class="info-body">${html}</div>`;
	}

	// A pack's group name is Vietnamese and doubles as the filter key (`data-kho-nhom`), so it is
	// only translated when drawn (NaotaI18n.catLabel). Names a community pack made up stay as they are.
	function groupLabel(name) {
		const i18n = typeof window !== 'undefined' && window.NaotaI18n;
		if (i18n && typeof i18n.catLabel === 'function') return i18n.catLabel(name);
		return name || '';
	}

	// Pack names and descriptions are maps by language: the UI language first, then English, then
	// whatever exists, so a missing translation shows another language and never an empty line.
	// The language getter is a function and must be called: reading it bare once made every lookup
	// miss and quietly showed English names in the Vietnamese UI.
	function localized(value, fallback) {
		if (!value) return fallback || '';
		if (typeof value === 'string') return value;
		const lang = (window.NaotaI18n && NaotaI18n.lang()) || 'vi';
		return value[lang] || value.en || Object.values(value)[0] || fallback || '';
	}

	function sizeLabel(bytes) {
		const n = Number(bytes || 0);
		if (!n) return '';
		const KB = 1024;
		if (n < KB) return `${n} B`;
		if (n < KB * KB) return `${Math.round(n / KB)} KB`;
		return `${(n / KB / KB).toFixed(1)} MB`;
	}

	const codeList = (names) => names.map((name) => `<code>${escapeHtml(name)}</code>`).join(', ');

	// A network or parse failure comes back as a normal `{ok: false, error}` reply. The symbol lets
	// the one caller that must tell "no answer at all" apart from "the server said no" do so.
	const FETCH_FAILED = Symbol('fetch failed');
	async function fetchJson(url, init) {
		try {
			const response = await fetch(url, init);
			return await response.json();
		} catch (err) {
			return { ok: false, error: String(err), [FETCH_FAILED]: true };
		}
	}

	const postJson = (url, body) =>
		fetchJson(url, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body || {}),
		});

	// The brain open right now. `currentBrainPath` is the global app.js exposes, also used by
	// console.js and chat-render.js, so nobody guesses the brain a second way.
	const currentBrain = () =>
		(typeof currentBrainPath === 'function' ? currentBrainPath() : '') || '';
	const openBrain = () => currentBrain() || 'brain';

	// The open brain as a query string for the Store routes: a pack's assistants and skills live in
	// ONE brain, and the server says so when that is not this one.
	function brainQuery(prefix) {
		const brain = currentBrain();
		return brain ? `${prefix}brain=${encodeURIComponent(brain)}` : '';
	}

	function goToPage(id) {
		const nav = window.Alpine && Alpine.store('nav');
		if (nav && nav.go) nav.go(id);
	}

	// ---- Dialog pieces ----

	const DIALOG_ID = 'packModal';

	function closeDialog() {
		const overlay = document.getElementById(DIALOG_ID);
		if (!overlay) return;
		overlay.classList.remove('open');
		overlay.onclick = null;
	}

	// One overlay serves every dialog of the page. `sheet` is the install-flow look: a centred card
	// on a computer, a sheet sliding up on a phone. CSS draws it; this only sets the classes.
	function openDialog(inner, sheet) {
		let overlay = document.getElementById(DIALOG_ID);
		if (!overlay) {
			overlay = document.createElement('div');
			overlay.id = DIALOG_ID;
			document.body.appendChild(overlay);
		}
		// The class list is replaced, not extended: a dialog opened right after another must not keep
		// the previous one's variant.
		overlay.className = sheet ? 'mp-overlay open pkm-lop' : 'mp-overlay open';
		const handle = sheet ? '<div class="pkm-nam"></div>' : '';
		overlay.innerHTML = `<div class="${sheet ? 'mp-box pkm' : 'mp-box'}">${handle}${inner}</div>`;
		overlay.querySelectorAll('[data-act="close"]').forEach((btn) => (btn.onclick = closeDialog));
		// A click on the backdrop closes, as every phone sheet does. Safe, because closing only ever
		// cancels: no path treats "closed" as "agreed".
		overlay.onclick = (ev) => {
			if (ev.target === overlay) closeDialog();
		};
		return overlay;
	}

	// Header of an install dialog. Callers pass HTML that is already escaped, since some insert <code>.
	function dialogHeader(item, titleHtml, subHtml) {
		const sub = subHtml ? `<div class="pkm-phu">${subHtml}</div>` : '';
		const closeTitle = escapeHtml(tw('common.close'));
		return (
			`<div class="pkm-dau">${item ? avatarHtml(item) : ''}` +
			`<div class="pkm-chu"><div class="pkm-ten">${titleHtml}</div>${sub}</div>` +
			`<button class="mp-x" data-act="close" title="${closeTitle}">${icon('x')}</button></div>`
		);
	}

	// Coloured callout used all over the install flow: tone is do (red), vang (amber) or tin (info).
	function warnBox(tone, iconName, titleHtml, bodyHtml, extraHtml) {
		return (
			`<div class="pkm-canh ${tone}"><div class="pkm-canh-tieu">${icon(iconName)}${titleHtml}</div>` +
			`<div>${bodyHtml}</div>${extraHtml || ''}</div>`
		);
	}

	// One cell of the "what is in this file" table. A question with no answer gets no cell at all.
	function factCell(label, valueHtml, noteHtml, wide) {
		const note = noteHtml ? `<div class="pkm-o-phu">${noteHtml}</div>` : '';
		return `<div class="${wide ? 'pkm-o rong' : 'pkm-o'}"><div class="pkm-o-nhan">${label}</div>${valueHtml}${note}</div>`;
	}

	const fileFact = (d) =>
		factCell(
			tw('store.inspect.file'),
			`<div class="pkm-o-gt">${escapeHtml(d.filename || tw('store.inspect.file_fallback'))}` +
				` <span class="nhe">· ${sizeLabel(d.size)}</span></div>`,
		);
	const shaFact = (d) =>
		factCell(
			tw('store.inspect.sha'),
			`<div class="pkm-o-ma">${escapeHtml((d.sha256 || '').slice(0, 20))}…</div>`,
			tw('store.inspect.sha_note'),
		);

	// On/off switch drawn as a button with aria-pressed.
	function switchButton(id, on, titleHtml, noteHtml) {
		return (
			`<button class="pkm-gat" id="${id}" type="button" aria-pressed="${on ? 'true' : 'false'}">` +
			`<span><span class="pkm-gat-t">${titleHtml}</span><span class="pkm-gat-s">${noteHtml}</span></span>` +
			'<span class="pkm-cong"><span></span></span></button>'
		);
	}
	const isPressed = (btn) => btn.getAttribute('aria-pressed') === 'true';
	function flipPressed(btn) {
		const on = !isPressed(btn);
		btn.setAttribute('aria-pressed', on ? 'true' : 'false');
		return on;
	}

	const warnNotice = (html) =>
		`<div class="conn-guide" style="border-left:3px solid var(--warn,#e0a33e);padding-left:10px;margin-bottom:12px">${html}</div>`;

	function showBusy(title, line) {
		openDialog(
			dialogHeader(null, escapeHtml(title), '') +
				`<div class="pkm-danh"><div class="pkm-quay"></div><div>${escapeHtml(line)}</div></div>`,
			true,
		);
	}

	// A failure shows one red box saying what went wrong, plus the stage when the server gave one.
	// `retry` leads back to picking another file; without it the owner has to close and start over.
	// A server reply that is missing or not ok becomes the error dialog (its own message when it
	// sent one, else `fallback`). True means the caller should stop there.
	function reportRefusal(reply, title, fallback, retry) {
		if (reply && reply.ok) return false;
		showError(title, (reply && reply.error) || fallback, reply && reply.stage, retry);
		return true;
	}

	function showError(title, message, stage, retry) {
		const stageNote = stage
			? `<div class="pkm-o-phu">${tw('store.err.stage', { buoc: escapeHtml(stage) })}</div>`
			: '';
		const retryButton = retry
			? `<button class="mp-btn" id="pkLai">${tw('store.pick_other_file')}</button>`
			: '';
		openDialog(
			dialogHeader(null, escapeHtml(title), '') +
				`<div class="pkm-than">${warnBox('do', 'triangle-alert', tw('store.err.title'), escapeHtml(message), stageNote)}</div>` +
				`<div class="pkm-chan">${retryButton}<button class="mp-btn primary" data-act="close">${tw('common.close')}</button></div>`,
			true,
		);
		const again = document.getElementById('pkLai');
		if (again) again.onclick = retry;
	}

	// Shared yes/no question, resolving to a boolean. The browser's confirm() cannot break lines,
	// bold a word or list what is about to go, and on a phone it is a tiny system box people tap OK
	// on by reflex. Removing a service with live connections deserves a question one can read.
	function hoi(o) {
		return new Promise((resolve) => {
			let answered = false;
			const answer = (value) => {
				closeDialog();
				if (answered) return;
				answered = true;
				resolve(value);
			};
			const danger = o.mau === 'do';
			const head = o.icon ? { id: o.id || '', name: o.ten, icon: o.icon } : null;
			const title = escapeHtml(o.canhTieu || tw('store.confirm.title'));
			const box = warnBox(o.mau || 'vang', danger ? 'triangle-alert' : 'info', title, o.than || '');
			const overlay = openDialog(
				dialogHeader(head, escapeHtml(o.tieu), o.phu ? escapeHtml(o.phu) : '') +
					`<div class="pkm-than">${box}${o.themHtml || ''}</div>` +
					'<div class="pkm-chan">' +
					`<button class="mp-btn" id="pkHoiKhong">${escapeHtml(o.khong || tw('common.cancel'))}</button>` +
					`<button class="mp-btn ${danger ? 'danger' : 'primary'}" id="pkHoiCo">${escapeHtml(o.co || tw('store.confirm.yes'))}</button></div>`,
				true,
			);
			// Cancel holds the focus: an Enter pressed out of habit must never mean "yes, remove it".
			const cancel = document.getElementById('pkHoiKhong');
			cancel.focus();
			cancel.onclick = () => answer(false);
			document.getElementById('pkHoiCo').onclick = () => answer(true);
			overlay
				.querySelectorAll('[data-act="close"]')
				.forEach((btn) => (btn.onclick = () => answer(false)));
			overlay.onclick = (ev) => {
				if (ev.target === overlay) answer(false);
			};
		});
	}

	// ---- Kinds of capability: the Store tabs ----
	//
	// Key order is the tab order on screen, from what people grasp fastest (assistants) to the most
	// technical (connections). Each icon is the sidebar icon of the matching page (console.js
	// VIEW_ICON), so a kind is recognised by a picture already seen every day. `nhan` holds a
	// dictionary key, not text: this table is built when the file loads, before the dictionary
	// arrives, so the text is looked up at drawing time.
	//
	// `bundle` (a pack of several kinds, also where an unknown kind lands) only gets a tab while the
	// catalog holds one. Without any tab the CRM bundle once could not be found on this page at all.
	// `repo` lists every entry that follows its author's GitHub repo, whatever its kind, and `all`
	// (the owner asked for one tab with everything, easy to search) always comes first.
	const LOAI = {
		agent: { nhan: 'store.kind.agent', icon: 'bot', trang: 'workspace' },
		skill: { nhan: 'store.kind.skill', icon: 'puzzle', trang: 'skills' },
		workflow: { nhan: 'store.kind.workflow', icon: 'workflow', trang: 'workspace' },
		tool: { nhan: 'store.kind.tool', icon: 'toolbox', trang: 'plugins' },
		connector: { nhan: 'store.kind.connector', icon: 'plug', trang: 'mcp' },
		bundle: { nhan: 'store.kind.bundle', icon: 'package', trang: '' },
		repo: { nhan: 'store.kind.repo', icon: 'git-branch', trang: '' },
		all: { nhan: 'store.kind.all', icon: 'package', trang: '' },
	};
	const REAL_KINDS = ['agent', 'skill', 'workflow', 'tool', 'connector'];
	const followsUpstream = (pack) => !!(pack && pack.upstream && pack.upstream.repo);

	function inTab(pack, tab) {
		if (tab === 'all') return true;
		if (tab === 'repo') return followsUpstream(pack);
		return (pack.kind || 'bundle') === tab;
	}

	// Tabs for this catalog in screen order: All first, Recommended only when something follows an
	// upstream repo, the five kinds, then Bundle only when the catalog has one.
	function tabKinds(packs) {
		const tabs = ['all'];
		if (packs.some(followsUpstream)) tabs.push('repo');
		tabs.push(...REAL_KINDS);
		if (packs.some((pack) => inTab(pack, 'bundle'))) tabs.push('bundle');
		return tabs;
	}

	// Filter keys of the group column. They stay Vietnamese on purpose: they double as
	// `data-kho-nhom` values and as the catalog's own group names; only their labels go through tw().
	const GROUP_ALL = 'Tất cả';
	const GROUP_INSTALLED = 'Đã cài';
	const GROUP_UPDATES = 'Có bản mới';
	const GROUP_COMMUNITY = 'Cộng đồng';
	const GROUP_OTHER = 'Khác';

	// ---- Page state ----

	// Size cap of a .zip, as the server reports it (`max_mb` of /packs). Kept here so the file dialog
	// says the right number even when it reopens after an error, with no reply at hand.
	let maxZipMb = 25;
	// Where installs land on disk (`dir` of /packs), told behind the (i) of the .zip dialog.
	let installDir = '';

	// One-shot intentions of the click that opened the Store (`moKho`): the kind tab, the search
	// words, and "show only packs with an update". The page reads them once and clears them, so a
	// later visit from the sidebar does not inherit a filter nobody remembers setting.
	let pendingKind = '';
	let pendingSearch = '';
	let _openUpdatesNext = false;

	// The page that sent the owner here, for the back button. Two variables, because they live for
	// different spans: `pendingBackPage` belongs to one click and `sessionBackPage` to the whole
	// visit. The page redraws itself after every install, uninstall or toggle, so the visit's value
	// must survive those, yet a later visit from the sidebar must not show "Back to Skills" pointing
	// at a page the owner never came from.
	let pendingBackPage = null;
	let sessionBackPage = null;

	// ---- Consent screen before an install, drawn only from the inspect reply ----

	// "2 assistants, 1 skill": what the pack adds to the brain.
	const VAULT_KEYS = {
		agents: 'store.vault.agents',
		workflows: 'store.vault.workflows',
		skills: 'store.vault.skills',
	};
	function vaultSummary(vault) {
		const lists = vault || {};
		return Object.entries(VAULT_KEYS)
			.filter(([field]) => (lists[field] || []).length)
			.map(([field, key]) => tw(key, { count: lists[field].length }));
	}

	// A pack channel talks to customers under the shop's name, so before the code warning the owner
	// reads what it may do, one plain line per power.
	function channelBox(names) {
		const powers = [
			tw('store.inspect.channel.inbox'),
			tw('store.inspect.channel.customers'),
			tw('store.inspect.channel.webhook'),
			tw('store.inspect.channel.code'),
		];
		const title = tw('store.inspect.channel.title', { name: codeList(names) });
		const items = powers.map((line) => `<li>${line}</li>`).join('');
		return (
			`<div class="pkm-canh vang"><div class="pkm-canh-tieu">${icon('inbox')}${title}</div>` +
			`<ul class="pkm-ds">${items}</ul></div>`
		);
	}

	// The warning for a pack that runs code cannot be folded and is not softened. `permissions` in a
	// manifest is only the author's claim, and `min_mode` limits what the MODEL may call, not what the
	// code may do. (The old "type the pack id" box is gone: the owner found it added a mechanical step
	// to every update without making anyone read more carefully.)
	const CODE_FILES_SHOWN = 12;
	function codeWarning(pyFiles) {
		let fileNote = '';
		if (pyFiles.length) {
			const hidden = pyFiles.length - CODE_FILES_SHOWN;
			const more = hidden > 0 ? ' ' + tw('store.inspect.code.more', { count: hidden }) : '';
			const listed = codeList(pyFiles.slice(0, CODE_FILES_SHOWN));
			fileNote = `<div class="pkm-o-phu">${tw('store.inspect.code.files')} ${listed}${more}</div>`;
		}
		return warnBox(
			'do',
			'triangle-alert',
			tw('store.inspect.code.title'),
			tw('store.inspect.code.body'),
			fileNote,
		);
	}

	// The reading order is fixed, because this is the one screen where the owner lets foreign code
	// into their server: which pack, which file and fingerprint, what it touches, the warnings, and
	// only then the buttons.
	//
	// `backToPicker` returns to the file picker; an install from the Store has none, and the footer
	// then offers Cancel instead of "Pick another file".
	//
	// `opts` serves entry points outside the Store page, such as "Zalo was just linked, install the
	// Zalo pack": `batSan` starts the switch on (the owner just wired that very service, and a pack
	// left off would do nothing), `sauKhiCai(result)` replaces redrawing the Store into `el`.
	function showConsent(d, el, backToPicker, opts) {
		opts = opts || {};
		const runsCode = d.tier === 'code';
		// The switch follows the pack's tier, not a constant. Code: off, look at the files before letting
		// them run. Data only: on, since such a pack runs nothing, and one left off after install was a
		// real trap (a dead connection, the right pack installed, and nothing happened).
		const startOn = !runsCode || !!opts.batSan;
		const pyFiles = d.py_files || [];
		const connectors = d.connectors || [];
		// Inbox channels the pack adds, by file stem: "channels/zernio.py" becomes "zernio".
		const channelNames = (d.channels || []).map((file) =>
			String(file).replace(/^.*\//, '').replace(/\.py$/, ''),
		);
		const brainItems = vaultSummary(d.vault);

		const facts = [
			fileFact(d),
			shaFact(d),
			connectors.length
				? factCell(
						tw('store.inspect.add_conn'),
						`<div class="pkm-o-gt">${tw('store.inspect.conn_count', { count: connectors.length })} ${codeList(connectors)}</div>`,
						tw('store.inspect.conn_note'),
						true,
					)
				: '',
			// How name clashes and uninstall are handled sits behind the (i) on the label.
			brainItems.length
				? factCell(
						tw('store.inspect.add_vault') + infoButton(),
						`<div class="pkm-o-gt">${brainItems.join(', ')}</div>` +
							infoBlock(escapeHtml(tw('store.inspect.vault_note'))),
						'',
						true,
					)
				: '',
		].join('');

		const notices = [];
		if (d.da_cai) {
			const ver = `<b>${escapeHtml(d.da_cai.version || '?')}</b>`;
			notices.push(
				warnBox(
					'vang',
					'info',
					tw('store.inspect.already.title'),
					tw('store.inspect.already.body', { ver }),
				),
			);
		}
		// A security fix that declares `replaces` removes the old pack and takes over its plugin data;
		// the owner has to see which pack goes.
		if (Array.isArray(d.replaces) && d.replaces.length) {
			const body = tw('store.inspect.replaces.body', { ids: codeList(d.replaces) });
			notices.push(warnBox('vang', 'info', tw('store.inspect.replaces.title'), body));
		}
		if (d.warning) {
			notices.push(
				warnBox('vang', 'info', tw('store.inspect.skipped.title'), escapeHtml(d.warning)),
			);
		}
		// Not reviewed by the Store owner: not blocked (whom to trust is the installer's choice), but said.
		if (d._tin && d._tin.verified === false) {
			notices.push(
				warnBox(
					'vang',
					'info',
					tw('store.inspect.community.title'),
					tw('store.inspect.community.body'),
				),
			);
		}
		if (channelNames.length) notices.push(channelBox(channelNames));
		if (runsCode) notices.push(codeWarning(pyFiles));

		const title =
			escapeHtml(localized(d.name, d.id)) +
			(d.version ? `<span class="pkm-ver">v${escapeHtml(d.version)}</span>` : '');
		const byline =
			d.author && d.author.name
				? ' · ' + tw('store.inspect.author', { ten: escapeHtml(d.author.name) })
				: '';
		const description = localized(d.description);
		const enableNote = startOn
			? tw('store.inspect.enable.on_note')
			: tw('store.inspect.enable.off_note');
		const leftButton = backToPicker
			? `<button class="mp-btn" id="pkKhac">${tw('store.pick_other_file')}</button>`
			: `<button class="mp-btn" data-act="close">${tw('common.cancel')}</button>`;

		openDialog(
			dialogHeader(d, title, `<code>${escapeHtml(d.id)}</code>${byline}`) +
				'<div class="pkm-than">' +
				(description ? `<p class="pkm-mota">${escapeHtml(description)}</p>` : '') +
				`<div class="pkm-bang">${facts}</div>` +
				notices.join('') +
				switchButton('pkBat', startOn, tw('store.inspect.enable.title'), enableNote) +
				'</div>' +
				`<div class="pkm-chan"><span class="mp-note" id="pkNote"></span>${leftButton}` +
				`<button class="mp-btn primary" id="pkCai">${tw('store.inspect.install_btn')}</button></div>`,
			true,
		);

		// The LEFT button takes the focus: Enter by habit must not mean "install foreign code".
		const left = document.querySelector('#packModal .pkm-chan .mp-btn');
		if (left) left.focus();
		const otherFile = document.getElementById('pkKhac');
		if (otherFile) otherFile.onclick = backToPicker;
		const enableSwitch = document.getElementById('pkBat');
		enableSwitch.onclick = () => flipPressed(enableSwitch);
		const note = document.getElementById('pkNote');
		document.getElementById('pkCai').onclick = async () => {
			note.textContent = tw('store.installing');
			const result = await postJson('/packs/install', {
				staging_id: d.staging_id,
				consent_sha256: d.sha256,
				enable: isPressed(enableSwitch),
				source: d.source || { kind: 'zip' },
				brain: openBrain(),
			});
			if (!result || !result.ok) {
				note.textContent = (result && result.error) || tw('store.install_failed');
				return;
			}
			closeDialog();
			if (typeof opts.sauKhiCai === 'function') opts.sauKhiCai(result);
			else redrawPage(el);
			announceRenames(d, result);
		};
	}

	// The brain already held an item of the same name (the owner edited the pack's copy, removed the
	// pack and installed it again), so the pack's copy went in under a new name. Say which, or the
	// owner looks for the old name on the Partners page and concludes the install did nothing.
	function announceRenames(d, result) {
		const renamed = ((result && result.vault) || {}).doi_ten || [];
		if (!renamed.length) return;
		const rows = renamed
			.map((item) => {
				const names = {
					goc: `<code>${escapeHtml(item.goc || '')}</code>`,
					moi: `<code>${escapeHtml(item.slug || '')}</code>`,
				};
				return `<li>${tw('store.installed_renamed.row', names)}</li>`;
			})
			.join('');
		openDialog(
			dialogHeader(
				d,
				escapeHtml(tw('store.installed_renamed.title')),
				escapeHtml(localized(d.name, d.id)),
			) +
				`<div class="pkm-than"><p class="pkm-mota">${escapeHtml(tw('store.installed_renamed.body'))}</p><ul>${rows}</ul></div>` +
				`<div class="pkm-chan"><button class="mp-btn primary" data-act="close">${tw('common.close')}</button></div>`,
			true,
		);
	}

	// From the Store or from a link, the download stops at the INSPECT step and opens the very same
	// consent screen as an uploaded file: same things to read, same fingerprint check. The road from
	// the Store must never be shorter than the road from a file.
	async function installFromUrl(el, url, expectSha, catalogEntry, opts) {
		showBusy(tw('store.downloading.title'), tw('store.downloading.body'));
		const d = await postJson('/packs/install-url', { url, expect_sha256: expectSha || '' });
		if (reportRefusal(d, tw('store.install_from_store'), tw('store.download_failed'))) return;
		d._tin = catalogEntry || null;
		showConsent(d, el, null, opts);
	}

	// Opens the consent screen of ONE Store pack by id, from any page. First user: after the Zalo QR
	// the app offers `naota.zalo`, since the extra Zalo tools moved out to the Store. It goes through
	// the regular Store install (download, inspect, show the code, check the fingerprint); there is
	// no shortcut that installs without this screen.
	//
	// Returns "da_cai" (installed and on: nothing opened), "da_tat" (installed but paused: turning it
	// back on is the owner's call on the Store page), "khong_co" (not in the Store), "need_password",
	// or "mo" once the screen is open.
	async function caiGoiKho(id, opts) {
		opts = opts || {};
		const catalog = await fetchJson('/packs/store' + brainQuery('?'));
		// No sign-in password yet: say that, rather than "not found".
		if (catalog && catalog.need_password) return 'need_password';
		const packs = (catalog && catalog.packs) || [];
		const pack = packs.find((p) => p && p.id === id && p.nguon !== 'app');
		if (!pack || !pack.download || !pack.download.url) return 'khong_co';
		if (pack.installed) return pack.enabled === false ? 'da_tat' : 'da_cai';
		const el = opts.el || document.createElement('div');
		await installFromUrl(el, pack.download.url, pack.download.sha256, pack, opts);
		return 'mo';
	}

	// ---- Removing a connector that ships with the app ----
	//
	// Three steps, all needed: ask the server what would stop (`plan`), ask the OWNER a readable
	// question, and only then remove. This once removed straight away whenever the connector had no
	// connection yet, so one stray tap on the small x of a card made a service vanish with no
	// question. Both the Store card and the x on the Connections page call this, because two doors
	// to one action must ask exactly the same thing, which is why it is exported.
	async function goApp(name, id) {
		const plan = await postJson('/connect/core-toggle', { id, off: true, plan: true });
		if (!plan || !plan.ok) {
			return { ok: false, error: (plan && plan.error) || tw('store.conn.read_failed') };
		}
		const live = plan.connections || [];
		const liveNames = `<b>${live.map((c) => escapeHtml(c.label)).join(', ')}</b>`;
		const agreed = await hoi({
			tieu: tw('store.conn.remove_title', { ten: name }),
			mau: 'do',
			co: tw('proj.remove_short'),
			khong: tw('store.conn.keep'),
			canhTieu: live.length
				? tw('store.conn.will_stop', { count: live.length })
				: tw('store.conn.sure'),
			than: live.length
				? tw('store.conn.stop_body', { ten: liveNames })
				: tw('store.conn.gone_body'),
		});
		if (!agreed) return { ok: false, huy: true };
		const done = await postJson('/connect/core-toggle', { id, off: true, confirm: true });
		return {
			ok: !!(done && done.ok),
			error: (done && done.error) || tw('store.conn.remove_failed'),
		};
	}

	// ---- Card avatar ----
	//
	// A real icon first (bundled connectors all have a logo). Otherwise the kind's icon on a tile
	// tinted by id: the grid is recognised row by row before any text is read, and neighbouring cards
	// still differ. Bold two-letter tiles ("Su", "LP") were tried and judged ugly and meaningless.
	const AVATAR_COLORS = [
		'#2563eb',
		'#e8590c',
		'#0f766e',
		'#16a34a',
		'#7c3aed',
		'#0891b2',
		'#ca8a04',
		'#dc2626',
		'#0d9488',
		'#db2777',
	];

	function colorFor(id) {
		const hash = String(id)
			.split('')
			.reduce((acc, ch) => (acc * 31 + ch.charCodeAt(0)) >>> 0, 0);
		return AVATAR_COLORS[hash % AVATAR_COLORS.length];
	}

	// Order as in console.js iconInner: an image path or URL (brand logo) becomes <img>, a Lucide
	// name becomes an SVG, an agent gets the same portrait as on the Partners page (NaotaAvatar), and
	// everything else the icon of its kind. `icon()` does not understand paths by itself, which is
	// why the <img> branch exists: without it every brand logo showed as a question mark.
	function avatarHtml(item) {
		const src = String((item && item.icon) || '');
		if (/^(https?:|\/)/.test(src)) {
			return `<div class="kho-ava kho-ava-img"><img src="${escapeHtml(src)}" alt="" loading="lazy"></div>`;
		}
		const kind = (item && item.kind) || 'bundle';
		const portraits = typeof window !== 'undefined' && window.NaotaAvatar;
		if (kind === 'agent' && portraits && portraits.html && window.NaotaPet) {
			try {
				return `<div class="kho-ava kho-ava-agent">${portraits.html({ slug: item.id || '' }, 40)}</div>`;
			} catch (e) {
				/* mascot library not ready: use the kind icon below */
			}
		}
		const knownIcon = src && window.Icons && window.Icons.has && window.Icons.has(src);
		const iconName = knownIcon ? src : (LOAI[kind] || LOAI.bundle).icon;
		return `<div class="kho-ava kho-ava-ic" style="--kho-mau:${colorFor(item.id)}">${icon(iconName)}</div>`;
	}

	// ---- Cards ----

	// An installed pack whose Store version differs. One shared test feeds the button, the card, the
	// counters and the filter; when it lived only inside the button, nothing else in the UI knew an
	// update existed. It compares with "differs", not "is greater", on purpose: the Store is the
	// source of truth, so a version PULLED back (the new one broke) must be reachable too. Bundled
	// connectors never count, they are not downloaded from anywhere.
	function coBanMoi(pack) {
		if (!pack || pack.nguon === 'app' || !pack.installed) return false;
		const running = pack.installed_version;
		return !!(running && pack.version && running !== pack.version);
	}

	// The card's main button. The cases do different things underneath: a Store item installs by
	// download plus consent and uninstalls through the pack uninstaller, while a bundled connector
	// downloads nothing and "remove" only writes it into the removed list (`core_off`). Files in
	// system/ are never touched: read-only under Docker and overwritten by git pull on a native
	// install. Mixing the two removes the wrong thing or nothing.
	function nutThe(pack) {
		const primary = 'kho-btn kho-btn-chinh';
		const removal = 'kho-btn kho-btn-go';
		if (pack.nguon === 'app') {
			if (pack.installed)
				return { nhan: tw('store.btn.remove_from_naota'), lop: removal, act: 'coreoff' };
			return { nhan: tw('store.btn.reinstall'), lop: primary, act: 'coreon' };
		}
		if (coBanMoi(pack)) {
			return {
				nhan: tw('store.btn.update_to', { ver: escapeHtml(pack.version) }),
				lop: primary,
				act: 'cai',
			};
		}
		if (pack.installed) {
			// Installed for another brain with nothing of it in this one: offer to add it here too.
			if (pack.add_to_brain)
				return { nhan: tw('store.btn.add_to_brain'), lop: primary, act: 'addbrain', tat: true };
			return { nhan: tw('store.btn.uninstall'), lop: removal, act: 'go', tat: true };
		}
		return { nhan: tw('store.btn.install'), lop: primary, act: 'cai' };
	}

	function statusLine(iconName, html, extraClass) {
		return `<div class="kho-daicai${extraClass ? ' ' + extraClass : ''}">${icon(iconName)} ${html}</div>`;
	}

	// Installed for the machine, but the assistants and skills are only in another brain.
	function otherBrainLine(pack) {
		if (!pack.items_brain) return '';
		return statusLine(
			'info',
			tw('store.items_other_brain', { brain: escapeHtml(pack.items_brain) }),
		);
	}

	// Status under the description. With an update it gives BOTH numbers: "what am I running" and
	// "what does the Store have" are separate questions, and both are needed to decide.
	function installedLine(pack) {
		if (!pack.installed) {
			// The owner deleted the pack's agents in the app, so it no longer counts as installed: say
			// why the card offers Install again.
			return pack.removed_from_brain ? statusLine('info', tw('store.removed_from_brain')) : '';
		}
		let line;
		if (pack.nguon === 'app' || !pack.installed_version) {
			line = statusLine('check', tw('store.installed_here'));
		} else if (coBanMoi(pack)) {
			const versions = { cai: escapeHtml(pack.installed_version), kho: escapeHtml(pack.version) };
			line = statusLine('arrow-up', tw('store.running_store_has', versions), 'moi');
		} else {
			line = statusLine(
				'check',
				tw('store.installed_latest', { ver: escapeHtml(pack.installed_version) }),
			);
		}
		return line + otherBrainLine(pack);
	}

	// "Follows its author" line: the GitHub repo as a link and the day the Store last took a version
	// from it. The repo is a plain owner/name, validated server-side.
	function upstreamLine(pack) {
		if (!followsUpstream(pack)) return '';
		const { repo, synced } = pack.upstream;
		const link =
			`<a href="https://github.com/${escapeHtml(repo)}" target="_blank" rel="noopener noreferrer">` +
			`${escapeHtml(repo)}</a>`;
		const when = synced ? ' · ' + escapeHtml(tw('store.upstream_synced', { ngay: synced })) : '';
		return `<div class="prov-meta kho-goc">${icon('git-branch')} ${tw('store.upstream_follows')} ${link}${when}</div>`;
	}

	// One Store card. `showKind`: only the All tab asks the card to name its kind, the one place the
	// open tab does not already say it.
	function theKho(pack, showKind) {
		const kindInfo = LOAI[pack.kind] || LOAI.bundle;
		const button = nutThe(pack);
		const id = escapeHtml(pack.id);
		// No version here for an installed pack: this line shows the STORE's number, which on an
		// outdated install told the owner they ran the new version. The installed line tells the
		// version story, in one place, with both numbers.
		const meta = [
			pack.id,
			pack.installed || !pack.version ? '' : 'v' + pack.version,
			(pack.author && pack.author.name) || '',
		]
			.filter(Boolean)
			.map(escapeHtml)
			.join(' · ');
		// At most three lines of description and an ellipsis; a long one also gets the (i) holding
		// the full text.
		const description = localized(pack.description);
		const isLong = description.length > 90;
		// Chips: no kind chip (the tab says it) and no official/community chip (community packs have
		// their own filter and their own warning at install). Of the tier only the exception shows:
		// "runs code". A pack with no group already shows its kind in the group chip, not twice.
		const kindLabel = escapeHtml(tw(kindInfo.nhan));
		const chips =
			(pack.tier === 'code' ? `<span class="kho-chip-ma">${tw('store.tier.code')}</span>` : '') +
			(showKind === true && pack.nhom ? `<span class="kho-nhom">${kindLabel}</span>` : '') +
			`<span class="kho-nhom">${escapeHtml(pack.nhom ? groupLabel(pack.nhom) : tw(kindInfo.nhan))}</span>`;
		// Pausing an installed pack is not uninstalling it: people need it while a pack is being a
		// nuisance and they do not want to lose its setup yet.
		const pause = button.tat
			? `<button class="kho-btn kho-btn-phu" data-kho-act="tat" data-kho-id="${id}">${pack.enabled === false ? tw('cb.bat') : tw('cb.tat')}</button>`
			: '';
		return [
			`<div class="cat-card kho-the" data-loai="${escapeHtml(pack.kind || 'bundle')}"`,
			` data-nhom="${escapeHtml(pack.nhom || '')}" data-ng="${pack.verified ? '1' : '0'}">`,
			`<div class="kho-dau">${avatarHtml(pack)}<span class="kho-chips">${chips}</span></div>`,
			`<div class="kho-ten">${escapeHtml(localized(pack.name, pack.id))}${isLong ? infoButton() : ''}</div>`,
			`<div class="cat-desc kho-mo-ta">${escapeHtml(description)}</div>`,
			isLong ? infoBlock(escapeHtml(description)) : '',
			`<div class="prov-meta">${meta}</div>`,
			upstreamLine(pack),
			installedLine(pack),
			`<div class="kho-nut">${pause}`,
			`<button class="${button.lop}" data-kho-act="${button.act}" data-kho-id="${id}">${button.nhan}</button>`,
			backButton(pack),
			'</div>',
			'</div>',
		].join('');
	}

	// "Back to <version>": the version that ran before the last update stays on the machine
	// (pack_rollback.py). Pressed again after going back, the same button goes forward.
	function backButton(pack) {
		if (!pack.installed || !pack.previous_version || pack.nguon === 'app') return '';
		return (
			`<button class="kho-btn kho-btn-phu" data-kho-act="back" data-kho-id="${escapeHtml(pack.id)}"` +
			` title="${escapeHtml(tw('store.btn.back_hint'))}">` +
			escapeHtml(tw('store.btn.back_to', { ver: pack.previous_version })) +
			'</button>'
		);
	}

	// ---- Store grid ----

	// Every tab, group or page click only redraws from the catalog already loaded: no network call.
	const store = { catalog: null, kind: 'all', group: GROUP_ALL, page: 1, query: '', sort: '' };

	// Sort orders that need no server (install counts and stars would). The choice is a per-device
	// convenience, so it sits in localStorage and the page works without it.
	const SORT_LABELS = {
		'de-xuat': 'store.sort.recommended',
		'moi': 'store.sort.recent',
		'ten': 'store.sort.name',
	};
	const SORT_STORAGE_KEY = 'naota.kho.sap';
	function savedSort() {
		try {
			const value = localStorage.getItem(SORT_STORAGE_KEY);
			return SORT_LABELS[value] ? value : 'de-xuat';
		} catch (e) {
			return 'de-xuat';
		}
	}

	// Stable sort: ties keep the catalog order, which is how the Store owner lays it out.
	// Recommended puts packs that follow their author's repo first.
	function sortPacks(list, mode) {
		let compare = (a, b) => Number(followsUpstream(b.pack)) - Number(followsUpstream(a.pack));
		if (mode === 'moi') {
			compare = (a, b) => String(b.pack.updated || '').localeCompare(String(a.pack.updated || ''));
		} else if (mode === 'ten') {
			const nameOf = (row) => localized(row.pack.name, row.pack.id);
			compare = (a, b) => nameOf(a).localeCompare(nameOf(b), 'vi');
		}
		const rows = list.map((pack, pos) => ({ pack, pos }));
		rows.sort((a, b) => compare(a, b) || a.pos - b.pos);
		return rows.map((row) => row.pack);
	}

	// 18 splits evenly into both the 3 and the 2 column grid, so a full page never ends half empty.
	const PAGE_SIZE = 18;
	// A catalog older than this (seconds) is fetched again once in the background. See veKho.
	const STALE_AFTER_S = 30 * 60;

	async function veKho(el, host, refresh, startKind, startQuery, onlyUpdates) {
		host.innerHTML = `<div class="mp-empty">${tw('store.catalog_loading')}</div>`;
		const url = refresh
			? '/packs/store?refresh=1' + brainQuery('&')
			: '/packs/store' + brainQuery('?');
		const catalog = await fetchJson(url);
		if (catalog && catalog.need_password) {
			host.innerHTML = `<div class="mp-empty">${escapeHtml(catalog.error || '')}</div>`;
			showNeedPassword(host);
			return;
		}
		if (!catalog || !catalog.ok) {
			// An unreachable Store does not break the page: installing from a file still works.
			const reason = escapeHtml((catalog && catalog.error) || tw('store.catalog_failed_reason'));
			host.innerHTML =
				`<div class="mp-empty">${tw('store.catalog_failed', { loi: reason })}` +
				`<br>${tw('store.catalog_failed_hint')}</div>`;
			return;
		}
		store.catalog = catalog;
		store.page = 1;
		store.query = startQuery || '';
		if (startKind && LOAI[startKind]) store.kind = startKind;
		store.group = onlyUpdates ? GROUP_UPDATES : GROUP_ALL;
		drawGrid(el, host);

		// The server caches the catalog for hours. Fine for finding a new pack, silently wrong for
		// knowing whether an installed one has an update: the page shows this morning's catalog with no
		// hint, and the owner concludes Naota cannot update. So an old copy is fetched again ONCE in
		// the background, without touching the server's cache for everyone else. The identity check
		// keeps a late reply from overwriting something newer (a manual refresh, another page).
		const ageS = catalog.fetched_at ? Date.now() / 1000 - Number(catalog.fetched_at) : 0;
		if (refresh || !(ageS > STALE_AFTER_S)) return;
		fetch('/packs/store?refresh=1' + brainQuery('&'))
			.then((response) => response.json())
			.then((fresh) => {
				if (!fresh || !fresh.ok || store.catalog !== catalog) return;
				store.catalog = fresh;
				drawGrid(el, host);
			})
			.catch(() => {});
	}

	// Redrawing the grid replaces host.innerHTML, so the search box is thrown away and rebuilt. Each
	// typed letter used to drop the caret back to <body>, so only one letter could be typed at a
	// time. Focusing the OLD box helps nothing (it left the page), so the caret is noted before the
	// redraw and handed to the NEW box after it.
	function ghiConTro(host) {
		const box = host.querySelector ? host.querySelector('#pkQ') : null;
		if (!box || document.activeElement !== box) return null;
		return { cu: box, dau: box.selectionStart, cuoi: box.selectionEnd };
	}

	function traConTro(host, saved) {
		if (!saved) return;
		const box = host.querySelector ? host.querySelector('#pkQ') : null;
		if (!box || box === saved.cu) return;
		try {
			box.focus();
		} catch (e) {}
		// Typing in the MIDDLE of the words keeps the caret there; a box built from `value=` would
		// otherwise put it at the end and scramble the next letters.
		if (saved.dau === null || saved.dau === undefined) return;
		try {
			box.setSelectionRange(saved.dau, saved.cuoi);
		} catch (e) {}
	}

	// A new page starts at its first card instead of at its bottom, where the pager sits. Only ever
	// scrolls up, and stops below the pinned bar.
	function scrollGridToTop(host) {
		try {
			const body = host.querySelector('.kho-than');
			const bar = host.querySelector('.kho-thanh');
			const scrolls = (node) => /(auto|scroll)/.test(getComputedStyle(node).overflowY);
			let scroller = body && body.parentElement;
			while (scroller && scroller !== document.body && !scrolls(scroller))
				scroller = scroller.parentElement;
			if (!body || !scroller) return;
			const barHeight = bar ? bar.offsetHeight : 0;
			const offset =
				body.getBoundingClientRect().top - scroller.getBoundingClientRect().top - barHeight - 8;
			if (offset < 0) scroller.scrollTop += offset;
		} catch (e) {
			/* no layout under node: nothing to scroll */
		}
	}

	// Rows of the group column (and of the phone select): [filter key, count, label, first field
	// group]. Only groups holding something in this kind are listed; a row leading to an empty grid
	// looks like a broken Store. Community packs (sent in by others and reviewed before merging) get
	// their own row only when there are some.
	function groupRows(ofKind) {
		const counts = {};
		for (const pack of ofKind) {
			const group = pack.nhom || GROUP_OTHER;
			counts[group] = (counts[group] || 0) + 1;
		}
		const updates = ofKind.filter(coBanMoi).length;
		const community = ofKind.filter((pack) => !pack.verified).length;
		const rows = [
			[GROUP_ALL, ofKind.length, tw('studio.all')],
			[GROUP_INSTALLED, ofKind.filter((pack) => pack.installed).length, tw('ol.installed')],
		];
		if (updates) rows.push([GROUP_UPDATES, updates, tw('cs.upd_have_new')]);
		if (community) rows.push([GROUP_COMMUNITY, community, tw('store.community')]);
		Object.keys(counts)
			.sort((a, b) => a.localeCompare(b, 'vi'))
			.forEach((group, i) => rows.push([group, counts[group], groupLabel(group), i === 0]));
		return rows;
	}

	function matchesGroup(pack) {
		switch (store.group) {
			case GROUP_ALL:
				return true;
			case GROUP_INSTALLED:
				return !!pack.installed;
			case GROUP_UPDATES:
				return coBanMoi(pack);
			case GROUP_COMMUNITY:
				return !pack.verified;
			default:
				return (pack.nhom || GROUP_OTHER) === store.group;
		}
	}

	const COUNT_KEYS = new Map([
		[GROUP_INSTALLED, 'store.count_installed'],
		[GROUP_UPDATES, 'store.count_updates'],
		[GROUP_COMMUNITY, 'store.count_community'],
	]);

	function catalogClock(catalog) {
		if (!catalog.fetched_at) return '';
		try {
			return new Date(catalog.fetched_at * 1000).toLocaleTimeString('vi-VN', {
				hour: '2-digit',
				minute: '2-digit',
			});
		} catch (e) {
			return '';
		}
	}

	function kindCounts(packs, kind) {
		const inKind = packs.filter((pack) => inTab(pack, kind));
		return { total: inKind.length, fresh: inKind.filter(coBanMoi).length };
	}

	// The kinds as a <select> for phones, where a dropdown fits better than six squeezed buttons.
	// It sits beside the group select whose first option also reads "All", so here the All tab is
	// spelled "All kinds".
	function kindOptions(packs, kinds) {
		return kinds
			.map((kind) => {
				const { total, fresh } = kindCounts(packs, kind);
				const label = escapeHtml(tw(kind === 'all' ? 'store.kind.all_kinds' : LOAI[kind].nhan));
				const badge = fresh ? ' · ' + escapeHtml(tw('store.tab_new_count', { count: fresh })) : '';
				const selected = kind === store.kind ? ' selected' : '';
				return `<option value="${kind}"${selected}>${label} (${total})${badge}</option>`;
			})
			.join('');
	}

	// The new-version badge sits on the TAB itself, so the owner sees which tab holds an update
	// without trying them one by one.
	function kindTabs(packs, kinds) {
		return kinds
			.map((kind) => {
				const { total, fresh } = kindCounts(packs, kind);
				const badge = fresh
					? ` <span class="kho-dem moi">${tw('store.tab_new_count', { count: fresh })}</span>`
					: '';
				const active = kind === store.kind ? ' on' : '';
				return `<button class="kho-tab${active}" data-kho-loai="${kind}">${escapeHtml(tw(LOAI[kind].nhan))} <span class="kho-dem">${total}</span>${badge}</button>`;
			})
			.join('');
	}

	// Update banner above the tabs, because it concerns the whole Store. Updates are counted over
	// EVERY kind: when the grid only knew the open tab, an update to a skill went unnoticed unless
	// someone happened to open the right tab. Each chip jumps to its tab already filtered.
	function updatesBanner(packs, kinds) {
		const updates = packs.filter(coBanMoi);
		if (!updates.length) return '';
		const countOf = (kind) => updates.filter((pack) => (pack.kind || 'bundle') === kind).length;
		const chips = kinds
			.filter((kind) => kind !== 'repo' && countOf(kind) > 0)
			.map(
				(kind) =>
					`<button class="kho-chip" data-kho-moi="${kind}">${escapeHtml(tw(LOAI[kind].nhan))} (${countOf(kind)})</button>`,
			)
			.join('');
		return (
			`<div class="kho-bao-moi">${icon('arrow-up')}<span><b>${tw('store.updates_count', { count: updates.length })}</b> ` +
			`${tw('store.updates_tail')}</span>${chips}</div>`
		);
	}

	// Refresh and Install from .zip are drawn twice, in the bar (computer) and beside the search box
	// (phone), and CSS shows one: hence data attributes rather than ids. The catalog time rides on
	// Refresh's tooltip; as text in the bar it pushed Refresh past the edge.
	function headerButtons(clock) {
		const refreshLabel = escapeHtml(tw('store.refresh'));
		const zipLabel = escapeHtml(tw('store.from_zip'));
		const tooltip = clock ? ` title="${escapeHtml(tw('store.catalog_at', { luc: clock }))}"` : '';
		return (
			`<button class="mp-btn kho-hd-btn" data-kho-lammoi="1"${tooltip} aria-label="${refreshLabel}">` +
			`${icon('rotate-cw')}<span>${tw('store.refresh')}</span></button>` +
			`<button class="mp-btn kho-hd-btn" data-kho-zip="1" aria-label="${zipLabel}">` +
			`${icon('upload-cloud')}<span>${tw('store.from_zip')}</span></button>`
		);
	}

	function groupButton([key, count, label, firstField]) {
		const classes = 'kho-nav' + (store.group === key ? ' on' : '') + (firstField ? ' ngan' : '');
		return (
			`<button class="${classes}" data-kho-nhom="${escapeHtml(key)}">` +
			`<span>${escapeHtml(label || key)}</span><span class="kho-navdem">${count}</span></button>`
		);
	}

	function pagerHtml(page, pageCount, total) {
		if (pageCount <= 1) return '';
		const range = tw('store.paging', {
			tu: (page - 1) * PAGE_SIZE + 1,
			den: Math.min(page * PAGE_SIZE, total),
			tong: total,
		});
		const numbers = Array.from({ length: pageCount }, (_, i) => i + 1)
			.map(
				(n) =>
					`<button class="kho-so${n === page ? ' on' : ''}" data-kho-trang="${n}">${n}</button>`,
			)
			.join('');
		const prev =
			`<button class="kho-so" data-kho-trang="${page - 1}"${page === 1 ? ' disabled' : ''}` +
			` aria-label="${escapeHtml(tw('store.page_prev'))}">${icon('chevron-left')}</button>`;
		const next =
			`<button class="kho-so" data-kho-trang="${page + 1}"${page === pageCount ? ' disabled' : ''}` +
			` aria-label="${escapeHtml(tw('store.page_next'))}">${icon('chevron-right')}</button>`;
		return `<div class="kho-trang"><span class="prov-meta">${range}</span><span class="kho-trang-so">${prev}${numbers}${next}</span></div>`;
	}

	// Words that find nothing in this tab but would on All: the empty grid offers that search, with
	// its count, instead of leaving the owner to think the Store lacks it.
	function emptyHtml(elsewhere) {
		const kindLabel = escapeHtml(tw(LOAI[store.kind].nhan));
		let message = tw('store.empty_filter');
		if (store.group === GROUP_INSTALLED) message = tw('store.empty_installed', { loai: kindLabel });
		else if (store.group === GROUP_UPDATES)
			message = tw('store.empty_updates', { loai: kindLabel });
		const searchAll = elsewhere
			? '<div class="kho-search-all"><button class="kho-btn kho-btn-phu" data-kho-search-all="1">' +
				`${escapeHtml(tw('store.search_all', { count: elsewhere }))}</button></div>`
			: '';
		return `<div class="mp-empty">${message}${searchAll}</div>`;
	}

	function drawGrid(el, host) {
		const catalog = store.catalog || { packs: [] };
		const packs = catalog.packs || [];
		const kinds = tabKinds(packs);
		if (!kinds.includes(store.kind)) store.kind = 'skill';
		const ofKind = packs.filter((pack) => inTab(pack, store.kind));
		const rows = groupRows(ofKind);

		const needle = store.query.trim().toLowerCase();
		const matches = (pack) =>
			!needle ||
			`${localized(pack.name, pack.id)} ${localized(pack.description)} ${pack.id}`
				.toLowerCase()
				.includes(needle);
		if (!SORT_LABELS[store.sort]) store.sort = savedSort();
		const hits = sortPacks(ofKind, store.sort).filter(
			(pack) => matchesGroup(pack) && matches(pack),
		);
		const elsewhere =
			needle && !hits.length && store.kind !== 'all' ? packs.filter(matches).length : 0;

		const pageCount = Math.max(1, Math.ceil(hits.length / PAGE_SIZE));
		store.page = Math.min(Math.max(1, store.page), pageCount);
		const page = store.page;
		const shown = hits.slice((page - 1) * PAGE_SIZE, page * PAGE_SIZE);

		const buttons = headerButtons(catalogClock(catalog));
		// Group filter also as a native <select> in the pinned bar for phones: a wrapped row of ten
		// pills pushed the cards a screen down, and a sideways strip hid the last groups.
		const groupOptions = rows
			.map(
				([key, count, label]) =>
					`<option value="${escapeHtml(key)}"${store.group === key ? ' selected' : ''}>${escapeHtml(label)} (${count})</option>`,
			)
			.join('');
		const sortOptions = Object.keys(SORT_LABELS)
			.map(
				(key) =>
					`<option value="${key}"${key === store.sort ? ' selected' : ''}>${escapeHtml(tw(SORT_LABELS[key]))}</option>`,
			)
			.join('');
		const countKey = COUNT_KEYS.get(store.group) || 'store.count_items';
		const searchPlaceholder = escapeHtml(
			tw('store.search_ph', { loai: tw(LOAI[store.kind].nhan) }),
		);

		const saved = ghiConTro(host);
		host.innerHTML = [
			catalog.stale ? warnNotice(tw('store.stale')) : '',
			updatesBanner(packs, kinds),
			// The Store's own bar, pinned while the cards scroll: kind tabs on the left, the two buttons
			// on the right. On phones the tabs need the whole row and become the select instead.
			'<div class="kho-thanh">',
			`<div class="kho-tabs">${kindTabs(packs, kinds)}</div>`,
			`<select class="js-input kho-chon-loai" id="pkLoai" aria-label="${escapeHtml(tw('store.kind_label'))}">${kindOptions(packs, kinds)}</select>`,
			`<select class="js-input kho-chon-nhom" id="pkNhom" aria-label="${escapeHtml(tw('studio.groups'))}">${groupOptions}</select>`,
			`<div class="kho-hd">${buttons}</div>`,
			'</div>',
			'<div class="kho-than"><div class="kho-chinh"><div class="cat-tools kho-loc">',
			// The box width comes from CSS: inline style would beat the phone media query.
			`<input class="js-input kho-tim" id="pkQ" placeholder="${searchPlaceholder}" value="${escapeHtml(store.query)}">`,
			`<span class="kho-hd kho-hd-dt">${buttons}</span>`,
			`<label class="kho-sap"><span>${tw('store.sort_label')}</span><select class="js-input" id="pkSap">${sortOptions}</select></label>`,
			`<span class="prov-meta kho-so-muc">${tw(countKey, { count: hits.length })}</span>`,
			'</div>',
			`<div class="cat-grid" id="pkGrid">${shown.map((pack) => theKho(pack, store.kind === 'all')).join('')}</div>`,
			shown.length ? '' : emptyHtml(elsewhere),
			pagerHtml(page, pageCount, hits.length),
			'</div>',
			// Group column on the RIGHT: the app sidebar is already on the left, and two menus side by
			// side read as one long menu.
			`<div class="kho-cot"><div class="kho-cot-tieu">${tw('studio.groups')}</div>${rows.map(groupButton).join('')}</div>`,
			'</div>',
		].join('');
		traConTro(host, saved);
		wireGrid(el, host, packs);
	}

	// Keep the active tab in view when the strip scrolls sideways on a narrow phone. scrollLeft is
	// set by hand, since scrollIntoView would also move the page vertically, and one frame later,
	// because the page is drawn off screen first and has no width yet.
	function keepActiveTabVisible(host) {
		const active = host.querySelector ? host.querySelector('.kho-tab.on') : null;
		const strip = active && active.parentElement;
		if (!strip || typeof requestAnimationFrame !== 'function') return;
		requestAnimationFrame(() => {
			if (strip.scrollWidth <= strip.clientWidth) return;
			const left = active.offsetLeft;
			const right = left + active.offsetWidth;
			if (left < strip.scrollLeft) strip.scrollLeft = left;
			else if (right > strip.scrollLeft + strip.clientWidth)
				strip.scrollLeft = right - strip.clientWidth;
		});
	}

	function wireGrid(el, host, packs) {
		const redraw = () => drawGrid(el, host);
		const pick = (selector) => (host.querySelector ? host.querySelector(selector) : null);
		const onEach = (selector, handler) =>
			host.querySelectorAll(selector).forEach((node) => (node.onclick = () => handler(node)));
		const showKind = (kind, keepQuery) => {
			store.kind = kind;
			store.group = GROUP_ALL;
			store.page = 1;
			if (keepQuery !== true) store.query = '';
			redraw();
		};

		onEach('[data-kho-loai]', (btn) => showKind(btn.dataset.khoLoai));
		const kindSelect = pick('#pkLoai');
		if (kindSelect) kindSelect.onchange = () => showKind(kindSelect.value);
		onEach('[data-kho-nhom]', (btn) => {
			store.group = btn.dataset.khoNhom;
			store.page = 1;
			redraw();
		});
		// Banner chip: jump to that tab AND keep only the packs with an update.
		onEach('[data-kho-moi]', (btn) => {
			store.kind = btn.dataset.khoMoi;
			store.group = GROUP_UPDATES;
			store.page = 1;
			store.query = '';
			redraw();
		});
		// The same typed words, on the All tab.
		onEach('[data-kho-search-all]', () => showKind('all', true));
		onEach('[data-kho-trang]', (btn) => {
			store.page = Number(btn.dataset.khoTrang);
			redraw();
			scrollGridToTop(host);
		});
		const sortSelect = pick('#pkSap');
		if (sortSelect) {
			sortSelect.onchange = () => {
				store.sort = SORT_LABELS[sortSelect.value] ? sortSelect.value : 'de-xuat';
				store.page = 1;
				try {
					localStorage.setItem(SORT_STORAGE_KEY, store.sort);
				} catch (e) {}
				redraw();
			};
		}
		const groupSelect = pick('#pkNhom');
		if (groupSelect) {
			groupSelect.onchange = () => {
				store.group = groupSelect.value;
				store.page = 1;
				redraw();
			};
		}
		const searchBox = document.getElementById('pkQ');
		if (searchBox) {
			const applySearch = () => {
				store.query = searchBox.value;
				store.page = 1;
				redraw();
			};
			// Vietnamese input methods (Gboard telex, the macOS/iOS keyboard) build one letter over
			// several composition events. Redrawing in the middle throws the half-built letter away
			// with its tone mark, so filtering waits for the composition to end.
			searchBox.oninput = (ev) => {
				if (!(ev && ev.isComposing)) applySearch();
			};
			searchBox.oncompositionend = applySearch;
		}
		onEach('[data-kho-lammoi]', () => veKho(el, host, true, store.kind));
		onEach('[data-kho-zip]', () => pickZipDialog(el, maxZipMb));
		keepActiveTabVisible(host);

		const byId = new Map(packs.map((pack) => [pack.id, pack]));
		onEach('[data-kho-act]', (btn) => onCardAction(el, host, btn, byId.get(btn.dataset.khoId)));
	}

	function onCardAction(el, host, button, pack) {
		if (!pack) return;
		const reload = () => veKho(el, host, false, store.kind);
		const reloadOrSay = (fallbackKey) => (reply) => {
			if (reply && reply.ok) reload();
			else alert((reply && reply.error) || tw(fallbackKey));
		};
		switch (button.dataset.khoAct) {
			case 'cai':
				return installFromUrl(el, pack.download.url, pack.download.sha256, pack);
			case 'go':
				return confirmUninstall(el, pack.id);
			case 'addbrain':
				button.disabled = true;
				return postJson('/packs/add-to-brain', {
					id: pack.replaces_installed || pack.id,
					brain: openBrain(),
				}).then((reply) => {
					if (reply && reply.ok) {
						reload();
						return;
					}
					button.disabled = false;
					alert((reply && reply.error) || tw('store.add_to_brain_failed'));
				});
			case 'back':
				if (
					!confirm(
						tw('store.back_confirm', {
							name: localized(pack.name, pack.id),
							ver: pack.previous_version,
						}),
					)
				)
					return;
				button.disabled = true;
				return postJson('/packs/restore-previous', { id: pack.replaces_installed || pack.id }).then(
					(reply) => {
						if (reply && reply.ok) {
							reload();
							return;
						}
						button.disabled = false;
						alert((reply && reply.error) || tw('store.back_failed'));
					},
				);
			case 'tat':
				return postJson('/packs/toggle', { id: pack.id, enabled: pack.enabled === false }).then(
					reloadOrSay('store.toggle_failed'),
				);
			// A bundled connector: `core_off` writes the removed list; files in system/ stay untouched.
			case 'coreoff':
				return goApp(localized(pack.name, pack.id), pack.id).then((reply) => {
					if (reply.ok) reload();
					else if (!reply.huy) alert(reply.error);
				});
			default:
				postJson('/connect/core-toggle', { id: pack.id, off: false, confirm: true }).then(
					reloadOrSay('store.toggle_failed'),
				);
		}
	}

	// ---- Installing from a file: step 1, pick the file ----
	//
	// The .zip button once clicked straight into a hidden <input>, so nothing could be dragged in,
	// although dropping a freshly downloaded file onto the window is the most natural move. Worse, a
	// drop that missed made the browser OPEN the zip in place of the page, losing everything. Now
	// there is a real drop zone and the overlay swallows stray drops.
	//
	// `opts` (Plugins page) reuses the same zone with other words and another handler, so a plugin
	// zip is picked exactly like a pack zip: {title, subtitle, trustHtml, limitText(mb), onPick(file)}.
	function pickZipDialog(el, maxMb, opts) {
		opts = opts || {};
		const mb = maxMb || 25;
		// Trust note and the install folder sit behind the (i) on the title; the next screen shows the
		// real warning.
		const folderNote = installDir
			? '<br><br>' + tw('store.dir_note', { duong: `<code>${escapeHtml(installDir)}</code>` })
			: '';
		const trust = opts.trustHtml || infoBlock(escapeHtml(tw('store.pick.trust')) + folderNote);
		const limit = opts.limitText ? opts.limitText(mb) : tw('store.pick.limit', { mb });
		const overlay = openDialog(
			dialogHeader(
				null,
				(opts.title || tw('store.from_zip')) + infoButton(),
				opts.subtitle || tw('store.pick.body'),
			) +
				trust +
				'<div class="pkm-than"><label class="pkm-tha" id="pkTha">' +
				'<input type="file" accept=".zip" id="pkTepHop" style="display:none">' +
				`<span class="pkm-tha-ico">${icon('upload-cloud')}</span>` +
				`<span class="pkm-tha-t">${tw('store.pick.drop')}</span>` +
				`<span class="pkm-tha-s">${tw('store.pick.or')} <u>${tw('store.pick.browse')}</u></span>` +
				`<span class="pkm-tha-n">${limit}</span></label></div>` +
				`<div class="pkm-chan"><button class="mp-btn" data-act="close">${tw('common.cancel')}</button></div>`,
			true,
		);

		const dropZone = document.getElementById('pkTha');
		const fileInput = document.getElementById('pkTepHop');
		const onPick = opts.onPick || ((file) => inspectZip(el, file));
		fileInput.onchange = () => {
			if (fileInput.files && fileInput.files[0]) onPick(fileInput.files[0]);
		};
		// A drop that misses the zone is swallowed too: the browser default navigates to the dropped
		// file, losing the page and the work in progress.
		for (const type of ['dragenter', 'dragover', 'drop']) {
			overlay.addEventListener(type, (ev) => ev.preventDefault());
		}
		for (const type of ['dragenter', 'dragover']) {
			dropZone.addEventListener(type, () => dropZone.classList.add('dang-keo'));
		}
		for (const type of ['dragleave', 'drop']) {
			dropZone.addEventListener(type, () => dropZone.classList.remove('dang-keo'));
		}
		dropZone.addEventListener('drop', (ev) => {
			const file = ev.dataTransfer && ev.dataTransfer.files && ev.dataTransfer.files[0];
			if (file) onPick(file);
		});
	}

	const isZipName = (file) => /\.zip$/i.test(file.name || '');

	async function inspectZip(el, file) {
		const retry = () => pickZipDialog(el, maxZipMb);
		// Refused in the browser rather than after uploading tens of MB for the server to say no.
		if (!isZipName(file)) {
			showError(tw('store.from_zip'), tw('store.not_zip', { ten: file.name || '?' }), '', retry);
			return;
		}
		showBusy(tw('store.reading.title'), tw('store.reading.body'));
		const form = new FormData();
		form.append('file', file);
		const d = await fetchJson('/packs/inspect', { method: 'POST', body: form });
		if (reportRefusal(d, tw('store.from_zip'), tw('store.bad_zip'), retry)) return;
		showConsent(d, el, retry);
	}

	// ---- Plugins page: install ONE plugin from a .zip ----
	//
	// Same machinery as a pack zip: the drop zone above, `/plugins/inspect` (which applies the pack
	// zip rules on the server), a confirmation drawn ONLY from that reply, then `/plugins/install`
	// with the inspected sha256. A full Store pack zip dropped here gets the PACK confirmation and
	// `/packs/install`; there is no separate plugin copy of that screen.
	const MIN_MODE_KEYS = {
		readonly: 'cs.pl_mm_readonly',
		safe: 'cs.pl_mm_safe',
		full: 'cs.pl_mm_full',
	};
	const PLUGIN_FILES_SHOWN = 12;

	// Pure: what the confirmation shows, from the inspect reply alone. Exported for the node test.
	function pluginZipView(d) {
		const info = d || {};
		const files = info.files || [];
		const notes = ['off'];
		if (info.existing) notes.push('exists');
		if (info.vault_shadow) notes.push('vault');
		if (info.user_gate === false) notes.push('gate');
		const tools = (info.tools || []).map((tool) => ({
			name: String((tool && tool.name) || ''),
			mm: MIN_MODE_KEYS[tool && tool.min_mode] ? tool.min_mode : 'readonly',
		}));
		return {
			tools,
			hooks: (info.hooks || []).map(String),
			files: files.slice(0, PLUGIN_FILES_SHOWN).map((file) => String(file.path || '')),
			moreFiles: Math.max(0, (info.file_count || files.length) - PLUGIN_FILES_SHOWN),
			needsReplace: !!info.existing,
			zipAskedOn: !!info.enabled_in_zip,
			notes,
		};
	}

	// Options: brain, maxMb, and xong(result), which the Plugins page uses to redraw itself once done.
	function caiPluginZip(o) {
		const opts = o || {};
		const openPicker = () =>
			pickZipDialog(null, opts.maxMb || maxZipMb, {
				title: tw('plzip.pick_title'),
				subtitle: tw('plzip.pick_body'),
				trustHtml: infoBlock(escapeHtml(tw('plzip.pick_trust'))),
				limitText: (mb) => tw('plzip.pick_limit', { mb }),
				onPick: (file) => inspectPluginZip(file, opts, openPicker),
			});
		openPicker();
	}

	async function inspectPluginZip(file, opts, retry) {
		const title = tw('plzip.pick_title');
		if (!isZipName(file)) {
			showError(title, tw('store.not_zip', { ten: file.name || '?' }), '', retry);
			return;
		}
		showBusy(title, tw('plzip.reading'));
		const form = new FormData();
		form.append('file', file);
		form.append('brain', opts.brain || 'brain');
		const d = await fetchJson('/plugins/inspect', { method: 'POST', body: form });
		if (reportRefusal(d, title, tw('store.bad_zip'), retry)) return;
		if (d.kind !== 'pack') {
			showPluginConsent(d, opts, retry);
			return;
		}
		const afterInstall = (r) => {
			if (typeof opts.xong === 'function')
				opts.xong({ kind: 'pack', ok: !!(r && r.ok), id: r && r.id });
		};
		showConsent(d, document.createElement('div'), retry, { sauKhiCai: afterInstall });
	}

	function showPluginConsent(d, opts, retry) {
		const view = pluginZipView(d);
		const toolRows = view.tools.length
			? view.tools
					.map((tool) => {
						const level = escapeHtml(tw('cs.pl_minmode', { muc: tw(MIN_MODE_KEYS[tool.mm]) }));
						return `<div><code>${escapeHtml(tool.name)}</code> <span class="pkm-nhe">· ${level}</span></div>`;
					})
					.join('')
			: escapeHtml(tw('plzip.no_tools'));
		const fileSummary = escapeHtml(
			tw('plzip.files_sum', {
				count: d.file_count || view.files.length,
				size: sizeLabel(d.unpacked) || '0 B',
			}),
		);
		const fileNote =
			codeList(view.files) +
			(view.moreFiles ? ' ' + escapeHtml(tw('plzip.files_more', { count: view.moreFiles })) : '');
		const facts = [
			fileFact(d),
			shaFact(d),
			factCell(
				tw('plzip.tools'),
				`<div class="pkm-o-gt">${toolRows}</div>`,
				view.tools.length ? tw('plzip.tools_note') : '',
				true,
			),
			view.hooks.length
				? factCell(
						tw('plzip.hooks'),
						`<div class="pkm-o-gt">${codeList(view.hooks)}</div>`,
						'',
						true,
					)
				: '',
			factCell(tw('plzip.files'), `<div class="pkm-o-gt">${fileSummary}</div>`, fileNote, true),
			factCell(
				tw('plzip.target'),
				`<div class="pkm-o-ma">${escapeHtml(d.target || '')}</div>`,
				tw('plzip.target_note'),
				true,
			),
		].join('');

		const NOTE_BOXES = {
			off: () =>
				warnBox(
					'tin',
					'info',
					escapeHtml(tw('plzip.off_title')),
					escapeHtml(tw('plzip.off_body')) +
						(view.zipAskedOn ? ' ' + escapeHtml(tw('plzip.off_zip')) : ''),
				),
			vault: () =>
				warnBox(
					'vang',
					'info',
					escapeHtml(tw('plzip.vault_title')),
					escapeHtml(tw('plzip.vault_body')),
				),
			gate: () =>
				warnBox(
					'vang',
					'triangle-alert',
					escapeHtml(tw('plzip.gate_title')),
					tw('plzip.gate_body', { bien: '<code>NAOTA_ENABLE_USER_PLUGINS=false</code>' }),
				),
		};
		const noteHtml = view.notes
			.map((kind) => (NOTE_BOXES[kind] ? NOTE_BOXES[kind]() : ''))
			.join('');

		// Placed straight below the description: Install stays disabled until this is answered, so
		// the owner has to see it without scrolling.
		const replaceHtml = view.needsReplace
			? warnBox(
					'vang',
					'info',
					escapeHtml(tw('plzip.exists_title')),
					escapeHtml(tw('plzip.exists_body', { ver: (d.existing && d.existing.version) || '?' })),
				) +
				switchButton(
					'pzThay',
					false,
					escapeHtml(tw('plzip.replace')),
					escapeHtml(tw('plzip.replace_note')),
				)
			: '';

		const title =
			escapeHtml(d.name || d.slug) +
			(d.version ? `<span class="pkm-ver">v${escapeHtml(d.version)}</span>` : '');
		const sub =
			`<code>${escapeHtml(d.slug)}</code>` +
			(d.author ? ' · ' + tw('store.inspect.author', { ten: escapeHtml(d.author) }) : '');
		const installLabel = escapeHtml(
			tw(view.needsReplace ? 'plzip.install_replace' : 'plzip.install'),
		);
		openDialog(
			dialogHeader({ id: d.slug || '', name: d.name || d.slug || '', icon: 'puzzle' }, title, sub) +
				'<div class="pkm-than">' +
				(d.description ? `<p class="pkm-mota">${escapeHtml(d.description)}</p>` : '') +
				replaceHtml +
				`<div class="pkm-bang">${facts}</div>` +
				// Not foldable, not softened: this is where foreign code is let in.
				warnBox(
					'do',
					'triangle-alert',
					escapeHtml(tw('plzip.code_title')),
					escapeHtml(tw('plzip.code_body')),
				) +
				noteHtml +
				'</div>' +
				'<div class="pkm-chan"><span class="mp-note" id="pzNote"></span>' +
				`<button class="mp-btn" id="pzKhac">${tw('store.pick_other_file')}</button>` +
				`<button class="mp-btn primary" id="pzCai"${view.needsReplace ? ' disabled' : ''}>${installLabel}</button></div>`,
			true,
		);

		// Focus on the LEFT button: an Enter by habit must not mean "install foreign code".
		const other = document.getElementById('pzKhac');
		if (other) {
			other.focus();
			other.onclick = retry;
		}
		const install = document.getElementById('pzCai');
		const replaceSwitch = document.getElementById('pzThay');
		if (replaceSwitch) {
			replaceSwitch.onclick = () => {
				install.disabled = !flipPressed(replaceSwitch);
			};
		}
		const note = document.getElementById('pzNote');
		install.onclick = async () => {
			const replace = !!(replaceSwitch && isPressed(replaceSwitch));
			if (view.needsReplace && !replace) return;
			install.disabled = true;
			note.textContent = tw('store.installing');
			const reply = await postJson('/plugins/install', {
				staging_id: d.staging_id,
				consent_sha256: d.sha256,
				replace,
				brain: opts.brain || 'brain',
			});
			if (!reply || !reply.ok) {
				note.textContent = (reply && reply.error) || tw('store.install_failed');
				install.disabled = false;
				return;
			}
			closeDialog();
			if (typeof opts.xong === 'function') opts.xong(Object.assign({ kind: 'plugin' }, reply));
		};
	}

	// ---- Uninstall ----

	async function confirmUninstall(el, packId) {
		showBusy(tw('store.rm.title'), tw('store.rm.checking'));
		const plan = await fetchJson(
			`/packs/uninstall-plan?id=${encodeURIComponent(packId)}${brainQuery('&')}`,
		);
		if (!plan || !plan.ok) {
			showError(
				tw('store.rm.title'),
				(plan && plan.error) || tw('store.rm.read_failed'),
				plan && plan.stage,
			);
			return;
		}
		const vault = plan.vault || {};
		const live = plan.connections || [];
		const removedItems = vault.xoa || [];
		const keptItems = vault.giu || [];
		const brainName = String(vault.brain_name || '');
		const faint = (html) => ` <span style="opacity:.65">(${html})</span>`;

		const losses = [`<li>${tw('store.rm.files')}${faint(sizeLabel(plan.bytes))}</li>`];
		if ((plan.connectors || []).length) {
			losses.push(`<li>${tw('store.rm.services', { count: plan.connectors.length })}</li>`);
		}
		// Connections of the pack go WITH it, and that is said plainly rather than hidden behind a
		// tick box: a dead connection left behind still leaves its credentials on disk.
		if (live.length) {
			const names = live.map((c) => escapeHtml(c.label)).join(', ');
			losses.push(
				`<li><b>${tw('store.rm.conns', { count: live.length })}</b>: ${names}` +
					`<div class="pkm-o-phu">${tw('store.rm.conns_note')}</div></li>`,
			);
		}
		if (removedItems.length) {
			const count = removedItems.length;
			const head = brainName
				? tw('store.rm.vault_in', { count, brain: escapeHtml(brainName) })
				: tw('store.rm.vault', { count });
			// Another brain than the open one: the items leave a place the owner is not looking at.
			const elsewhere = vault.other_brain
				? `<div class="pkm-o-phu"><b>${tw('store.rm.vault_other')}</b></div>`
				: '';
			const slugs = removedItems.map((item) => escapeHtml(item.slug)).join(', ');
			losses.push(`<li>${head}${faint(slugs)}${elsewhere}</li>`);
		}
		// What the owner edited is NOT deleted, and that must be said, or they think it is lost.
		const keptBox = keptItems.length
			? warnBox(
					'tin',
					'check',
					tw('store.rm.kept'),
					keptItems.map((item) => escapeHtml(item.slug)).join(', '),
				)
			: '';
		const purge = (plan.plugin_data || []).length
			? switchButton('pkData', false, tw('store.rm.purge'), tw('store.rm.purge_note'))
			: '';

		openDialog(
			dialogHeader(
				plan,
				tw('store.rm.heading', { ten: escapeHtml(localized(plan.name, plan.id)) }),
				`<code>${escapeHtml(plan.id)}</code>`,
			) +
				'<div class="pkm-than">' +
				`<div class="pkm-canh do"><div class="pkm-canh-tieu">${icon('triangle-alert')}${tw('store.rm.lose')}</div>` +
				`<ul class="pkm-mat">${losses.join('')}</ul></div>` +
				keptBox +
				purge +
				'</div>' +
				'<div class="pkm-chan"><span class="mp-note" id="pkNote2"></span>' +
				`<button class="mp-btn" data-act="close">${tw('common.cancel')}</button>` +
				`<button class="mp-btn danger" id="pkGoOk">${tw('proj.remove_short')}</button></div>`,
			true,
		);
		const cancel = document.querySelector('#packModal .pkm-chan .mp-btn');
		if (cancel) cancel.focus();
		const purgeSwitch = document.getElementById('pkData');
		if (purgeSwitch) purgeSwitch.onclick = () => flipPressed(purgeSwitch);
		const note = document.getElementById('pkNote2');
		document.getElementById('pkGoOk').onclick = async () => {
			note.textContent = tw('store.rm.working');
			const reply = await postJson('/packs/uninstall', {
				id: packId,
				purge_data: !!(purgeSwitch && isPressed(purgeSwitch)),
			});
			if (!reply || !reply.ok) {
				note.textContent = (reply && reply.error) || tw('store.rm.failed');
				return;
			}
			closeDialog();
			redrawPage(el);
		};
	}

	// A local install with no password: every other page opens, but the Store needs a real session,
	// and none can exist before a password is set. The server says so with `need_password`; this
	// adds the one button that fixes it, straight to the Account page.
	function showNeedPassword(box) {
		const button = document.createElement('button');
		button.className = 'mp-btn primary';
		button.type = 'button';
		button.id = 'pkSetPassword';
		button.style.marginTop = '12px';
		button.textContent = tw('store.set_password');
		button.onclick = () => goToPage('account');
		const message = box.firstElementChild || box;
		message.appendChild(document.createElement('br'));
		message.appendChild(button);
	}

	// ---- Page entry points ----

	// console.js calls this every time the Store page is navigated to, and only then, which makes it
	// the right moment to settle the way back for this visit.
	async function render(el) {
		sessionBackPage = pendingBackPage;
		pendingBackPage = null;
		return redrawPage(el);
	}

	async function redrawPage(el) {
		el.innerHTML = `<div class="pg-loading pg-page">${escapeHtml(tw('sess.loading'))}</div>`;
		const info = await fetchJson('/packs');
		if (info && info[FETCH_FAILED]) {
			el.innerHTML = `<div class="cview-placeholder">${tw('cs.cn_load_err')}</div>`;
			return;
		}
		if (info && info.error) {
			el.innerHTML = `<div class="cview-placeholder">${escapeHtml(info.error)}</div>`;
			if (info.need_password) showNeedPassword(el);
			return;
		}
		// The click's intentions are taken, then cleared at once. The back button reads the VISIT's
		// value, settled in render(), so it survives every redraw without leaking into the next visit.
		const startKind = pendingKind;
		const startQuery = pendingSearch;
		const onlyUpdates = _openUpdatesNext;
		const backPage = sessionBackPage;
		pendingKind = '';
		pendingSearch = '';
		_openUpdatesNext = false;

		// Back button only when the visit came FROM a capability page; from the sidebar there is
		// nowhere to go back to. No heading or intro: the page header already says "Naota Store".
		const back = backPage
			? `<button class="kho-quaylai" id="pkQuayLai">← ${tw('store.back_to', { trang: escapeHtml(backPage.label) })}</button>`
			: '';
		const disabledNote = info.disabled
			? warnNotice(tw('store.disabled_env', { bien: '<code>NAOTA_DISABLE_PACKS</code>' }))
			: '';
		el.innerHTML = `${back}<div class="kho-khoi">${disabledNote}<div id="pkKho"></div></div>`;

		maxZipMb = info.max_mb || 25;
		installDir = info.dir || '';
		const backButton = document.getElementById('pkQuayLai');
		if (backButton) backButton.onclick = () => goToPage(backPage.id);
		const host = document.getElementById('pkKho');
		if (host) veKho(el, host, false, startKind, startQuery, onlyUpdates);
	}

	// Opens the Store with a kind already selected. The "Naota Store" tab of the Assistants, Skills,
	// Workflows and Plugins pages calls this, so none of them embeds a copy of the grid: one Store,
	// one place to fix, learned once. `query` pre-fills the search box, used by "this connection
	// stopped because its service moved to the Store" on the Connections page: one click lands on
	// the right pack instead of a Store of dozens. `onlyUpdates` opens on the "has an update" group.
	function moKho(kind, fromPage, fromLabel, query, onlyUpdates) {
		pendingKind = LOAI[kind] ? kind : '';
		pendingBackPage = fromPage ? { id: fromPage, label: fromLabel || fromPage } : null;
		pendingSearch = query || '';
		_openUpdatesNext = !!onlyUpdates;
		const nav = window.Alpine && Alpine.store('nav');
		if (nav) nav.go('packs');
	}

	// coBanMoi and nutThe are exported so tests CALL them rather than grep text: the version check
	// decides whether the owner sees an update button, and a text canary stays green even when the
	// comparison is reversed. veKho is exported for the same reason: the one-letter-at-a-time search
	// bug only shows when typing really goes through the redraw.
	window.NaotaPacks = {
		render,
		moKho,
		LOAI,
		goApp,
		hoi,
		coBanMoi,
		nutThe,
		theKho,
		ghiConTro,
		traConTro,
		veKho,
		caiGoiKho,
		caiPluginZip,
		showNeedPassword,
		pluginZipView,
	};
})();
