/* brain-picker.js - Naota's own brain picker, drawn over the hidden <select id="graphSource">.

   Why: the picker used to be a bare <select>, so each browser drew its own menu (a wheel on iOS, a sheet on Android,
   a dropdown on a desktop), the owner saw it differently on every device and could not change the order, which simply
   followed folder names.

   The <select> remains the one source of truth. Around ten modules read its value and options and listen for its
   "change", so it stays in the page, only hidden, and this file adds:
   - a button with the current brain and how big it is;
   - a panel of brains (a dropdown on a wide screen, a bottom sheet on a phone) with a search box once the list is
     long, outside folders in a group of their own;
   - Reorder: drag a handle or press the arrows, then Done stores the order on the server (POST /brains/order,
     server/brain_order.py) so every device lists brains the same way.
   Choosing a brain writes the select's value and fires "change", just as the old menu did.

   The old buttons next to the picker (new, rename, delete, outside folder) now live inside the panel, the way the
   partner editor works: every managed row has Export (.zip), Rename, Default and Delete, each opening a small form on
   the row itself (no prompt, no alert), and the footer offers New brain, Upload a brain (.zip) and Open an outside
   folder. The real work happens in brains-ui.js (window.NaotaBrains); export and upload go through /brains/export/*
   and /brains/import/* (server/brain_export.py), which pack and unpack in the background, the upload in 32MB pieces.

   A row shows its counts on a single line, "1920 node · 2480 liên kết"; the open brain's counts are also shown in the
   graph's top-left corner rather than on this button.

   moveItem and orderFromOptions are pure and tested under node (tests/js/test_brain_picker.js). No em dash here. */
(function (root) {
	'use strict';

	// ---- pure helpers, usable from node ----

	// A copy of `list` with the item at `from` moved to `to` (clamped into the list); a bad `from` changes nothing.
	function moveItem(list, from, to) {
		const copy = list.slice();
		if (from < 0 || from >= copy.length) return copy;
		const target = Math.max(0, Math.min(copy.length - 1, to));
		const [moved] = copy.splice(from, 1);
		copy.splice(target, 0, moved);
		return copy;
	}
	// The folder names of the given brains in display order, each once: the body of POST /brains/order.
	function orderFromOptions(options) {
		const names = [];
		for (const option of options || []) {
			const name = option && (option.brainName || (option.dataset && option.dataset.brainName));
			if (name && !names.includes(name)) names.push(name);
		}
		return names;
	}
	const api = { moveItem: moveItem, orderFromOptions: orderFromOptions };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (!root || typeof document === 'undefined') return;
	root.NaotaBrainPicker = api;

	const select = document.getElementById('graphSource');
	if (!select) return;

	// ---- small helpers ----

	// Translate `key`; when no dictionary has it yet, fill the English fallback's {placeholders} by hand.
	function t(key, vars, fallback) {
		try {
			const text = root.t ? root.t(key, vars) : '';
			if (text && text !== key) return text;
		} catch (e) {}
		return String(fallback || key).replace(/\{(\w+)\}/g, (_, name) =>
			vars && vars[name] != null ? vars[name] : '',
		);
	}
	function icon(name, opts) {
		try {
			return root.ic ? root.ic(name, opts) : '';
		} catch (e) {
			return '';
		}
	}
	const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };
	const esc = (value) => String(value == null ? '' : value).replace(/[&<>"]/g, (c) => ESCAPES[c]);
	const isPhone = () => (root.matchMedia ? root.matchMedia('(max-width: 860px)').matches : false);
	const netError = () => t('bpick.net_err', null, 'Connection lost, try again.');
	const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

	// Lower-case, without Vietnamese accents, so "nao" finds "Não".
	function fold(text) {
		return String(text || '')
			.normalize('NFD')
			.replace(/[\u0300-\u036f]/g, '')
			.replace(/[\u0110\u0111]/g, 'd')
			.toLowerCase();
	}

	// ---- the brains, read from the <select> ----

	// One record per <option> with everything the button and the panel draw.
	function listBrains() {
		return Array.prototype.map.call(select.options, (option) => {
			const parent = option.parentNode;
			const group = parent && parent.tagName === 'OPTGROUP' ? parent.label : '';
			const data = option.dataset;
			// brains-ui.js appends " · 123" (the note count) to the text; the label is what comes before.
			const label =
				data.brainLabel || option.textContent.replace(/\s+·\s+[\d.,]+\+?\s*$/, '').trim();
			return {
				value: option.value,
				label: label,
				notes: data.notes || '',
				group: group,
				brainName: data.brainName || '',
				movable: !group && !!data.brainName,
				custom: !!data.custom,
				pending: !!data.pending,
				managed: !group && !data.pending && (option.value === 'brain' || !!data.brain),
			};
		});
	}
	const findBrain = (value) => listBrains().find((b) => b.value === value) || null;
	const movableBrains = () => listBrains().filter((b) => b.movable);
	function currentBrain() {
		const all = listBrains();
		return all.find((b) => b.value === select.value) || all[0] || { label: '', notes: '' };
	}
	const fileCountText = (n) => (n ? t('bpick.notes', { n: n }, '{n} nodes') : '');

	// ---- node and link counts, as the graph shows them ----
	// Fetched only when the panel opens, one brain per request, never at page load, and kept COUNTS_TTL_MS. Until a
	// brain's answer arrives its row shows the file count the brain list already has.
	const COUNTS_TTL_MS = 60000;
	const counts = {}; // value -> {nodes, links, capped, at}
	const inFlight = {};

	function countsUrl(value) {
		const text = String(value || '');
		const query = text.startsWith('path:')
			? 'path=' + encodeURIComponent(text.slice(5))
			: 'source=' + encodeURIComponent(text);
		return '/graph/counts?' + query;
	}
	function requestCounts(value) {
		const known = counts[value];
		const fresh = known && Date.now() - known.at < COUNTS_TTL_MS;
		if (inFlight[value] || fresh || !root.fetch) return;
		inFlight[value] = true;
		root
			.fetch(countsUrl(value), { credentials: 'same-origin' })
			.then((resp) => (resp.ok ? resp.json() : null))
			.then((body) => {
				if (!body || typeof body.nodes !== 'number') return;
				counts[value] = {
					nodes: body.nodes,
					links: body.links || 0,
					capped: !!body.capped,
					at: Date.now(),
				};
				drawButton();
				if (panel.open && !panel.reorder) drawList();
			})
			.catch(() => {}) // the row simply keeps its file count
			.then(() => {
				delete inFlight[value];
			});
	}
	const nodeCount = (c) => c.nodes + (c.capped ? '+' : '');
	function rowCountText(brain) {
		const known = counts[brain.value];
		if (!known) return fileCountText(brain.notes);
		return t('bpick.graph', { n: nodeCount(known), l: known.links }, '{n} nodes · {l} links');
	}

	// ---- panel state ----
	const panel = {
		open: false,
		reorder: false,
		query: '',
		draftOrder: null, // the brains being reordered, in their new order
		saving: false,
		// The row form open right now: {kind: "new" | "rename" | "default" | "delete" | "forget", value, text, err, busy}.
		edit: null,
		view: 'list', // "import" swaps the list for the upload form
		note: '', // one line of news about what just happened
	};
	const blankUpload = () => ({ file: null, name: '', busy: false, msg: '', err: false });
	let upload = blankUpload();
	const dom = {}; // elements of the panel, made on first open

	// ---- the button that replaces the select ----
	select.classList.add('bp-native');
	select.setAttribute('tabindex', '-1');
	select.setAttribute('aria-hidden', 'true');
	const button = document.createElement('button');
	button.type = 'button';
	button.className = 'bp-btn';
	button.setAttribute('aria-haspopup', 'listbox');
	button.setAttribute('aria-expanded', 'false');
	select.parentNode.insertBefore(button, select.nextSibling);

	function drawButton() {
		const brain = currentBrain();
		const known = counts[brain.value];
		const size = known ? nodeCount(known) : brain.notes;
		const sizeHtml = size ? `<span class="bp-btn-n">${esc(size)}</span>` : '';
		button.innerHTML =
			`<span class="bp-btn-name">${esc(brain.label)}</span>` +
			sizeHtml +
			`<span class="bp-btn-chev">${icon('chevron-down')}</span>`;
		button.title = size ? brain.label + ' · ' + rowCountText(brain) : brain.label;
		button.setAttribute(
			'aria-label',
			t('bpick.title', null, 'Choose a brain') + ': ' + brain.label,
		);
	}
	drawButton();
	select.addEventListener('change', drawButton);
	// Some code assigns select.value without firing "change" (restoring the saved brain, opening a chat on another
	// brain). Wrapping this element's own value setter makes the button follow every change.
	try {
		const native = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value');
		Object.defineProperty(select, 'value', {
			configurable: true,
			get: function () {
				return native.get.call(this);
			},
			set: function (next) {
				native.set.call(this, next);
				drawButton();
			},
		});
	} catch (e) {}
	try {
		const optionsWatcher = new MutationObserver(() => {
			drawButton();
			if (panel.open) drawList();
		});
		optionsWatcher.observe(select, {
			childList: true,
			subtree: true,
			characterData: true,
			attributes: true,
		});
	} catch (e) {}
	root.addEventListener('naota:i18n', drawButton);

	// ---- building the panel ----

	function onDragOver(e) {
		if (panel.view !== 'import') return;
		e.preventDefault();
		const zone = dom.list.querySelector('.bp-drop');
		if (zone) zone.classList.add('over');
	}
	function onDragLeave() {
		const zone = dom.list.querySelector('.bp-drop');
		if (zone) zone.classList.remove('over');
	}
	function onDrop(e) {
		if (panel.view !== 'import') return;
		e.preventDefault();
		const file = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
		if (!file) return;
		upload.file = file;
		upload.msg = '';
		drawList();
	}
	function onSearchKey(e) {
		if (e.key === 'ArrowDown') {
			e.preventDefault();
			focusRow(0);
		}
		if (e.key === 'Enter') {
			const firstRow = dom.list.querySelector('.bp-row');
			if (firstRow) {
				e.preventDefault();
				pick(firstRow.dataset.value);
			}
		}
	}

	function build() {
		if (dom.pop) return;
		const shade = document.createElement('div');
		shade.className = 'bp-shade';
		shade.addEventListener('click', closePanel);
		const pop = document.createElement('div');
		pop.className = 'bp-pop';
		pop.setAttribute('role', 'dialog');
		pop.setAttribute('aria-modal', 'true');
		pop.innerHTML = [
			'<div class="bp-head"><span class="bp-title"></span><button type="button" class="bp-head-btn"></button></div>',
			`<div class="bp-search-wrap"><span class="bp-search-ic">${icon('search')}</span>`,
			'<input type="search" class="bp-search" autocomplete="off" spellcheck="false"></div>',
			'<div class="bp-hint" hidden></div><div class="bp-err" hidden></div>',
			'<div class="bp-list" role="listbox"></div>',
			'<div class="bp-foot"></div>',
		].join('');
		Object.assign(dom, {
			shade: shade,
			pop: pop,
			list: pop.querySelector('.bp-list'),
			foot: pop.querySelector('.bp-foot'),
			search: pop.querySelector('.bp-search'),
			headBtn: pop.querySelector('.bp-head-btn'),
			hint: pop.querySelector('.bp-hint'),
			err: pop.querySelector('.bp-err'),
		});
		dom.search.addEventListener('input', () => {
			panel.query = dom.search.value;
			drawList();
		});
		dom.search.addEventListener('keydown', onSearchKey);
		dom.headBtn.addEventListener('click', () => {
			if (panel.reorder) finishReorder();
			else startReorder();
		});
		const listHandlers = {
			click: onListClick,
			keydown: onListKey,
			pointerdown: onGrab,
			input: onListInput,
			change: onListChange,
			dragover: onDragOver,
			dragleave: onDragLeave,
			drop: onDrop,
		};
		Object.keys(listHandlers).forEach((type) =>
			dom.list.addEventListener(type, listHandlers[type]),
		);
		dom.foot.addEventListener('click', onFootClick);
		document.body.appendChild(shade);
		document.body.appendChild(pop);
	}

	function headTitle() {
		if (panel.reorder) return t('bpick.reorder_title', null, 'Reorder brains');
		if (panel.view === 'import') return t('bpick.import_title', null, 'Upload a brain');
		return t('bpick.title', null, 'Choose a brain');
	}
	const FOOT_BUTTONS = [
		['new', 'plus', 'bpick.new', 'New brain'],
		['import', 'upload-cloud', 'bpick.import', 'Upload a brain (.zip)'],
		['folder', 'folder-open', 'bpick.folder', 'Open an outside folder'],
	];
	function drawHead() {
		const { reorder, view, note } = panel;
		const importing = view === 'import';
		dom.pop.querySelector('.bp-title').textContent = headTitle();
		dom.headBtn.innerHTML = reorder
			? esc(t('bpick.done', null, 'Done'))
			: icon('arrow-up-down') + ' ' + esc(t('bpick.reorder', null, 'Reorder'));
		dom.headBtn.classList.toggle('primary', reorder);
		dom.headBtn.disabled = panel.saving;
		dom.headBtn.hidden = importing || (!reorder && movableBrains().length < 2);
		const longList = listBrains().length > 6;
		dom.pop.querySelector('.bp-search-wrap').hidden = reorder || importing || !longList;
		dom.search.placeholder = t('bpick.search', null, 'Find a brain');
		dom.hint.hidden = !reorder && !(note && view === 'list');
		dom.hint.textContent = reorder
			? t(
					'bpick.hint',
					null,
					'Drag the handle or use the arrows. The order is saved for every device.',
				)
			: note;
		dom.hint.classList.toggle('bp-note', !reorder);
		dom.foot.hidden = reorder || importing;
		if (!dom.foot.firstChild) {
			dom.foot.innerHTML = FOOT_BUTTONS.map(
				([kind, glyph]) =>
					`<button type="button" class="bp-fbtn" data-foot="${kind}">${icon(glyph)}<span></span></button>`,
			).join('');
		}
		const labels = dom.foot.querySelectorAll('.bp-fbtn span');
		FOOT_BUTTONS.forEach(([, , key, english], i) => {
			labels[i].textContent = t(key, null, english);
		});
	}

	// ---- rows, row buttons and row forms ----

	function nameHtml(brain) {
		const sub = rowCountText(brain);
		const subSpan = sub ? `<span class="bp-sub">${esc(sub)}</span>` : '';
		return `<span class="bp-name"><span class="bp-label">${esc(brain.label)}</span>${subSpan}</span>`;
	}
	function arrowHtml(step, labelKey, english, glyph, disabled) {
		const label = esc(t(labelKey, null, english));
		const off = disabled ? ' disabled' : '';
		return `<button type="button" class="bp-arrow" data-move="${step}" aria-label="${label}"${off}>${icon(glyph)}</button>`;
	}
	function reorderRowHtml(brain, index, total) {
		const gripTitle = esc(t('bpick.drag', null, 'Drag to move'));
		return (
			`<div class="bp-row bp-move" data-i="${index}" data-value="${esc(brain.value)}">` +
			`<span class="bp-grip" title="${gripTitle}">${icon('arrow-up-down')}</span>` +
			nameHtml(brain) +
			arrowHtml(-1, 'bpick.up', 'Move up', 'arrow-up', index === 0) +
			arrowHtml(1, 'bpick.down', 'Move down', 'arrow-down', index === total - 1) +
			'</div>'
		);
	}
	function rowHtml(brain) {
		const chosen = brain.value === select.value;
		const initial = (brain.label || '?').trim().charAt(0).toUpperCase();
		return (
			`<div class="bp-row${chosen ? ' on' : ''}" role="option" tabindex="0" aria-selected="${chosen}" data-value="${esc(brain.value)}">` +
			`<span class="bp-dot">${esc(initial)}</span>` +
			nameHtml(brain) +
			`<span class="bp-acts">${actionsHtml(brain)}</span></div>` +
			rowFormHtml(brain)
		);
	}

	function actBtn(act, glyph, label, disabled) {
		const danger = act === 'delete' || act === 'forget' ? ' bp-act-del' : '';
		const text = esc(label);
		const off = disabled ? ' disabled' : '';
		return `<button type="button" class="bp-act${danger}" data-act="${act}" title="${text}" aria-label="${text}"${off}>${icon(glyph)}</button>`;
	}
	// A managed brain gets Export, Rename, Default and Delete; an outside folder only "remove from the list".
	// The default brain wears a filled star; every other brain has a star button that makes it the default. That is
	// how the old default can be deleted: once another brain is the default it is an ordinary one.
	function actionsHtml(brain) {
		if (brain.custom) return actBtn('forget', 'x', t('bpick.forget', null, 'Remove from the list'));
		if (!brain.managed) return '';
		const isDefault = brain.value === 'brain';
		let star;
		if (isDefault) {
			const label = esc(t('bpick.is_default', null, 'Default brain'));
			star = `<span class="bp-act bp-act-star on" role="img" title="${label}" aria-label="${label}">${icon('star', { cls: 'ic-fill' })}</span>`;
		} else {
			star = actBtn(
				'default',
				'star',
				t('bpick.make_default', null, 'Make this the default brain'),
			);
		}
		const deleteLabel = isDefault
			? t(
					'bpick.no_delete_default',
					null,
					'The default brain cannot be deleted. Star another brain first.',
				)
			: t('bpick.delete', null, 'Delete');
		return (
			actBtn('export', 'download', t('bpick.export', null, 'Export as a .zip file')) +
			actBtn('rename', 'pencil', t('bpick.rename', null, 'Rename')) +
			star +
			actBtn('delete', 'trash-2', deleteLabel, isDefault)
		);
	}
	const messageHtml = (text, extraClass) =>
		`<div class="bp-form-msg${extraClass ? ' ' + extraClass : ''}">${esc(text)}</div>`;
	// What deleting this brain would also stop (GET /brains/ties); appears in the delete form once the server answers.
	function tiesHtml(ties) {
		if (!ties) return '';
		const stopped = [];
		if (ties.loops) stopped.push(t('bpick.off_loops', { n: ties.loops }, '{n} loops'));
		if (ties.reminders) {
			stopped.push(t('bpick.off_reminders', { n: ties.reminders }, '{n} reminders'));
		}
		let html = '';
		if (stopped.length) {
			html += messageHtml(
				t('bpick.ties_work', { what: stopped.join(', ') }, 'Stops with it: {what}.'),
			);
		}
		const botNames = (ties.bots || []).map((bot) => bot && bot.name).filter(Boolean);
		if (botNames.length) {
			const text = t(
				'bpick.ties_bots',
				{ names: botNames.join(', ') },
				'Bots using this brain: {names}. Move them to another brain first.',
			);
			html += messageHtml(text, 'bp-warn');
		}
		return html;
	}
	function btnPair(cancelAct, goAct, goLabel, goClass, goDisabled) {
		const cancel = esc(t('bpick.cancel', null, 'Cancel'));
		const off = goDisabled ? ' disabled' : '';
		return (
			'<div class="bp-form-btns">' +
			`<button type="button" class="bp-ibtn" data-act="${cancelAct}">${cancel}</button>` +
			`<button type="button" class="bp-ibtn ${goClass}" data-act="${goAct}"${off}>${esc(goLabel)}</button>` +
			'</div>'
		);
	}
	const errorHtml = (form) => (form.err ? `<div class="bp-form-err">${esc(form.err)}</div>` : '');

	// The form under a row (rename, default, delete, forget). It is drawn from `panel.edit`, so a redraw (say, a count
	// arriving) keeps whatever was typed.
	function rowFormHtml(brain) {
		const form = panel.edit;
		if (!form || form.value !== brain.value) return '';
		const err = errorHtml(form);
		const busy = !!form.busy;
		switch (form.kind) {
			case 'rename':
				return (
					'<div class="bp-form">' +
					`<input class="bp-in" data-in="rename" maxlength="60" value="${esc(form.text)}" aria-label="${esc(t('bpick.rename', null, 'Rename'))}">` +
					messageHtml(
						t(
							'bpick.rename_hint',
							null,
							'The folder and links stay the same; only the shown name changes.',
						),
					) +
					err +
					btnPair('cancel', 'save', t('bpick.save', null, 'Save'), 'primary', busy) +
					'</div>'
				);
			case 'default': {
				const previous = findBrain('brain');
				const text = t(
					'bpick.default_msg',
					{ name: brain.label, old: previous ? previous.label : '' },
					'{name} becomes the default brain: work that names no brain runs there. {old} becomes an ordinary brain you can delete.',
				);
				return (
					'<div class="bp-form">' +
					messageHtml(text) +
					err +
					btnPair(
						'cancel',
						'make-default',
						t('bpick.default_go', null, 'Make default'),
						'primary',
						busy,
					) +
					'</div>'
				);
			}
			case 'delete': {
				const confirmed = form.text.trim() === brain.brainName;
				const folder = esc(brain.brainName);
				const warning = t(
					'bpick.delete_msg',
					{ name: brain.label },
					'{name} goes to the trash for 30 days, then it is gone; other synced machines delete it too. Export it first if in doubt.',
				);
				const ask = esc(t('bpick.delete_type', null, 'Type the folder name to confirm:'));
				return (
					'<div class="bp-form danger">' +
					messageHtml(warning) +
					tiesHtml(form.ties) +
					`<div class="bp-form-msg">${ask} <b>${folder}</b></div>` +
					`<input class="bp-in" data-in="confirm" autocomplete="off" spellcheck="false" placeholder="${folder}" value="${esc(form.text)}">` +
					err +
					btnPair(
						'cancel',
						'really',
						t('bpick.delete_go', null, 'Delete brain'),
						'red',
						busy || !confirmed,
					) +
					'</div>'
				);
			}
			case 'forget': {
				const text = t(
					'bpick.forget_msg',
					{ name: brain.label },
					'Remove {name} from the list? The files in the folder stay where they are.',
				);
				return (
					'<div class="bp-form danger">' +
					messageHtml(text) +
					err +
					btnPair(
						'cancel',
						'really',
						t('bpick.forget', null, 'Remove from the list'),
						'red',
						busy,
					) +
					'</div>'
				);
			}
			default:
				return '';
		}
	}
	function newFormHtml() {
		const form = panel.edit;
		if (!form || form.kind !== 'new') return '';
		const placeholder = esc(t('bpick.new_ph', null, 'New brain name'));
		const blocked = !!form.busy || !form.text.trim();
		return (
			'<div class="bp-form bp-form-new">' +
			`<input class="bp-in" data-in="new" maxlength="60" placeholder="${placeholder}" value="${esc(form.text)}">` +
			errorHtml(form) +
			btnPair('cancel', 'create', t('bpick.create', null, 'Create'), 'primary', blocked) +
			'</div>'
		);
	}
	function importHtml() {
		const file = upload.file;
		const lead = t(
			'bpick.import_lead',
			null,
			'Choose a .zip exported by Naota, on this machine or another. Naota makes a NEW brain from it and never touches the brains you have.',
		);
		const chosen = file
			? `<span class="bp-file">${esc(file.name)} · ${esc(sizeText(file.size))}</span>`
			: '';
		const status = upload.msg
			? `<div class="${upload.err ? 'bp-form-err' : 'bp-form-msg bp-progress'}">${esc(upload.msg)}</div>`
			: '';
		const namePlaceholder = esc(
			t('bpick.import_name_ph', null, 'Leave empty to keep the name in the file'),
		);
		return (
			'<div class="bp-import">' +
			`<p class="bp-form-msg">${esc(lead)}</p>` +
			`<label class="bp-drop">${icon('upload-cloud')}` +
			`<span>${esc(t('bpick.import_drop', null, 'Drop the file here or tap to choose'))}</span>` +
			chosen +
			`<input type="file" class="bp-file-in" accept=".zip,application/zip"${upload.busy ? ' disabled' : ''}></label>` +
			`<label class="bp-field"><span>${esc(t('bpick.import_name', null, 'New brain name'))}</span>` +
			`<input class="bp-in" data-in="import-name" maxlength="60" placeholder="${namePlaceholder}" value="${esc(upload.name)}"></label>` +
			status +
			btnPair(
				'import-cancel',
				'import-go',
				t('bpick.import_go', null, 'Upload'),
				'primary',
				upload.busy || !file,
			) +
			'</div>'
		);
	}
	function sizeText(bytes) {
		const n = Number(bytes) || 0;
		const MB = 1024 * 1024;
		if (n >= 1024 * MB) return (n / 1024 / MB).toFixed(1) + ' GB';
		if (n >= MB) return (n / MB).toFixed(1) + ' MB';
		return Math.max(1, Math.round(n / 1024)) + ' KB';
	}

	// ---- drawing the panel ----

	function drawList() {
		if (!dom.pop) return;
		drawHead();
		const list = dom.list;
		if (panel.reorder) {
			const rows = panel.draftOrder;
			list.innerHTML = rows.map((brain, i) => reorderRowHtml(brain, i, rows.length)).join('');
			return;
		}
		// A redraw (a count arriving, the list reloading) must leave the caret in the box being typed in.
		const focused = document.activeElement;
		const typingIn =
			focused && focused.getAttribute && list.contains(focused)
				? focused.getAttribute('data-in')
				: null;
		const caretStart = typingIn ? focused.selectionStart : 0;
		const caretEnd = typingIn ? focused.selectionEnd : 0;
		if (panel.view === 'import') list.innerHTML = importHtml();
		else drawRows();
		if (!typingIn) return;
		const box = list.querySelector(`[data-in="${typingIn}"]`);
		if (!box) return;
		box.focus();
		try {
			box.setSelectionRange(caretStart, caretEnd);
		} catch (e) {}
	}
	function drawRows() {
		const wanted = fold(panel.query.trim());
		const shown = listBrains().filter((b) => !wanted || fold(b.label).includes(wanted));
		let html = '';
		let lastGroup = '';
		for (const brain of shown) {
			if (brain.group && brain.group !== lastGroup) {
				html += `<div class="bp-group">${esc(brain.group)}</div>`;
				lastGroup = brain.group;
			}
			html += rowHtml(brain);
		}
		const empty = `<div class="bp-empty">${esc(t('bpick.empty', null, 'No brain matches.'))}</div>`;
		dom.list.innerHTML = newFormHtml() + (html || empty);
	}

	// A sheet on a phone; on a wide screen a dropdown under the button, kept inside the window.
	function place() {
		const pop = dom.pop;
		if (isPhone()) {
			pop.classList.add('sheet');
			pop.style.left = pop.style.top = pop.style.width = '';
			return;
		}
		pop.classList.remove('sheet');
		const anchor = button.getBoundingClientRect();
		const width = Math.max(360, Math.min(420, anchor.width + 170));
		pop.style.width = width + 'px';
		pop.style.left = Math.min(Math.max(8, anchor.left), root.innerWidth - width - 8) + 'px';
		pop.style.top = Math.min(anchor.bottom + 6, root.innerHeight - 200) + 'px';
	}

	function openPanel() {
		build();
		Object.assign(panel, {
			open: true,
			reorder: false,
			query: '',
			edit: null,
			view: 'list',
			note: '',
		});
		dom.search.value = '';
		dom.err.hidden = true;
		if (!upload.busy) upload = blankUpload();
		drawList();
		place();
		dom.shade.classList.add('open');
		dom.pop.classList.add('open');
		button.setAttribute('aria-expanded', 'true');
		document.addEventListener('keydown', onKey, true);
		root.addEventListener('resize', place);
		// Focus the search box on a long list, else the current brain; never on a phone, where focus raises the keyboard.
		if (!isPhone()) {
			if (!dom.pop.querySelector('.bp-search-wrap').hidden) {
				dom.search.focus();
			} else {
				const row = dom.list.querySelector('.bp-row.on') || dom.list.querySelector('.bp-row');
				if (row) row.focus();
			}
		}
		const currentRow = dom.list.querySelector('.bp-row.on');
		if (currentRow && currentRow.scrollIntoView) currentRow.scrollIntoView({ block: 'nearest' });
		// Counts: the current brain first, then the rest; each answer redraws the list.
		const others = listBrains().filter((b) => b.value !== select.value);
		requestCounts(select.value);
		others.forEach((b) => requestCounts(b.value));
	}
	function closePanel() {
		if (!panel.open) return;
		Object.assign(panel, { open: false, reorder: false, draftOrder: null, edit: null });
		dom.shade.classList.remove('open');
		dom.pop.classList.remove('open');
		button.setAttribute('aria-expanded', 'false');
		document.removeEventListener('keydown', onKey, true);
		root.removeEventListener('resize', place);
		if (!isPhone()) button.focus();
	}
	button.addEventListener('click', () => {
		if (panel.open) closePanel();
		else openPanel();
	});

	// Choose a brain: exactly what picking in the old <select> did.
	function pick(value) {
		closePanel();
		if (value == null || value === select.value) return;
		select.value = value;
		select.dispatchEvent(new Event('change', { bubbles: true }));
	}

	// Escape backs out one step at a time: reorder, then an open form, then the upload view, then the panel.
	function onKey(e) {
		if (e.key !== 'Escape') return;
		e.preventDefault();
		e.stopPropagation();
		if (panel.reorder) {
			panel.reorder = false;
			panel.draftOrder = null;
			drawList();
		} else if (panel.edit) {
			panel.edit = null;
			drawList();
		} else if (panel.view === 'import' && !upload.busy) {
			panel.view = 'list';
			drawList();
		} else {
			closePanel();
		}
	}
	const focusableRows = () => dom.list.querySelectorAll('.bp-row[tabindex]');
	function focusRow(index) {
		const row = focusableRows()[index];
		if (row) row.focus();
	}
	// Enter in a form's box presses that form's main button.
	const ENTER_PRESSES = {
		rename: 'save',
		confirm: 'really',
		new: 'create',
		'import-name': 'import-go',
	};
	function onListKey(e) {
		const box = e.target.getAttribute && e.target.getAttribute('data-in');
		if (box) {
			if (e.key !== 'Enter') return;
			e.preventDefault();
			const act = ENTER_PRESSES[box];
			const go = act && dom.list.querySelector(`[data-act="${act}"]`);
			if (go && !go.disabled) go.click();
			return;
		}
		const row = e.target.closest && e.target.closest('.bp-row[tabindex]');
		if (!row || e.target !== row) return;
		const rows = Array.from(focusableRows());
		const at = rows.indexOf(row);
		switch (e.key) {
			case 'ArrowDown':
				e.preventDefault();
				focusRow(Math.min(rows.length - 1, at + 1));
				break;
			case 'ArrowUp':
				e.preventDefault();
				if (at === 0 && !dom.pop.querySelector('.bp-search-wrap').hidden) dom.search.focus();
				else focusRow(Math.max(0, at - 1));
				break;
			case 'Enter':
			case ' ':
				e.preventDefault();
				pick(row.dataset.value);
				break;
		}
	}
	function onListClick(e) {
		const closest = (selector) => e.target.closest && e.target.closest(selector);
		const arrow = closest('.bp-arrow');
		if (arrow && panel.reorder) {
			const from = +arrow.closest('.bp-row').dataset.i;
			const to = from + +arrow.dataset.move;
			panel.draftOrder = moveItem(panel.draftOrder, from, to);
			drawList();
			// Keep focus on the same arrow of the moved row, so it can be pressed again.
			const same = dom.list.querySelector(
				`.bp-row[data-i="${to}"] .bp-arrow[data-move="${arrow.dataset.move}"]`,
			);
			if (same && !same.disabled) same.focus();
			return;
		}
		if (panel.reorder) return;
		const action = closest('[data-act]');
		if (action) {
			e.stopPropagation();
			if (!action.disabled) onAct(action.getAttribute('data-act'), action.closest('.bp-row'));
			return;
		}
		if (closest('.bp-form, .bp-import')) return;
		const row = closest('.bp-row');
		if (row) pick(row.dataset.value);
	}

	// ---- row actions and forms ----

	function showNote(text) {
		panel.note = text || '';
		dom.err.hidden = true;
		drawList();
	}
	function showError(text) {
		dom.err.textContent = text;
		dom.err.hidden = false;
	}
	const brains = () => root.NaotaBrains;

	function onAct(act, row) {
		const form = panel.edit;
		const value = row ? row.dataset.value : form && form.value;
		const brain = value != null ? findBrain(value) : null;
		if (act === 'cancel') {
			panel.edit = null;
			drawList();
			return;
		}
		if (brain) {
			if (act === 'export') return exportBrain(brain);
			if (act === 'rename') return toggleEdit('rename', brain.value, brain.label);
			if (act === 'delete' || act === 'forget' || act === 'default') {
				toggleEdit(act, brain.value, '');
				if (act === 'delete' && panel.edit && panel.edit.kind === 'delete') loadTies(panel.edit);
				return;
			}
		}
		if (act === 'import-cancel') {
			if (!upload.busy) {
				panel.view = 'list';
				drawList();
			}
			return;
		}
		if (act === 'import-go') return uploadBrain();
		if (!form) return;
		const typed = form.text.trim();
		const api = brains();
		if (act === 'create') {
			run(api && api.create(form.text), (r) =>
				t('bpick.created', { name: r.name || typed }, 'Created {name}.'),
			);
		}
		if (act === 'save') {
			run(api && api.rename(form.value, form.text), (r) =>
				t('bpick.renamed', { name: r.label || typed }, 'Renamed to {name}.'),
			);
		}
		if (act === 'make-default') {
			const target = findBrain(form.value);
			const newName = target ? target.label : '';
			run(api && api.setDefault && api.setDefault(form.value), (r) =>
				t('bpick.default_done', { name: r.label || newName }, '{name} is now the default brain.'),
			);
		}
		if (act === 'really') {
			const target = findBrain(form.value);
			const name = target ? target.label : '';
			if (form.kind === 'forget') {
				run(api && api.forget(form.value), () =>
					t('bpick.forgot', { name: name }, 'Removed {name} from the list.'),
				);
			} else {
				run(api && api.remove(form.value, form.text), () =>
					t('bpick.deleted', { name: name }, 'Deleted {name} (kept in the trash for 30 days).'),
				);
			}
		}
	}
	// Ask the server what a delete would stop; the form redraws once it answers (drawList keeps the typing).
	function loadTies(form) {
		if (typeof fetch !== 'function') return;
		fetch('/brains/ties?brain=' + encodeURIComponent(form.value))
			.then((resp) => resp.json())
			.then((body) => {
				if (!body || !body.ok) return;
				form.ties = body;
				if (panel.edit === form) drawList();
			})
			.catch(() => {});
	}
	// Open the form of this kind on this row, or close it when it is already the open one.
	function toggleEdit(kind, value, text) {
		const same = panel.edit && panel.edit.kind === kind && panel.edit.value === value;
		panel.edit = same ? null : { kind: kind, value: value, text: text || '', err: '', busy: false };
		dom.err.hidden = true;
		drawList();
		if (!panel.edit) return;
		const formEl = dom.list.querySelector('.bp-form');
		if (formEl && formEl.scrollIntoView) formEl.scrollIntoView({ block: 'nearest' });
		const box = formEl && formEl.querySelector('input');
		if (!box || isPhone()) return;
		box.focus();
		if (kind === 'rename') box.select();
	}
	// One brains-ui.js call. The form shows busy, then either closes with a line of news or shows the error under it.
	function run(promise, describe) {
		const form = panel.edit;
		if (!form || !promise) return;
		form.busy = true;
		form.err = '';
		drawList();
		const failed = (message) => {
			form.busy = false;
			form.err = message;
			if (panel.edit === form) drawList();
		};
		Promise.resolve(promise).then(
			(result) => {
				const outcome = result || {};
				if (!outcome.ok) return failed(outcome.error || netError());
				if (panel.edit === form) panel.edit = null;
				if (panel.open) showNote(describe(outcome));
			},
			() => failed(netError()),
		);
	}
	function onListInput(e) {
		const box = e.target.getAttribute && e.target.getAttribute('data-in');
		if (!box) return;
		if (box === 'import-name') {
			upload.name = e.target.value;
			return;
		}
		const form = panel.edit;
		if (!form) return;
		form.text = e.target.value;
		// Only the button whose state depends on the text is touched; the list is not redrawn on every key.
		if (box === 'confirm') {
			const go = dom.list.querySelector('[data-act="really"]');
			const brain = findBrain(form.value);
			if (go) go.disabled = !!form.busy || !brain || form.text.trim() !== brain.brainName;
		}
		if (box === 'new') {
			const go = dom.list.querySelector('[data-act="create"]');
			if (go) go.disabled = !!form.busy || !form.text.trim();
		}
	}
	function onListChange(e) {
		const input = e.target;
		if (!input.classList || !input.classList.contains('bp-file-in')) return;
		upload.file = (input.files && input.files[0]) || null;
		upload.msg = '';
		upload.err = false;
		drawList();
	}
	function onFootClick(e) {
		const footBtn = e.target.closest && e.target.closest('[data-foot]');
		if (!footBtn) return;
		const kind = footBtn.getAttribute('data-foot');
		dom.err.hidden = true;
		panel.note = '';
		if (kind === 'new') {
			panel.query = '';
			dom.search.value = '';
			toggleEdit('new', '', '');
			dom.list.scrollTop = 0;
		} else if (kind === 'import') {
			panel.edit = null;
			panel.view = 'import';
			drawList();
		} else if (kind === 'folder') {
			// The outside-folder browser is in app.js behind its old, now hidden, button: open it the same way.
			closePanel();
			const legacy = document.getElementById('pickFolderBtn');
			if (legacy) legacy.click();
		}
	}

	// ---- export and upload ----

	// GET or POST, always resolving to the JSON body (or {}) plus `_status` and `_ok` (HTTP ok and body.ok).
	function getJson(url, opts) {
		return fetch(url, Object.assign({ credentials: 'same-origin' }, opts || {})).then((resp) =>
			resp
				.json()
				.catch(() => ({}))
				.then((body) => {
					const out = body || {};
					out._status = resp.status;
					out._ok = resp.ok && !!out.ok;
					return out;
				}),
		);
	}
	function postBody(fields) {
		const form = new FormData();
		Object.keys(fields).forEach((name) => form.append(name, fields[name]));
		return { method: 'POST', body: form };
	}
	// A line of news (or an error) in the panel, only while it is open.
	function notify(text, isError) {
		if (!panel.open) return;
		if (!isError) return showNote(text);
		panel.note = '';
		drawList();
		showError(text);
	}
	function startDownload(url, filename) {
		const link = document.createElement('a');
		link.href = url;
		link.download = filename || '';
		link.style.display = 'none';
		document.body.appendChild(link);
		link.click();
		setTimeout(() => link.remove(), 1000);
	}

	// Export: the server packs in the background while the page polls, then the finished file downloads. Packing a big
	// brain takes longer than a proxy such as Cloudflare Tunnel waits for one reply, so a single request would fail.
	// Polling carries on with the panel closed, and the file still arrives.
	async function exportBrain(brain) {
		const waitingText = () =>
			t('bpick.export_wait', { name: brain.label }, 'Getting {name} ready...');
		const exportFailed = (body) =>
			notify(body.error || t('bpick.export_err', null, 'Could not export.'), true);
		notify(waitingText());
		let started;
		try {
			started = await getJson('/brains/export/start', postBody({ brain: brain.value }));
		} catch (e) {
			notify(netError(), true);
			return;
		}
		if (!started._ok) return exportFailed(started);
		const jobId = started.id;
		const statusUrl = '/brains/export/status?id=' + encodeURIComponent(jobId);
		let misses = 0;
		for (;;) {
			let job;
			try {
				job = await getJson(statusUrl);
			} catch (e) {
				if (++misses > 5) return notify(netError(), true);
				await wait(1500);
				continue;
			}
			if (!job._ok) {
				if (job._status === 404 || ++misses > 5) return exportFailed(job);
				await wait(1500);
				continue;
			}
			misses = 0;
			if (job.status === 'error') return exportFailed(job);
			if (job.status === 'done') {
				notify(
					t(
						'bpick.export_ready',
						{ name: brain.label, n: job.total },
						'{name} is packed ({n} files); the download is starting.',
					),
				);
				startDownload('/brains/export/file?id=' + encodeURIComponent(jobId), job.name);
				return;
			}
			if (job.status === 'pack' && job.total) {
				const progress = {
					name: brain.label,
					done: Number(job.done).toLocaleString(),
					total: Number(job.total).toLocaleString(),
				};
				notify(t('bpick.packing', progress, 'Packing {name}: {done}/{total} files...'));
			} else {
				notify(waitingText());
			}
			await wait(800);
		}
	}

	// Send one piece of the upload; resolves (never rejects) to {status, d}, status 0 when the network failed.
	function sendPiece(id, offset, blob, onProgress) {
		return new Promise((resolve) => {
			const xhr = new XMLHttpRequest();
			xhr.open('POST', '/brains/import/chunk?id=' + encodeURIComponent(id) + '&offset=' + offset);
			xhr.setRequestHeader('Content-Type', 'application/octet-stream');
			xhr.upload.onprogress = (e) => {
				if (e.lengthComputable) onProgress(e.loaded);
			};
			xhr.onload = () => {
				let body = {};
				try {
					body = JSON.parse(xhr.responseText || '{}') || {};
				} catch (e) {}
				resolve({ status: xhr.status, d: body });
			};
			xhr.onerror = () => resolve({ status: 0, d: {} });
			xhr.send(blob);
		});
	}
	// Gateway answers that only mean "try again" (a proxy timing out), as opposed to a real refusal.
	const RETRY_STATUSES = [502, 503, 504, 524];

	// Upload: in pieces of the size the server asks for (32MB), each well under the ~100MB one request may carry
	// through Cloudflare Tunnel. A failed piece is resent from wherever the server says it got to (a 409 carries
	// `received`), at most 5 times in a row. The server then unpacks in the background while the page polls.
	async function uploadBrain() {
		if (!upload.file || upload.busy) return;
		const file = upload.file;
		const total = file.size;
		upload.busy = true;
		upload.err = false;
		const report = (text, isError) => {
			upload.msg = text;
			upload.err = !!isError;
			if (panel.open && panel.view === 'import') drawList();
		};
		const giveUp = (text) => {
			upload.busy = false;
			report(text || t('bpick.import_err', null, 'Upload failed.'), true);
		};
		const percentText = (p) => t('bpick.uploading', { p: p }, 'Uploading... {p}%');
		report(percentText(0));
		let session;
		try {
			session = await getJson('/brains/import/start', postBody({ size: total, name: file.name }));
		} catch (e) {
			return giveUp(netError());
		}
		if (!session._ok) return giveUp(session.error);
		const id = session.id;
		const pieceSize = session.chunk || 32 * 1024 * 1024;
		let sent = 0;
		let tries = 0;
		for (;;) {
			if (sent >= total) break;
			const offset = sent;
			const piece = file.slice(offset, Math.min(total, offset + pieceSize));
			const reply = await sendPiece(id, offset, piece, (loaded) => {
				report(percentText(Math.min(99, Math.floor(((offset + loaded) * 100) / total))));
			});
			if (reply.status === 200 && reply.d.ok) {
				sent = reply.d.received;
				tries = 0;
				continue;
			}
			if (reply.status === 409 && typeof reply.d.received === 'number') {
				sent = reply.d.received;
			} else if (reply.status && !RETRY_STATUSES.includes(reply.status)) {
				return giveUp(reply.d.error);
			}
			if (++tries > 5) return giveUp(netError());
			await wait(1000 * tries);
		}
		report(t('bpick.unpacking', null, 'Unpacking...'));
		let finishing;
		try {
			finishing = await getJson(
				'/brains/import/finish',
				postBody({ id: id, label: upload.name.trim() }),
			);
		} catch (e) {
			return giveUp(netError());
		}
		if (!finishing._ok) return giveUp(finishing.error);
		const statusUrl = '/brains/import/status?id=' + encodeURIComponent(id);
		let misses = 0;
		for (;;) {
			let job;
			try {
				job = await getJson(statusUrl);
			} catch (e) {
				if (++misses > 5) return giveUp(netError());
				await wait(1500);
				continue;
			}
			if (!job._ok) {
				if (job._status === 404 || ++misses > 5) return giveUp(job.error);
				await wait(1500);
				continue;
			}
			if (job.status === 'error') return giveUp(job.error);
			if (job.status === 'done') return importArrived(job.result || {});
			await wait(1000);
		}
	}
	// The new brain is in: say so (and what came in switched off), then let brains-ui.js add it to the list.
	function importArrived(result) {
		const paused = result.paused || {};
		const off = [];
		if (paused.plugins) off.push(t('bpick.off_plugins', { n: paused.plugins }, '{n} plugin(s)'));
		if (paused.loops) off.push(t('bpick.off_loops', { n: paused.loops }, '{n} loop(s)'));
		if (paused.reminders) {
			off.push(t('bpick.off_reminders', { n: paused.reminders }, '{n} reminder(s)'));
		}
		let text = t(
			'bpick.imported',
			{ name: result.label || result.name, n: result.files },
			'Uploaded {name} ({n} files).',
		);
		if (off.length) {
			text +=
				' ' +
				t(
					'bpick.imported_off',
					{ what: off.join(', ') },
					'{what} arrived switched off; turn them on where they live if you want them.',
				);
		}
		upload = blankUpload();
		panel.view = 'list';
		const api = brains();
		const adopted = api && api.adopt ? api.adopt(result.path) : null;
		Promise.resolve(adopted).then(() => {
			if (panel.open) showNote(text);
		});
	}

	// ---- reorder ----

	function startReorder() {
		panel.draftOrder = movableBrains();
		panel.reorder = true;
		dom.err.hidden = true;
		drawList();
	}
	function leaveReorder() {
		panel.reorder = false;
		panel.draftOrder = null;
	}
	function finishReorder() {
		const order = orderFromOptions(panel.draftOrder);
		const before = orderFromOptions(movableBrains());
		if (order.join('\n') === before.join('\n')) {
			leaveReorder();
			drawList();
			return;
		}
		panel.saving = true;
		drawHead();
		const form = new FormData();
		form.append('order', JSON.stringify(order));
		fetch('/brains/order', { method: 'POST', body: form })
			.then((resp) =>
				resp
					.json()
					.catch(() => ({}))
					.then((body) => ({ ok: resp.ok && body && body.ok, d: body })),
			)
			.then((res) => {
				panel.saving = false;
				if (!res.ok) throw new Error((res.d && res.d.error) || '');
				leaveReorder();
				const api = brains();
				const reload = api && api.reload;
				return Promise.resolve(reload ? reload() : null).then(() => {
					if (panel.open) drawList();
				});
			})
			.catch((err) => {
				panel.saving = false;
				dom.err.textContent =
					(err && err.message) || t('bpick.save_err', null, 'Could not save the order.');
				dom.err.hidden = false;
				if (panel.open) drawHead();
			});
	}

	// Drag a row by its handle (mouse, pen or finger). The row follows the pointer and the rows it passes slide aside,
	// using each row's midpoint as the switch line.
	function onGrab(e) {
		if (!panel.reorder) return;
		const grip = e.target.closest && e.target.closest('.bp-grip');
		if (!grip) return;
		const dragged = grip.closest('.bp-row');
		e.preventDefault();
		const rows = Array.from(dom.list.querySelectorAll('.bp-row'));
		const from = rows.indexOf(dragged);
		let to = from;
		const startY = e.clientY;
		const midpoints = rows.map((row) => {
			const box = row.getBoundingClientRect();
			return box.top + box.height / 2;
		});
		const rowHeight = dragged.getBoundingClientRect().height;
		dragged.classList.add('dragging');
		try {
			grip.setPointerCapture(e.pointerId);
		} catch (err) {}
		function onMove(ev) {
			const dy = ev.clientY - startY;
			dragged.style.transform = 'translateY(' + dy + 'px)';
			const y = midpoints[from] + dy;
			// Above: the first earlier row whose middle the pointer passed. Below: the last later row it passed.
			const above = midpoints.findIndex((mid, k) => k < from && y < mid);
			to = above >= 0 ? above : from;
			for (let k = midpoints.length - 1; k > from; k--) {
				if (y > midpoints[k]) {
					to = k;
					break;
				}
			}
			rows.forEach((row, k) => {
				if (row === dragged) return;
				let shift = 0;
				if (from < to && k > from && k <= to) shift = -rowHeight;
				if (from > to && k < from && k >= to) shift = rowHeight;
				row.style.transform = shift ? 'translateY(' + shift + 'px)' : '';
			});
		}
		function onRelease() {
			grip.removeEventListener('pointermove', onMove);
			grip.removeEventListener('pointerup', onRelease);
			grip.removeEventListener('pointercancel', onRelease);
			rows.forEach((row) => {
				row.style.transform = '';
			});
			dragged.classList.remove('dragging');
			if (to !== from) panel.draftOrder = moveItem(panel.draftOrder, from, to);
			drawList();
		}
		grip.addEventListener('pointermove', onMove);
		grip.addEventListener('pointerup', onRelease);
		grip.addEventListener('pointercancel', onRelease);
	}
})(typeof window !== 'undefined' ? window : null);
