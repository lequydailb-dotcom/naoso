// ============================================
// NAOTA - Studio: Agents / Skills / Workflows
// ============================================
(function () {
	// Dates and numbers follow the interface language chosen in i18n, not a fixed "vi-VN":
	// an English screen with Vietnamese-style dates reads as half translated.
	const uiLocale = () => (window.NaotaI18n && NaotaI18n.locale()) || 'vi-VN';
	const editor = document.getElementById('studioEditor');
	const currentBrain = () => (window.currentBrainPath ? currentBrainPath() : 'brain');

	const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const escHtml = (text) => (text || '').replace(/[&<>"']/g, (ch) => ESCAPES[ch]);

	// The (i) toggle and its folded text come from info-tip.js. Without that file the text
	// is drawn open, so nothing is lost.
	const infoToggle = () => (window.NaotaInfo ? window.NaotaInfo.btn(t('info.more')) : '');
	const infoPanel = (html) =>
		window.NaotaInfo ? window.NaotaInfo.body(html) : `<div class="info-body">${html}</div>`;

	const REQUEST_TIMEOUT_MS = 12000;

	// Every call resolves: a slow or dead server gives {} after 12 seconds, so a page shows
	// its empty state instead of hanging on "Loading..." forever.
	async function requestJson(url, options) {
		const abort = new AbortController();
		const timer = setTimeout(() => abort.abort(), REQUEST_TIMEOUT_MS);
		try {
			const response = await fetch(url, { ...options, signal: abort.signal });
			return await response.json();
		} catch (err) {
			return {};
		} finally {
			clearTimeout(timer);
		}
	}

	function toFormData(fields) {
		const form = new FormData();
		for (const [key, value] of Object.entries(fields)) form.append(key, value);
		return form;
	}

	const brainQuery = () => `brain=${encodeURIComponent(currentBrain())}`;
	const postForm = (url, fields) => requestJson(url, { method: 'POST', body: toFormData(fields) });

	// ---------- Data behind the assistant form ----------
	// The workspace page rebuilds the assistant form on every click to another assistant. Each
	// build wanted the skill list and /settings (which probes every CLI binary on disk), racing
	// the page's own requests for the browser's six connections. Between two clicks neither
	// changes, so the pair is kept briefly, per brain; forgetFormCache() drops it after an edit.
	const FORM_TTL = 20000;
	let formCache = null;

	async function loadFormSources() {
		const brain = currentBrain();
		const fresh = formCache && formCache.brain === brain && Date.now() - formCache.at < FORM_TTL;
		if (fresh) return formCache.sources;
		const sources = await Promise.all([
			requestJson(`/skills?brain=${encodeURIComponent(brain)}`),
			requestJson('/settings'),
		]);
		// A failed request comes back as {}. Keeping that for 20 seconds would open a form with
		// no skills and no models and no word about why, so only a real answer is kept.
		const [skillData, settings] = sources;
		if ((skillData && skillData.skills) || (settings && settings.model)) {
			formCache = { brain, at: Date.now(), sources };
		}
		return sources;
	}

	function forgetFormCache() {
		formCache = null;
	}

	// Lists ask for the light assistant entries (`/agents?prompt=0`, a few KB instead of
	// hundreds), so the editor fetches the one assistant it opens, prompt included.
	// Returns null for a new assistant, the entry itself when it already has a prompt, and
	// false when the fetch failed: an empty prompt box would look like an assistant without a
	// prompt, and one click on Save would silently wipe the real one.
	async function fetchFullAgent(agent) {
		if (!agent || !agent.slug) return null;
		if (typeof agent.prompt === 'string') return agent;
		const url = `/agents/get?slug=${encodeURIComponent(agent.slug)}&${brainQuery()}`;
		let full = await requestJson(url);
		// A bare {} is a timeout or dropped connection, unlike {error}, where the server says
		// the assistant does not exist. A server busy with one chat turn is enough to miss the
		// first try, so one retry comes before the error message.
		if (full && !full.error && typeof full.prompt !== 'string') full = await requestJson(url);
		if (!full || typeof full.prompt !== 'string') return false;
		return { ...agent, ...full };
	}

	// Switching brain makes the cached form data wrong at once.
	const brainSelect = document.getElementById('graphSource');
	if (brainSelect) brainSelect.addEventListener('change', forgetFormCache);

	// ---------- Export and import ----------
	// One slug or a list: the server packs everything into a single .zip either way.
	function exportUrl(kind, slug) {
		const slugs = Array.isArray(slug) ? slug.join(',') : slug;
		return `/export?kind=${kind}&slug=${encodeURIComponent(slugs)}&${brainQuery()}&deps=1`;
	}

	function exportItem(kind, slug) {
		window.open(exportUrl(kind, slug), '_blank');
	}

	// Ticked items per kind, exported together as one package.
	const picked = { workflow: new Set(), agent: new Set(), skill: new Set() };

	function downloadPicked(kind) {
		const slugs = [...picked[kind]];
		if (slugs.length) window.open(exportUrl(kind, slugs), '_blank');
	}

	function refreshDownloadButton(kind, buttonId) {
		const button = document.getElementById(buttonId);
		if (!button) return;
		const count = picked[kind].size;
		button.disabled = !count;
		button.textContent = t('studio.dl_sel') + (count ? ` (${count})` : '');
	}

	function bindPickBox(kind, buttonId, box, slug) {
		box.onchange = () => {
			if (box.checked) picked[kind].add(slug);
			else picked[kind].delete(slug);
			refreshDownloadButton(kind, buttonId);
		};
		box.checked = picked[kind].has(slug);
	}

	// Select all, or clear when everything shown is already ticked. `boxClass` finds every
	// tick box of the page so they all follow.
	function togglePickAll(kind, buttonId, boxClass, visibleSlugs) {
		const allTicked = visibleSlugs.length && visibleSlugs.every((slug) => picked[kind].has(slug));
		picked[kind] = new Set(allTicked ? [] : visibleSlugs);
		for (const box of document.querySelectorAll('.' + boxClass)) {
			box.checked = picked[kind].has(box.dataset.slug);
		}
		refreshDownloadButton(kind, buttonId);
	}

	function importSummary(result) {
		const listOrNone = (names) => (names && names.length ? names.join(', ') : t('studio.none'));
		let text =
			`${t('studio.import_done')}\n` +
			`• ${t('studio.imported')} ${listOrNone(result.imported)}\n` +
			`• ${t('studio.skipped')} ${listOrNone(result.skipped)}`;
		if (result.errors && result.errors.length) {
			text += `\n• ${t('studio.errors')} ${result.errors.join('; ')}`;
		}
		return text;
	}

	async function uploadImport(file, reload) {
		const overwrite = confirm(t('studio.import_confirm'));
		const form = new FormData();
		form.append('file', file);
		form.append('brain', currentBrain());
		form.append('overwrite', overwrite ? '1' : '0');
		let result;
		try {
			const response = await fetch('/import', { method: 'POST', body: form });
			result = await response.json();
		} catch (err) {
			alert(t('studio.upload_err') + ' ' + err.message);
			return;
		}
		if (result && result.error) {
			alert(t('studio.import_fail') + ' ' + result.error);
			return;
		}
		alert(importSummary(result));
		if (reload) reload();
	}

	function importItems(reload) {
		const chooser = document.createElement('input');
		chooser.type = 'file';
		chooser.accept = '.zip,.md,.skill,application/zip';
		chooser.onchange = () => {
			if (chooser.files && chooser.files.length) uploadImport(chooser.files[0], reload);
		};
		chooser.click();
	}

	const refreshStats = () => {
		if (window.loadBrainStats) window.loadBrainStats();
	};

	// The server answers a failed save with a machine code (agent_avatar.py raises
	// ValueError("avatar_shape")). Known codes get a sentence, others the generic one. The
	// table has no prototype, so a code named "__proto__" cannot pick up Object.prototype.
	const SAVE_ERROR_KEYS = Object.assign(Object.create(null), {
		avatar_shape: 'ws.err_avatar_shape',
		avatar_palette: 'ws.err_avatar_palette',
		avatar_color: 'ws.err_avatar_palette',
		avatar_eye: 'ws.err_avatar_eye',
		avatar_eye_color: 'ws.err_avatar_eye',
		avatar_eye_size: 'ws.err_avatar_eye',
	});
	const saveErrorText = (code) =>
		t(SAVE_ERROR_KEYS[String(code == null ? '' : code)] || 'ws.save_failed');

	// ---------- Group frame shared by the Workflows, Agents and Skills pages ----------
	// One frame for all three: a group column, a search box and a slot each page fills with
	// its own cards. Same `group` frontmatter field, same default group, same filtering and
	// the same phone layout; three hand copies would drift apart at the first edit.
	const DEFAULT_GROUP = 'Chung';
	const groupOf = (item) => (item && String(item.group || '').trim()) || DEFAULT_GROUP;

	// Lowercase without accents, so typing "viet email" finds "Viết email".
	function foldAccents(text) {
		let plain = String(text == null ? '' : text);
		try {
			plain = plain.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
		} catch (err) {
			// No normalize(): search still works, only accented matches are missed.
		}
		return plain.replace(/[\u0111\u0110]/g, 'd').toLowerCase();
	}

	function countGroups(items) {
		const counts = {};
		for (const item of items || []) {
			const group = groupOf(item);
			counts[group] = (counts[group] || 0) + 1;
		}
		return counts;
	}

	// Agents carry several TAGS where workflows and skills carry one group. A tagged agent is
	// counted under each of its tags but listed once. The "untagged" bucket starts with a
	// space, which no real tag can (the server trims them), and survives a data attribute.
	const TAG_NONE = ' none';

	function tagsOf(item) {
		if (item && Array.isArray(item.tags)) return item.tags.map(String);
		const group = String((item && item.group) || '').trim();
		return group && group !== DEFAULT_GROUP ? [group] : [];
	}

	// The server sends `tag_keys` (Unicode casefold), the same identity the workspace page
	// uses. NFC plus toLowerCase only covers an older server that does not send them yet.
	// "ALL" in capitals can never be a casefolded key, so it cannot collide with a tag.
	function tagKey(name) {
		let key = String(name == null ? '' : name);
		try {
			key = key.normalize('NFC');
		} catch (err) {
			// Without normalize() the lowercase key is still usable.
		}
		return key.toLowerCase();
	}

	function tagPairs(item) {
		const names = tagsOf(item);
		const serverKeys =
			item && Array.isArray(item.tag_keys) && item.tag_keys.length === names.length
				? item.tag_keys.map(String)
				: null;
		return names.map((name, index) => ({
			ten: name,
			key: serverKeys ? serverKeys[index] : tagKey(name),
		}));
	}

	function countTags(items) {
		const buckets = new Map();
		let untagged = 0;
		for (const item of items || []) {
			const pairs = tagPairs(item);
			if (!pairs.length) untagged++;
			for (const pair of pairs) {
				if (!buckets.has(pair.key)) buckets.set(pair.key, { ten: pair.ten, key: pair.key, n: 0 });
				buckets.get(pair.key).n++;
			}
		}
		const tags = [...buckets.values()].sort((x, y) => x.ten.localeCompare(y.ten, uiLocale()));
		return { tags, khong: untagged };
	}

	// The column's categories: ALL plus groups, or ALL, untagged and tags on the agent page.
	function frameCategories(items, byTag) {
		if (byTag) {
			const counted = countTags(items);
			const byKey = new Map(counted.tags.map((tag) => [tag.key, tag]));
			return {
				keys: ['ALL', TAG_NONE, ...counted.tags.map((tag) => tag.key)],
				count: (key) => (key === TAG_NONE ? counted.khong : (byKey.get(key) || { n: 0 }).n),
				label: (key) =>
					key === TAG_NONE ? t('ws.tag_none') : (byKey.get(key) || { ten: key }).ten,
			};
		}
		const counts = countGroups(items);
		return {
			keys: ['ALL', ...Object.keys(counts).sort((x, y) => x.localeCompare(y, uiLocale()))],
			count: (key) => counts[key],
			label: (key) => key,
		};
	}

	// The frame's HTML: group column, search box and an empty slot (o.bodyId) the page fills.
	// `o.laTag` makes the column list tags (agent page).
	function groupFrameHtml(items, state, o) {
		const cats = frameCategories(items, o.laTag);
		const allLabel = o.laTag ? t('ws.tag_all') : t('studio.all');
		const title = o.laTag ? t('studio.tags') : t('studio.groups');
		const nameOf = (key) => (key === 'ALL' ? escHtml(allLabel) : escHtml(cats.label(key)));
		const countOf = (key) => (key === 'ALL' ? items.length : cats.count(key));
		const column = cats.keys
			.map(
				(key) =>
					`<div class="gr-cat ${state.cat === key ? 'sel' : ''}" data-cat="${escHtml(key)}">` +
					`<span>${nameOf(key)}</span><span class="n">${countOf(key)}</span></div>`,
			)
			.join('');
		// Phones get one dropdown instead of the column, which ran off the screen past three groups.
		const options = cats.keys
			.map(
				(key) =>
					`<option value="${escHtml(key)}"${state.cat === key ? ' selected' : ''}>` +
					`${nameOf(key)} (${countOf(key)})</option>`,
			)
			.join('');
		const dropdown =
			`<label class="gr-pick"><span>${escHtml(title)}</span>` +
			`<select class="gr-sel" aria-label="${escHtml(title)}">${options}</select></label>`;
		return (
			'<div class="gr">' +
			`<div class="gr-side"><div class="sec">${escHtml(title)}</div>${dropdown}${column}</div>` +
			'<div class="gr-main">' +
			`<div class="gr-bar"><h4>${nameOf(state.cat)}</h4><span class="cnt"></span>` +
			`<input id="${o.searchId}" placeholder="${escHtml(o.searchPh)}" value="${escHtml(state.q)}"></div>` +
			`<div class="${o.bodyCls || ''}" id="${o.bodyId}"></div>` +
			'</div></div>'
		);
	}

	// The list for the chosen group (or tag, when `byTag`) and the search words. `textOf` gives
	// the searchable text of one item.
	function filterByGroup(items, state, textOf, byTag) {
		let shown = items || [];
		if (byTag && state.cat === TAG_NONE) {
			shown = shown.filter((item) => !tagsOf(item).length);
		} else if (byTag && state.cat !== 'ALL') {
			shown = shown.filter((item) => tagPairs(item).some((pair) => pair.key === state.cat));
		} else if (!byTag && state.cat !== 'ALL') {
			shown = shown.filter((item) => groupOf(item) === state.cat);
		}
		const query = foldAccents((state.q || '').trim());
		if (!query) return shown;
		const words = query.split(/\s+/);
		return shown.filter((item) => {
			const haystack = foldAccents(textOf(item));
			return words.every((word) => haystack.includes(word));
		});
	}

	// ---------- Frame wiring ----------
	// Picking a group redraws the whole page (column and heading change); typing redraws only
	// the list, so the caret stays in the search box.
	function wireGroupFrame(panel, state, o) {
		for (const cat of panel.querySelectorAll('.gr-side .gr-cat')) {
			cat.onclick = () => {
				state.cat = cat.dataset.cat;
				o.redraw();
			};
		}
		const dropdown = panel.querySelector('.gr-side .gr-sel');
		if (dropdown) {
			dropdown.onchange = () => {
				state.cat = dropdown.value;
				o.redraw();
			};
		}
		const search = panel.querySelector('#' + o.searchId);
		if (search) {
			search.oninput = () => {
				state.q = search.value;
				o.redrawList();
			};
		}
	}

	function setCountLabel(panel, text) {
		const label = panel.querySelector('.gr-bar .cnt');
		if (label) label.textContent = text;
	}

	// Existing groups offered while typing one, so "Marketing" and "marketing" do not split.
	function groupDatalist(items, id) {
		const names = [...new Set((items || []).map(groupOf))].sort((x, y) =>
			x.localeCompare(y, uiLocale()),
		);
		return `<datalist id="${id}">${names.map((name) => `<option value="${escHtml(name)}">`).join('')}</datalist>`;
	}

	const pageHeader = (buttons) =>
		`<div class="panel-bar"><h3>${escHtml(t('page.workspace.label'))}</h3>` +
		`<div class="pb-actions">${buttons}</div></div>`;

	const ghostButton = (id, label, titleKey, extra) =>
		`<button class="s-btn-ghost" id="${id}"${extra || ''}` +
		`${titleKey ? ` title="${escHtml(t(titleKey))}"` : ''}>${escHtml(label)}</button>`;

	const loadingHtml = () => `<div class="empty pg-loading">${escHtml(t('common.loading'))}</div>`;

	// ---------- Workflows ----------
	// Step variables read as words in the step box ("{{input}}" becomes "the input"). An
	// unknown variable shows its own name rather than vanishing into "...".
	const STEP_VARIABLES = { input: 'studio.var_input', prev: 'studio.var_prev' };

	function readableTask(task) {
		return (task || '').replace(/\{\{\s*([\w.-]+)\s*\}\}/g, (whole, name) =>
			STEP_VARIABLES[name] ? t(STEP_VARIABLES[name]) : name,
		);
	}

	function pipelineHtml(steps) {
		return (steps || [])
			.map((step, index) => {
				const task = readableTask(step.task);
				const taskHtml = task
					? `<div class="wps-task" title="${escHtml(task)}">${escHtml(task)}</div>`
					: '';
				return (
					`<div class="wf-pstep" data-i="${index}">` +
					`<div class="wps-num">${String(index + 1).padStart(2, '0')}</div>` +
					taskHtml +
					`<div class="wps-name">${escHtml(step.agent)}</div>` +
					'</div>'
				);
			})
			.join('');
	}

	const workflowView = { cat: 'ALL', q: '', wfs: [] };

	async function loadWorkflows() {
		injectStudioCss();
		const panel = document.getElementById('panel-workflows');
		// The separate Workflows page now lives inside the workspace page, so this panel is
		// usually absent. Leftover callers (old buttons, default onSaved) must not throw.
		if (!panel) return;
		panel.innerHTML = loadingHtml();
		const data = await requestJson(`/workflows?${brainQuery()}`);
		workflowView.wfs = data.workflows || [];
		// A reload starts a fresh selection: the list may have changed.
		picked.workflow.clear();
		refreshStats();
		drawWorkflowPage();
	}

	const visibleWorkflows = () =>
		filterByGroup(
			workflowView.wfs,
			workflowView,
			(wf) => `${wf.name} ${wf.slug} ${wf.description || ''}`,
		);

	function drawWorkflowPage() {
		const panel = document.getElementById('panel-workflows');
		const all = workflowView.wfs;
		const header = pageHeader(
			ghostButton('wfSelAll', t('studio.selall'), 'studio.selall_title') +
				ghostButton('wfDl', t('studio.dl_sel'), 'studio.dl_title', ' disabled') +
				ghostButton('wfImport', t('studio.import')) +
				ghostButton('seedBtn', t('studio.seed')) +
				`<button class="s-btn" id="newWf">+ ${escHtml(t('page.workspace.label'))}</button>`,
		);
		const body = all.length
			? groupFrameHtml(all, workflowView, {
					bodyId: 'wfCards',
					bodyCls: 'wf-list',
					searchId: 'wfSearch',
					searchPh: t('studio.wf_search_ph'),
				})
			: `<div class="empty">${escHtml(t('studio.wf_empty'))}</div>`;
		panel.innerHTML = header + body;
		const byId = (id) => document.getElementById(id);
		byId('newWf').onclick = () => editWorkflow(null);
		byId('wfImport').onclick = () => importItems(loadWorkflows);
		byId('seedBtn').onclick = async () => {
			await postForm('/studio/seed', { brain: currentBrain() });
			loadWorkflows();
		};
		byId('wfDl').onclick = () => downloadPicked('workflow');
		// "Select all" means what is shown now: the chosen group and the search words.
		byId('wfSelAll').onclick = () =>
			togglePickAll(
				'workflow',
				'wfDl',
				'wf-sel',
				visibleWorkflows().map((wf) => wf.slug),
			);
		refreshDownloadButton('workflow', 'wfDl');
		if (!all.length) return;
		wireGroupFrame(panel, workflowView, {
			searchId: 'wfSearch',
			redraw: drawWorkflowPage,
			redrawList: drawWorkflowList,
		});
		drawWorkflowList();
	}

	function workflowRowHtml(wf, active, longText) {
		const description = wf.description
			? `<div class="wf-desc${longText ? ' j-clamp2' : ''}">${escHtml(wf.description)}</div>`
			: '';
		const action = (cls, label, attrs) => `<button class="${cls}"${attrs || ''}>${label}</button>`;
		return (
			'<div class="wf-header">' +
			`<input type="checkbox" class="wf-sel" data-slug="${escHtml(wf.slug)}" title="${escHtml(t('studio.sel_one'))}">` +
			`<div class="wf-name">${escHtml(wf.name)}${longText ? infoToggle() : ''}</div>` +
			`<span class="wf-badge ${active ? 'ready' : 'off'}">${escHtml(active ? t('studio.ready') : t('studio.archived'))}</span>` +
			`<span class="wf-group">${ic('folder-open')} ${escHtml(groupOf(wf))}</span>` +
			`<span class="wf-count">${(wf.steps || []).length} ${escHtml(t('studio.steps'))}</span>` +
			'<div class="wf-spacer"></div>' +
			'<div class="wf-actions">' +
			action('s-btn run', `▶ ${escHtml(t('studio.run'))}`, active ? ' ' : ' disabled') +
			action('s-btn-ghost edit', escHtml(t('common.edit'))) +
			action('s-btn-ghost archive', escHtml(active ? t('studio.archived') : t('studio.activate'))) +
			action(
				's-btn-ghost exp',
				escHtml(t('studio.export')),
				` title="${escHtml(t('studio.export_title'))}"`,
			) +
			action('s-btn-ghost del', escHtml(t('common.delete'))) +
			'</div></div>' +
			description +
			(longText ? infoPanel(escHtml(wf.description)) : '') +
			`<div class="wf-pipeline">${pipelineHtml(wf.steps)}</div>`
		);
	}

	function workflowRow(wf) {
		const active = wf.status === 'active';
		// A long description shows two lines; the full text sits behind the (i) by the name.
		const longText = String(wf.description || '').length > 80;
		const row = document.createElement('div');
		row.className = 'wf-row' + (active ? '' : ' archived');
		row.dataset.slug = wf.slug;
		row.innerHTML = workflowRowHtml(wf, active, longText);
		const slugForm = () => ({ slug: wf.slug, brain: currentBrain() });
		bindPickBox('workflow', 'wfDl', row.querySelector('.wf-sel'), wf.slug);
		row.querySelector('.exp').onclick = () => exportItem('workflow', wf.slug);
		row.querySelector('.archive').onclick = async () => {
			await postForm('/workflows/toggle', slugForm());
			loadWorkflows();
		};
		row.querySelector('.run').onclick = () => runWorkflow(wf, row);
		row.querySelector('.edit').onclick = () => editWorkflow(wf);
		row.querySelector('.del').onclick = async () => {
			if (!confirm(t('studio.del_wf', { ten: wf.name }))) return;
			await postForm('/workflows/delete', slugForm());
			loadWorkflows();
		};
		return row;
	}

	function drawWorkflowList() {
		const holder = document.getElementById('wfCards');
		if (!holder) return;
		const shown = visibleWorkflows();
		setCountLabel(document.getElementById('panel-workflows'), shown.length + ' workflow');
		if (!shown.length) {
			holder.innerHTML = `<div class="empty">${escHtml(t('studio.wf_no_match'))}</div>`;
			return;
		}
		holder.innerHTML = '';
		for (const wf of shown) holder.appendChild(workflowRow(wf));
	}

	// ---------- Running a workflow (server-sent events) ----------
	const okMark = () => ic('check', { cls: 'ic-ok' });
	const errMark = () => ic('circle-x', { cls: 'ic-err' });
	const warnMark = () => ic('triangle-alert', { cls: 'ic-warn' });
	const spinner = () => ic('loader', { cls: 'ic-spin' });

	// The card's badge and pipeline follow the run; `finish` puts them back.
	function runCardTracker(card, stepTotal) {
		const badge = card && card.querySelector('.wf-badge');
		const clearActive = () => {
			if (card) for (const el of card.querySelectorAll('.wf-pstep')) el.classList.remove('active');
		};
		const stepOf = (index) => card && card.querySelector(`.wf-pstep[data-i="${index}"]`);
		if (card) card.classList.add('running');
		if (badge) {
			badge.className = 'wf-badge running';
			badge.innerHTML = spinner() + ' ' + escHtml(t('studio.running'));
		}
		return {
			finish() {
				if (card) card.classList.remove('running');
				if (badge) {
					badge.className = 'wf-badge ready';
					badge.textContent = t('studio.ready');
				}
				clearActive();
			},
			start(index) {
				if (!card) return;
				clearActive();
				const step = stepOf(index);
				if (step) step.classList.add('active');
				if (badge) {
					const label = t('studio.step_n', { a: index + 1, b: stepTotal });
					badge.innerHTML = `${spinner()} ${escHtml(label)}`;
				}
			},
			done(index) {
				const step = stepOf(index);
				if (step) {
					step.classList.remove('active');
					step.classList.add('done');
				}
			},
		};
	}

	function waitNoticeHtml(event) {
		const node = escHtml(event.node || '');
		const reason = event.prompt ? ': ' + escHtml(event.prompt) : '';
		// The code rides on the button itself, so one click approves exactly the waiting node.
		const canApprove = event.code && event.task_id;
		const approve = canApprove
			? '<div class="wf-wait-act"><button type="button" class="wf-approve" ' +
				`data-task="${escHtml(event.task_id)}" data-node="${node}" ` +
				`data-code="${escHtml(event.code)}">${escHtml(t('studio.approve'))} ${escHtml(event.code)}</button>` +
				`<span class="dim">${escHtml(t('studio.wait_warn'))}</span></div>`
			: '';
		return (
			`<div class="run-info wf-wait">${warnMark()} ` +
			`${escHtml(t('studio.wait1'))} "${node}"${reason}` +
			approve +
			'</div>'
		);
	}

	// One handler per event type the server streams.
	function runEventHandlers(run) {
		const { log, steps, card, wf } = run;
		const outputOf = (index) => document.getElementById(`rs-out-${index}`);
		const scrollDown = () => {
			log.scrollTop = log.scrollHeight;
		};
		const addInfo = (html) =>
			log.insertAdjacentHTML('beforeend', `<div class="run-info">${html}</div>`);
		const addToHead = (index, html) => {
			const step = steps[index];
			if (step) step.querySelector('.rs-head').insertAdjacentHTML('beforeend', html);
		};
		const stop = () => {
			run.close();
			card.finish();
		};
		return {
			start(event) {
				log.innerHTML = `<div class="run-info">${event.steps} ${escHtml(t('studio.steps'))} · workflow ${escHtml(event.workflow)}</div>`;
			},
			step_start(event) {
				card.start(event.i);
				const step = document.createElement('div');
				step.className = 'run-step';
				step.innerHTML =
					`<div class="rs-head"><span class="rs-num">${event.i + 1}</span>` +
					`<span class="rs-agent">${escHtml(event.agent)}</span><span class="rs-spin"></span></div>` +
					`<div class="rs-task">${escHtml(event.task)}</div>` +
					`<div class="rs-out" id="rs-out-${event.i}"></div>`;
				log.appendChild(step);
				steps[event.i] = step;
				scrollDown();
			},
			step_text(event) {
				const output = outputOf(event.i);
				if (!output) return;
				output.textContent += event.content;
				scrollDown();
			},
			step_tool(event) {
				addToHead(event.i, `<span class="rs-tool">${ic('settings')} ${escHtml(event.tool)}</span>`);
			},
			step_verify(event) {
				const attempt = event.attempt
					? ` ${escHtml(t('studio.attempt_n', { n: event.attempt + 1 }))}`
					: '';
				addToHead(
					event.i,
					`<span class="rs-verify" id="rs-vf-${event.i}">${ic('search')} ${escHtml(event.agent)} ` +
						`${escHtml(t('studio.verifying'))}${attempt}...</span>`,
				);
			},
			step_verify_result(event) {
				const verdict = document.getElementById(`rs-vf-${event.i}`);
				if (!verdict) return;
				verdict.className = 'rs-verify ' + (event.passed ? 'ok' : 'fail');
				const outcome = event.passed
					? okMark() + ' ' + escHtml(t('studio.pass'))
					: errMark() + ' ' + escHtml(t('studio.fail'));
				verdict.innerHTML = outcome + (event.reason ? ': ' + escHtml(event.reason) : '');
				verdict.removeAttribute('id');
			},
			step_retry(event) {
				const output = outputOf(event.i);
				if (!output) return;
				const label = escHtml(t('studio.retry_n', { n: event.attempt }));
				output.insertAdjacentHTML('beforebegin', `<div class="rs-retry">↻ ${label}...</div>`);
			},
			step_done(event) {
				card.done(event.i);
				const step = steps[event.i];
				if (!step) return;
				step.classList.add('done');
				const spin = step.querySelector('.rs-spin');
				if (spin) spin.outerHTML = `<span class="rs-ok">${okMark()}</span>`;
				if (event.verified === false) {
					step.insertAdjacentHTML(
						'beforeend',
						`<div class="rs-warn">${warnMark()} ${escHtml(t('studio.verify_fail'))}</div>`,
					);
				}
				const output = outputOf(event.i);
				if (output && !output.textContent.trim()) output.textContent = event.output;
			},
			step_error(event) {
				const output = outputOf(event.i);
				if (output)
					output.innerHTML += `<div class="rs-err">${warnMark()} ${escHtml(event.content)}</div>`;
				// A failed step never gets step_done (the server stops), so its own spinner is
				// replaced here; it used to keep turning after the whole run had ended.
				const step = steps[event.i];
				const spin = step && step.querySelector('.rs-spin');
				if (spin) spin.outerHTML = `<span class="rs-fail">${errMark()}</span>`;
			},
			// The router picked a model other than the agent's default: say so.
			step_model(event) {
				addToHead(
					event.i,
					`<span class="rs-tool">${ic('settings')} model: ${escHtml(event.model)}</span>`,
				);
			},
			resume(event) {
				addInfo(`${ic('loader')} ${escHtml(t('studio.resume', { n: event.reused }))}`);
			},
			replan(event) {
				const label = t('studio.replan', { n: (event.added || []).length, r: event.round });
				addInfo(`${ic('search')} ${escHtml(label)}`);
			},
			// Waiting for approval must not look like a crash: say what it waits for and, when
			// it can be approved, offer the button right here.
			wait_user(event) {
				stop();
				log.insertAdjacentHTML('beforeend', waitNoticeHtml(event));
				scrollDown();
			},
			escalation(event) {
				addInfo(`${warnMark()} ${escHtml(t('studio.escalation'))} ${escHtml(event.reason || '')}`);
			},
			error(event) {
				stop();
				addInfo(`${errMark()} ${escHtml(event.content || t('studio.err_stop'))}`);
				scrollDown();
			},
			done() {
				stop();
				log.insertAdjacentHTML(
					'beforeend',
					`<div class="run-info done">${okMark()} ${escHtml(t('studio.done'))}</div>`,
				);
				scrollDown();
			},
		};
	}

	function runWorkflow(wf, row) {
		const input = prompt(t('studio.run_input', { ten: wf.name }), '');
		if (input === null) return;
		const card = runCardTracker(row, (wf.steps || []).length);
		const drawer = document.getElementById('runDrawer');
		const log = document.getElementById('runSteps');
		document.getElementById('runTitle').textContent = `▶ ${wf.name}`;
		log.innerHTML = `<div class="run-info">${escHtml(t('studio.starting'))}</div>`;
		drawer.classList.add('open');

		const query = `slug=${encodeURIComponent(wf.slug)}&${brainQuery()}&input=${encodeURIComponent(input)}`;
		const stream = new EventSource(`/workflows/run?${query}`);
		const run = { log, steps: {}, card, wf, close: () => stream.close() };
		const handlers = runEventHandlers(run);
		const onMessage = (message) => {
			const event = JSON.parse(message.data);
			const known = Object.prototype.hasOwnProperty.call(handlers, event.type);
			const handle = known ? handlers[event.type] : null;
			if (handle) handle(event);
		};
		stream.onmessage = onMessage;
		stream.onerror = () => {
			stream.close();
			card.finish();
		};
		log.onclick = (click) => {
			const button = click.target.closest ? click.target.closest('.wf-approve') : null;
			if (!button || button.disabled) return;
			button.disabled = true;
			button.textContent = t('studio.running');
			const params = new URLSearchParams({
				task_id: button.dataset.task,
				node: button.dataset.node,
				code: button.dataset.code,
				slug: wf.slug,
				brain: currentBrain(),
			});
			const resumed = new EventSource(`/workflows/resume?${params}`);
			resumed.onmessage = onMessage;
			resumed.onerror = () => {
				resumed.close();
				card.finish();
			};
		};
		document.getElementById('runClose').onclick = () => {
			stream.close();
			card.finish();
			drawer.classList.remove('open');
		};
	}

	// ---------- Workflow editor ----------
	function stepRowHtml(step, index, last, agentChoices) {
		const summary = (step.task || '').replace(/\s+/g, ' ').trim();
		const moveButton = (delta, titleKey, arrow, disabled) =>
			`<button class="st-move" data-d="${delta}" title="${escHtml(t(titleKey))}" ${disabled ? 'disabled' : ''}>${arrow}</button>`;
		const retries = step.max_retries != null ? step.max_retries : 1;
		return (
			'<div class="step-header">' +
			`<span class="step-num">${index + 1}</span>` +
			`<span class="step-sum">${escHtml(agentChoices.nameOf(step.agent))}${summary ? ` · ${escHtml(summary)}` : ''}</span>` +
			`<select class="st-agent">${agentChoices.options(step.agent)}</select>` +
			moveButton(-1, 'studio.up', '↑', index === 0) +
			moveButton(1, 'studio.down', '↓', last) +
			`<button class="st-del" title="${escHtml(t('studio.del_step'))}">${ic('x')}</button>` +
			'</div>' +
			'<div class="step-body">' +
			`<textarea class="st-task" rows="3" placeholder="${escHtml(t('studio.task_ph'))}">${escHtml(step.task)}</textarea>` +
			'<div class="st-verify">' +
			`<span class="stv-lbl">${escHtml(t('studio.verify_lbl'))}</span>` +
			`<select class="st-verify-agent">${agentChoices.verifierOptions(step.verify_agent || '')}</select>` +
			`<input class="st-retries" type="number" min="0" max="5" value="${retries}">` +
			`<span class="stv-lbl">${escHtml(t('studio.times'))}</span>` +
			'</div></div>'
		);
	}

	// <option> lists for the step pickers. data-desc feeds the searchable picker
	// (agent-picker.js) that replaces these selects on screen.
	function agentChoiceLists(agents) {
		const option = (agent, chosen) =>
			`<option value="${escHtml(agent.slug)}" ${agent.slug === chosen ? 'selected' : ''} ` +
			`data-desc="${escHtml(agent.role || '')}">${escHtml(agent.name)}</option>`;
		const options = (chosen) => agents.map((agent) => option(agent, chosen)).join('');
		return {
			options,
			verifierOptions: (chosen) =>
				`<option value="">${escHtml(t('studio.no_verify'))}</option>` + options(chosen),
			nameOf(slug) {
				const agent = agents.find((entry) => entry.slug === slug);
				return agent ? agent.name : slug || '?';
			},
		};
	}

	// `options.onSaved` replaces loadWorkflows(): the workspace page calls this while the
	// Studio panel is not in the page, and redrawing it there would write into nothing.
	async function editWorkflow(wf, options) {
		const settings = options || {};
		// Light entries are enough: the step pickers only need slug, name and role.
		const listing = await requestJson(`/agents?${brainQuery()}&prompt=0`);
		const agents = listing.agents || [];
		if (!agents.length) {
			alert(t('studio.no_agents'));
			return;
		}
		const box = document.getElementById('editorBox');
		box.classList.remove('agent-editor');
		const blankStep = () => ({ agent: agents[0].slug, task: '' });
		const choices = agentChoiceLists(agents);
		const steps = wf ? JSON.parse(JSON.stringify(wf.steps || [])) : [blankStep()];
		// Steps fold to give an overview; a click opens one for editing. A new workflow has one
		// step, already open. Folded steps keep their inputs in the page (hidden by CSS) because
		// readForm() reads them.
		let openIndex = wf ? null : 0;
		// Name, description and group live in variables, not in `wf`: every add, delete or move
		// redraws the form, and reading `wf` again would silently undo what was just typed.
		const fields = {
			name: wf ? wf.name || '' : '',
			description: wf ? wf.description || '' : '',
			group: wf ? groupOf(wf) : DEFAULT_GROUP,
		};

		function readForm() {
			const nameInput = box.querySelector('#wfName');
			const descInput = box.querySelector('#wfDesc');
			const groupInput = box.querySelector('#wfGroup');
			if (nameInput) fields.name = nameInput.value;
			if (descInput) fields.description = descInput.value;
			if (groupInput) fields.group = groupInput.value;
			box.querySelectorAll('.step-row').forEach((row, index) => {
				const step = {
					agent: row.querySelector('.st-agent').value,
					task: row.querySelector('.st-task').value,
				};
				const verifier = row.querySelector('.st-verify-agent').value;
				if (verifier) {
					step.verify_agent = verifier;
					step.max_retries = parseInt(row.querySelector('.st-retries').value, 10) || 0;
				}
				steps[index] = step;
			});
		}

		// Every structural change reads the form first, or text typed in other steps would be
		// drawn over with the old values.
		const change = (mutate) => {
			readForm();
			mutate();
			draw();
		};

		function moveStep(index, delta) {
			const target = index + delta;
			if (target < 0 || target >= steps.length) return;
			change(() => {
				[steps[index], steps[target]] = [steps[target], steps[index]];
				if (openIndex === index) openIndex = target;
				else if (openIndex === target) openIndex = index;
			});
		}

		function removeStep(index) {
			change(() => {
				steps.splice(index, 1);
				if (!steps.length) steps.push(blankStep());
				if (openIndex === index) openIndex = null;
				else if (openIndex !== null && openIndex > index) openIndex--;
			});
		}

		function stepRow(step, index) {
			const isOpen = index === openIndex;
			const row = document.createElement('div');
			row.className = 'step-row' + (isOpen ? ' open' : '');
			row.innerHTML = stepRowHtml(step, index, index === steps.length - 1, choices);
			row.querySelector('.step-header').onclick = (click) => {
				if (click.target.closest('button, select')) return;
				change(() => {
					openIndex = isOpen ? null : index;
				});
			};
			for (const button of row.querySelectorAll('.st-move')) {
				button.onclick = () => moveStep(index, parseInt(button.dataset.d, 10));
			}
			row.querySelector('.st-del').onclick = () => removeStep(index);
			return row;
		}

		function formHtml() {
			return (
				`<h3>${escHtml(wf ? t('studio.edit') : t('studio.create'))} Workflow</h3>` +
				`<label>${escHtml(t('studio.name'))}</label><input id="wfName" value="${escHtml(fields.name)}">` +
				`<label>${escHtml(t('studio.desc'))}</label><input id="wfDesc" value="${escHtml(fields.description)}">` +
				`<label>${escHtml(t('studio.groups'))}</label>` +
				`<input id="wfGroup" list="wfGroupList" value="${escHtml(fields.group)}" placeholder="${escHtml(t('studio.group_ph'))}">` +
				groupDatalist(workflowView.wfs, 'wfGroupList') +
				`<label>${escHtml(t('studio.steps_label'))}</label>` +
				'<div id="stepList"></div>' +
				`<button class="s-btn-ghost" id="addStep">${escHtml(t('studio.add_step'))}</button>` +
				'<div class="editor-actions">' +
				`<button class="s-btn-ghost" id="cancelEd">${escHtml(t('common.cancel'))}</button>` +
				`<button class="s-btn" id="saveWf">${escHtml(t('common.save'))}</button></div>`
			);
		}

		// Same rule as the assistant's Save: lock the button while sending and read the answer
		// before closing. A failed save (server 400, no network) used to close the box like a
		// good one. onSaved gets the answer: the workspace page selects `saved.slug`.
		async function save() {
			readForm();
			if (!fields.name.trim()) return alert(t('studio.need_name'));
			const saveButton = box.querySelector('#saveWf');
			saveButton.disabled = true;
			try {
				const saved = await postForm('/workflows', {
					name: fields.name.trim(),
					description: fields.description,
					group: fields.group.trim() || DEFAULT_GROUP,
					steps: JSON.stringify(steps),
					status: wf ? wf.status : 'active',
					slug: wf ? wf.slug : '',
					brain: currentBrain(),
				});
				if (!saved.ok) {
					alert(saveErrorText(saved.error));
					return;
				}
				editor.classList.remove('open');
				if (settings.onSaved) await settings.onSaved(saved);
				else loadWorkflows();
			} catch (err) {
				alert(t('ws.save_failed'));
			} finally {
				saveButton.disabled = false;
			}
		}

		function draw() {
			box.innerHTML = formHtml();
			const list = box.querySelector('#stepList');
			list.innerHTML = '';
			steps.forEach((step, index) => {
				const row = stepRow(step, index);
				list.appendChild(row);
				const picker = window.NaotaAgentPicker;
				if (picker) {
					picker.enhance(row.querySelector('.st-agent'), { title: t('ap.title_step') });
					picker.enhance(row.querySelector('.st-verify-agent'), { title: t('ap.title_verify') });
				}
			});
			box.querySelector('#addStep').onclick = () =>
				change(() => {
					steps.push(blankStep());
					openIndex = steps.length - 1;
				});
			box.querySelector('#cancelEd').onclick = () => editor.classList.remove('open');
			box.querySelector('#saveWf').onclick = save;
		}

		draw();
		editor.classList.add('open');
	}

	// ---------- Agents ----------
	const agentView = { cat: 'ALL', q: '', agents: [] };

	async function loadAgents() {
		injectStudioCss();
		const panel = document.getElementById('panel-agents');
		// Same reason as loadWorkflows: the separate Agents page moved into the workspace page.
		if (!panel) return;
		panel.innerHTML = loadingHtml();
		// Light entries: the cards show name, role and tags; Edit fetches the prompt.
		const data = await requestJson(`/agents?${brainQuery()}&prompt=0`);
		agentView.agents = data.agents || [];
		picked.agent.clear();
		refreshStats();
		drawAgentPage();
	}

	const visibleAgents = () =>
		filterByGroup(
			agentView.agents,
			agentView,
			(agent) => `${agent.name} ${agent.slug} ${agent.role || ''} ${tagsOf(agent).join(' ')}`,
			true,
		);

	function drawAgentPage() {
		const panel = document.getElementById('panel-agents');
		const all = agentView.agents;
		const header = pageHeader(
			ghostButton('agSelAll', t('studio.selall'), 'studio.selall_title') +
				ghostButton('agDl', t('studio.dl_sel'), 'studio.dl_title', ' disabled') +
				ghostButton('agImport', t('studio.import')) +
				`<button class="s-btn" id="newAgent">+ ${escHtml(t('page.workspace.label'))}</button>`,
		);
		const body = all.length
			? groupFrameHtml(all, agentView, {
					bodyId: 'agCards',
					bodyCls: 'cards',
					laTag: true,
					searchId: 'agSearch',
					searchPh: t('studio.ag_search_ph'),
				})
			: `<div class="empty">${escHtml(t('studio.ag_empty'))}</div>`;
		panel.innerHTML = header + body;
		const byId = (id) => document.getElementById(id);
		byId('newAgent').onclick = () => editAgent(null);
		byId('agImport').onclick = () => importItems(loadAgents);
		byId('agDl').onclick = () => downloadPicked('agent');
		byId('agSelAll').onclick = () =>
			togglePickAll(
				'agent',
				'agDl',
				'ag-sel',
				visibleAgents().map((agent) => agent.slug),
			);
		refreshDownloadButton('agent', 'agDl');
		if (!all.length) return;
		wireGroupFrame(panel, agentView, {
			searchId: 'agSearch',
			redraw: drawAgentPage,
			redrawList: drawAgentList,
		});
		drawAgentList();
	}

	function chipsOr(values, chipClass, emptyKey) {
		if (!values.length) return `<span class="dim">${escHtml(t(emptyKey))}</span>`;
		return values.map((value) => `<span class="${chipClass}">${escHtml(value)}</span>`).join('');
	}

	function agentCard(agent) {
		const card = document.createElement('div');
		card.className = 'ag-card';
		card.innerHTML =
			'<div class="ag-name">' +
			`<input type="checkbox" class="ag-sel" data-slug="${escHtml(agent.slug)}" title="${escHtml(t('studio.sel_one'))}"> ` +
			`${ic('bot')} ${escHtml(agent.name)} <span class="ag-model">${escHtml(agent.model || '')}</span></div>` +
			`<div class="ag-role">${escHtml(agent.role)}</div>` +
			`<div class="ag-skills">${chipsOr(agent.skills || [], 'chip-skill', 'studio.no_skills')}</div>` +
			`<div class="ag-group">${ic('tag')} ${chipsOr(tagsOf(agent), 'chip-tag', 'ws.tag_none')}</div>` +
			'<div class="wf-actions">' +
			`<button class="s-btn-ghost edit">${escHtml(t('common.edit'))}</button>` +
			`<button class="s-btn-ghost exp" title="${escHtml(t('studio.export_title'))}">${escHtml(t('studio.export'))}</button>` +
			`<button class="s-btn-ghost del">${escHtml(t('common.delete'))}</button></div>`;
		bindPickBox('agent', 'agDl', card.querySelector('.ag-sel'), agent.slug);
		card.querySelector('.exp').onclick = () => exportItem('agent', agent.slug);
		card.querySelector('.edit').onclick = () => editAgent(agent);
		card.querySelector('.del').onclick = async () => {
			if (!confirm(t('studio.del_ag', { ten: agent.name }))) return;
			await postForm('/agents/delete', { slug: agent.slug, brain: currentBrain() });
			loadAgents();
		};
		return card;
	}

	function drawAgentList() {
		const holder = document.getElementById('agCards');
		if (!holder) return;
		const shown = visibleAgents();
		setCountLabel(document.getElementById('panel-agents'), shown.length + ' agent');
		if (!shown.length) {
			holder.innerHTML = `<div class="empty">${escHtml(t('studio.ag_no_match'))}</div>`;
			return;
		}
		holder.innerHTML = '';
		for (const agent of shown) holder.appendChild(agentCard(agent));
	}

	// ---------- Assistant model choice ----------
	// The stored value is "<provider>::<model>". The provider travels with the name because one
	// model name exists at two providers (claude-* at Claude Code and the Anthropic API); a bare
	// name makes the server guess, and a wrong guess runs and bills the wrong provider.
	const MODEL_SEP = '::';

	function splitModelValue(value) {
		const cut = value.indexOf(MODEL_SEP);
		if (cut === -1) return { provider: '', model: value };
		return { provider: value.slice(0, cut), model: value.slice(cut + MODEL_SEP.length) };
	}

	// Every provider that can run an assistant, keys or not: unconfigured ones show with a lock
	// and a line saying where to unlock them, as under the chat box. `agent_ok` still filters,
	// since the server cannot build an assistant engine outside its list.
	function modelChoice(settings, agent) {
		const providers = ((settings.model || {}).providers || []).filter((p) => p.agent_ok);
		const providerById = (id) => providers.find((p) => p.id === id) || {};
		// Older assistants stored only the model name: find its provider in the catalog so the
		// form opens on the right one. Nothing found leaves it empty for the server to resolve.
		const providerOfModel = (model) =>
			(providers.find((p) => (p.models || []).includes(model)) || {}).id || '';
		const model = (agent && agent.model) || '';
		const provider = model ? (agent && agent.model_provider) || providerOfModel(model) : '';
		const firstReady = (providers.find((p) => p.configured) || {}).id || '';
		return {
			providers,
			anyConnected: providers.some((p) => p.configured),
			provider,
			model,
			filter: '',
			expanded: provider || firstReady,
			value() {
				return this.model ? this.provider + MODEL_SEP + this.model : '';
			},
			// A saved model whose provider lost its key says "(saved)" instead of quietly
			// falling back to Default: it is still the user's choice, only not runnable now.
			label() {
				if (!this.model) return t('studio.model_default');
				const owner = providerById(this.provider);
				const name = owner.label ? owner.label + ' · ' + this.model : this.model;
				const parked = this.provider && !owner.configured ? ' ' + t('studio.saved_suffix') : '';
				return name + parked;
			},
		};
	}

	// The pop-up is drawn by model-list.js, the same list as under the chat box. A provider's
	// models load only when it is opened.
	function wireModelPicker(box, choice, markDirty) {
		const pop = box.querySelector('#agModelPop');
		const button = box.querySelector('#agModelBtn');
		const pickArea = box.querySelector('#agModelPick');
		if (!pop) return;
		const close = () => {
			pop.hidden = true;
		};

		async function drawPop() {
			const defaultRow =
				`<div class="mb-item ${choice.model ? '' : 'cur'}" data-prov="" data-model="">` +
				`<span class="tick">${choice.model ? '' : ic('check', { cls: 'ic-ok' })}</span>` +
				`<span>${escHtml(t('studio.model_default'))}</span></div>`;
			const request = {
				providers: choice.providers,
				expanded: choice.expanded,
				filter: choice.filter,
				selected: { provider: choice.provider, model: choice.model },
				searchId: 'agModelSearch',
				extraTop: defaultRow,
			};
			const typed = choice.filter;
			pop.innerHTML = await window.NaotaModelList.render(request);
			// Search covers every provider; ones still loading come back as promises in
			// `request.cho`, and the list redraws when they land unless the user typed on.
			if (request.cho.length) {
				Promise.all(request.cho).then(() => {
					if (!pop.hidden && typed === choice.filter) drawPop();
				});
			}
			const search = box.querySelector('#agModelSearch');
			if (search) {
				search.oninput = () => {
					choice.filter = search.value;
					drawPop();
				};
				search.focus();
				search.selectionStart = search.selectionEnd = search.value.length;
			}
		}

		if (button) {
			button.onclick = async () => {
				if (!pop.hidden) {
					close();
					return;
				}
				pop.hidden = false;
				await drawPop();
				// The Model row sits mid-form; scroll just enough for the whole list to show.
				try {
					pop.scrollIntoView({ block: 'nearest' });
				} catch (err) {
					// Older browsers without options still show the list.
				}
			};
		}

		pop.onclick = (click) => {
			const goto = click.target.closest('[data-goto]');
			if (goto) {
				close();
				try {
					if (window.Alpine) Alpine.store('nav').go(goto.dataset.goto);
				} catch (err) {
					// No navigation store: the list is closed, nothing else to do.
				}
				return;
			}
			const item = click.target.closest('.mb-item');
			if (item) {
				choice.provider = item.dataset.prov || '';
				choice.model = item.dataset.model || '';
				box.querySelector('#agModel').value = choice.value();
				box.querySelector('#agModelTxt').textContent = choice.label();
				markDirty();
				close();
				return;
			}
			const providerRow = click.target.closest('.mb-prov');
			if (providerRow && providerRow.dataset.prov) {
				// A second click on the open provider folds it.
				const id = providerRow.dataset.prov;
				choice.expanded = choice.expanded === id ? '' : id;
				drawPop();
			}
		};

		// A click outside or Escape closes the list. Both listeners leave together as soon as
		// the form is replaced, so reopened forms do not pile up dead listeners on document.
		const onOutsideClick = (click) => {
			if (!pop.isConnected) return detachListeners();
			// Follow the click's path, not click.target: a provider click redraws the list at
			// once, so the clicked row has already left the page when this runs. Comparing the
			// element itself (not an id) also keeps two open forms apart.
			const path = click.composedPath ? click.composedPath() : [click.target];
			if (!pop.hidden && !(pickArea && path.includes(pickArea))) close();
		};
		const onEscape = (key) => {
			if (!pop.isConnected) return detachListeners();
			if (key.key === 'Escape' && !pop.hidden) {
				close();
				key.stopPropagation();
			}
		};
		function detachListeners() {
			document.removeEventListener('click', onOutsideClick);
			document.removeEventListener('keydown', onEscape);
		}
		document.addEventListener('click', onOutsideClick);
		document.addEventListener('keydown', onEscape);
	}

	// ---------- Assistant editor ----------
	// Same level names as the chat's effort chip (eff.*); assistants default to high.
	const REASONING_LEVELS = [
		['off', 'eff.off'],
		['low', 'eff.low'],
		['medium', 'eff.medium'],
		['high', 'eff.high'],
		['xhigh', 'eff.xhigh'],
		['ultra', 'eff.ultra'],
	];
	const CALL_VOICES = [
		'juniper',
		'maple',
		'spruce',
		'ember',
		'vale',
		'breeze',
		'arbor',
		'sol',
		'cove',
	];

	const smallHint = (text, extraStyle) =>
		`<div class="dim" style="font-size:12px${extraStyle || ''}">${escHtml(text)}</div>`;

	function skillBoxHtml(hasSkills) {
		if (!hasSkills) {
			return `<div class="skill-pick"><span class="dim">${escHtml(t('studio.sp_none'))}</span></div>`;
		}
		return (
			'<div class="sp-box">' +
			`<div class="sp-bar"><input id="spSearch" placeholder="${escHtml(t('studio.sp_search_ph'))}">` +
			'<span class="sp-count" id="spCount"></span>' +
			`<button type="button" class="s-btn-ghost sp-clear" id="spClear">${escHtml(t('studio.sp_clear'))}</button></div>` +
			'<div class="sp-groups" id="skillPick"></div>' +
			'</div>'
		);
	}

	// Documents and links: the long explanation hides behind the (i); the note about what to
	// do first (save before attaching) stays visible.
	function assetsSectionHtml(agent, info) {
		const saved = !!(agent && agent.slug);
		const folded = saved && info;
		const hintKey = saved ? 'studio.assets_hint' : 'studio.assets_new';
		const hint = `<div class="dim ag-assets-hint">${escHtml(t(hintKey))}</div>`;
		return (
			`<label for="agAssets">${escHtml(t('studio.assets'))}${folded ? info.btn(t('info.more')) : ''}</label>` +
			'<div class="ag-assets">' +
			`<button type="button" class="s-btn-ghost" id="agAssets"${saved ? '' : ' disabled'}>${ic('paperclip')} ${escHtml(t('studio.assets_open'))}</button>` +
			(folded ? '' : hint) +
			'</div>' +
			(folded ? info.body(hint) : '')
		);
	}

	function modelSectionHtml(choice, info) {
		const folded = choice.anyConnected && info;
		const hint = folded
			? info.body(smallHint(t('studio.model_hint')))
			: smallHint(
					choice.anyConnected ? t('studio.model_hint') : t('studio.model_none'),
					';margin-top:4px',
				);
		return (
			`<label for="agModelBtn">Model${folded ? info.btn(t('info.more')) : ''}</label>` +
			'<div class="ag-model-pick" id="agModelPick">' +
			'<button type="button" class="ag-model-btn" id="agModelBtn">' +
			`<span id="agModelTxt">${escHtml(choice.label())}</span>${ic('chevron-down')}</button>` +
			`<input type="hidden" id="agModel" value="${escHtml(choice.value())}">` +
			'<div class="mb-pop ag-model-pop" id="agModelPop" hidden></div>' +
			'</div>' +
			hint
		);
	}

	// The partner voice for calls; the built-in core assistant has none to choose.
	function callVoiceHtml(agent) {
		if (agent && agent.system) return '';
		const current = (agent && agent.chatgpt_voice) || '';
		const options = CALL_VOICES.map((voice) => {
			const shown = voice[0].toUpperCase() + voice.slice(1);
			return `<option value="${voice}"${voice === current ? ' selected' : ''}>${escHtml(shown)}</option>`;
		}).join('');
		return (
			`<label for="agCallVoice">${escHtml(t('studio.call_voice'))}</label>` +
			`<select id="agCallVoice"><option value="">${escHtml(t('studio.call_voice_default'))}</option>${options}</select>` +
			smallHint(t('studio.call_voice_hint'), ';margin-top:4px')
		);
	}

	function reasoningHtml(agent, info) {
		const current = (agent && agent.reasoning) || 'high';
		const options = REASONING_LEVELS.map(
			([value, key]) =>
				`<option value="${value}"${value === current ? ' selected' : ''}>${escHtml(t(key))}</option>`,
		).join('');
		return (
			`<label for="agReasoning">${escHtml(t('studio.reasoning'))}${info ? info.btn(t('info.more')) : ''}</label>` +
			`<select id="agReasoning">${options}</select>` +
			infoPanel(smallHint(t('studio.reasoning_hint')))
		);
	}

	function agentFormHtml(agent, choice, hasSkills, options) {
		const info = window.NaotaInfo;
		// From a team the editor offers a private chat with this assistant.
		const chatButton =
			options.chatButton && agent && agent.slug
				? `<button type="button" class="s-btn-ghost ag-chat-btn" id="agChat">${ic('message-circle')} ${escHtml(t('studio.chat_private'))}</button>`
				: '';
		const cancelStyle = options.host ? ' style="display:none"' : '';
		const saveLabel = agent ? t('studio.save_changes') : t('studio.create_agent');
		return (
			`<div class="ag-head"><h3>${escHtml(agent ? t('studio.edit') : t('studio.create'))} Agent</h3>${chatButton}</div>` +
			'<div class="agent-avatar-picker" id="agAvatar"></div>' +
			`<label>${escHtml(t('studio.name'))}</label><input id="agName" value="${escHtml(agent ? agent.name : '')}">` +
			`<label>${escHtml(t('studio.role'))}</label><input id="agRole" value="${escHtml(agent ? agent.role : '')}">` +
			assetsSectionHtml(agent, info) +
			`<label>${escHtml(t('studio.sys_prompt'))}</label><textarea id="agPrompt" rows="4">${escHtml(agent ? agent.prompt || '' : '')}</textarea>` +
			'<label>Skills</label>' +
			skillBoxHtml(hasSkills) +
			modelSectionHtml(choice, info) +
			callVoiceHtml(agent) +
			reasoningHtml(agent, info) +
			'<div class="editor-actions ag-save-bar" id="agSaveBar">' +
			'<span class="ag-save-state" id="agSaveState" aria-live="polite"></span>' +
			`<button class="s-btn-ghost" id="cancelEd"${cancelStyle}>${escHtml(t('common.cancel'))}</button>` +
			`<button class="s-btn ag-save-btn" id="saveAg" title="${escHtml(t('studio.save_hint'))}">${ic('save')} ${escHtml(saveLabel)}</button></div>`
		);
	}

	// The save bar stays pinned under the form: it says when something is unsaved, confirms
	// "Saved" in place (the form beside the chat stays open, so a silent save looked like
	// nothing happened), and Ctrl/Cmd+S saves.
	function createSaveState(box) {
		const line = box.querySelector('#agSaveState');
		const bar = box.querySelector('#agSaveBar');
		const LINES = { dirty: 'studio.unsaved', saving: 'studio.saving', saved: 'studio.saved_ok' };
		const state = { dirty: false, timer: 0 };
		state.show = (kind) => {
			clearTimeout(state.timer);
			bar.classList.toggle('dirty', kind === 'dirty');
			bar.classList.toggle('saved', kind === 'saved');
			line.textContent = LINES[kind] ? t(LINES[kind]) : '';
			if (kind === 'saved') {
				state.timer = setTimeout(() => {
					if (!state.dirty) state.show('');
				}, 4000);
			}
		};
		state.markDirty = () => {
			if (state.dirty) return;
			state.dirty = true;
			state.show('dirty');
		};
		const typedInForm = (event) => {
			// Searching the skill list is not an edit.
			if (!event.target.closest('#spSearch')) state.markDirty();
		};
		box.addEventListener('input', typedInForm);
		box.addEventListener('change', typedInForm);
		box.addEventListener('keydown', (key) => {
			const saveKey = (key.ctrlKey || key.metaKey) && (key.key === 's' || key.key === 'S');
			if (!saveKey) return;
			key.preventDefault();
			box.querySelector('#saveAg').click();
		});
		return state;
	}

	// Documents and links of the assistant open the drawer the projects and chats already use
	// (sessions-ui.js). An unsaved assistant has no slug to attach to, so the button waits
	// with a line saying why rather than hiding.
	function wireAssetsButton(box, agent, inWorkspace) {
		const button = box.querySelector('#agAssets');
		if (!button) return;
		button.onclick = () => {
			if (!(agent && agent.slug)) return;
			const side = window.NaotaChatSide;
			const title = agent.name || agent.slug;
			// In the workspace the drawer with the scope switch opens on "this assistant"; in
			// Studio the open chat has nothing to do with it, so the assistant's own drawer opens.
			if (inWorkspace && side && side.moTaiLieu) side.moTaiLieu(agent.slug, title, 'agent');
			else if (side && side.moKhungAgent) side.moKhungAgent(agent.slug, title);
		};
	}

	// Each label points at the field right after it.
	function linkLabels(box) {
		for (const label of box.querySelectorAll('label')) {
			const field = label.nextElementSibling;
			if (field && /^(INPUT|SELECT|TEXTAREA)$/.test(field.tagName)) label.htmlFor = field.id;
		}
	}

	function agentSaveFields(box, agent, chosen, avatar) {
		const { provider, model } = splitModelValue(box.querySelector('#agModel').value);
		const reasoning = (box.querySelector('#agReasoning') || {}).value || 'high';
		// No `group`: the form has no group field, and a guessed value would overwrite the group
		// just changed in the left column. The server keeps the current group when it is absent.
		const fields = {
			name: box.querySelector('#agName').value.trim(),
			role: box.querySelector('#agRole').value,
			prompt: box.querySelector('#agPrompt').value,
			skills: [...chosen].join(','),
			model,
			model_provider: provider,
			reasoning,
		};
		if (!(agent && agent.system)) {
			fields.chatgpt_voice = (box.querySelector('#agCallVoice') || {}).value || '';
		}
		fields.slug = agent ? agent.slug : '';
		fields.brain = currentBrain();
		return avatar ? { ...fields, ...window.NaotaAvatar.formFields(avatar) } : fields;
	}

	function showLoadError(agent, options, showModal) {
		const target = options.host || document.getElementById('editorBox');
		if (!target || (options.host && !target.isConnected)) return;
		target.innerHTML =
			`<div class="empty">${escHtml(t('studio.ag_load_err'))}</div>` +
			`<div class="editor-actions"><button class="s-btn" id="agRetry">${escHtml(t('common.retry'))}</button></div>`;
		target.querySelector('#agRetry').onclick = () => editAgent(agent, options);
		showModal(true);
	}

	// `options.host` draws the form into an existing frame (the workspace page's right column)
	// instead of the #studioEditor modal, so there is one assistant form, not two drifting
	// copies. `options.onSaved` replaces loadAgents(), since the Studio panel may be absent.
	async function editAgent(agent, options) {
		const settings = options || {};
		// With a host the modal stays untouched: opening it would cover the workspace page.
		const showModal = (open) => {
			if (!settings.host) editor.classList.toggle('open', open);
		};
		// Say "Loading" at once: an empty column while waiting looks like a frozen app.
		const host = settings.host;
		if (host && host.isConnected && !host.childElementCount) host.innerHTML = loadingHtml();
		// The form's two requests and the prompt fetch travel together.
		const [sources, full] = await Promise.all([loadFormSources(), fetchFullAgent(agent)]);
		if (full === false) {
			showLoadError(agent, settings, showModal);
			return;
		}
		if (full) agent = full;
		const [skillData, appSettings] = sources;
		const skills = skillData.skills || [];
		const choice = modelChoice(appSettings, agent);
		const box = host || document.getElementById('editorBox');
		if (host && !box.isConnected) return;
		let avatar = null;
		if (window.NaotaAvatar)
			avatar = agent ? window.NaotaAvatar.of(agent) : window.NaotaAvatar.random();
		box.classList.add('agent-editor');
		box.innerHTML = agentFormHtml(agent, choice, skills.length > 0, settings);

		const saveState = createSaveState(box);
		// The picker reports its starting value once while drawing; only later changes count.
		let avatarReady = false;
		if (window.NaotaAvatar) {
			const onAvatar = (value) => {
				avatar = value;
				if (avatarReady) saveState.markDirty();
			};
			const nameNow = { title: () => box.querySelector('#agName').value };
			window.NaotaAvatar.picker(box.querySelector('#agAvatar'), avatar, onAvatar, nameNow);
		}
		avatarReady = true;
		wireAssetsButton(box, agent, !!host);
		linkLabels(box);
		wireModelPicker(box, choice, saveState.markDirty);
		// The ticked skills live in a Set and the boxes only mirror it: reading the boxes at
		// save time would drop every skill the search filter had hidden.
		const chosen = new Set(agent ? agent.skills || [] : []);
		drawSkillPicker(box, skills, chosen);
		// In a host there is nothing to close (the button is hidden); a stray keyboard press
		// must not close someone else's modal either.
		box.querySelector('#cancelEd').onclick = () => {
			if (!host) showModal(false);
		};
		const chatButton = box.querySelector('#agChat');
		if (chatButton) {
			chatButton.onclick = () => {
				showModal(false);
				const workspace = window.NaotaWorkspace;
				if (workspace && workspace.openCommand) workspace.openCommand('agent', agent.slug);
			};
		}
		const saveButton = box.querySelector('#saveAg');
		saveButton.onclick = async () => {
			const fields = agentSaveFields(box, agent, chosen, avatar);
			if (!fields.name) return alert(t('studio.need_name'));
			saveButton.disabled = true;
			saveState.show('saving');
			const settle = () => saveState.show(saveState.dirty ? 'dirty' : '');
			try {
				const saved = await postForm('/agents', fields);
				if (!saved.ok) {
					settle();
					alert(saveErrorText(saved.error));
					return;
				}
				saveState.dirty = false;
				saveState.show('saved');
				showModal(false);
				if (settings.onSaved) await settings.onSaved(saved);
				else loadAgents();
			} catch (err) {
				settle();
				alert(t('ws.save_failed'));
			} finally {
				saveButton.disabled = false;
			}
		};
		showModal(true);
	}

	// ---------- Skill picker inside the assistant form ----------
	// Real brains hold 55+ skills, so the flat checkbox list became a page-long scan. Here:
	// a search box and folding groups taken from each skill's own `group` field (the same
	// groups as the Skills page, no second classification).
	function drawSkillPicker(box, skills, chosen) {
		const holder = box.querySelector('#skillPick');
		if (!holder) return;
		const counter = box.querySelector('#spCount');
		const search = box.querySelector('#spSearch');
		const groupName = (skill) => skill.group || 'Chung';
		// Groups holding a ticked skill start open: what is switched on matters first.
		const openGroups = new Set(skills.filter((skill) => chosen.has(skill.slug)).map(groupName));
		let query = '';

		const matches = (skill, words) => {
			if (!words) return true;
			const haystack = foldAccents(
				`${skill.name} ${skill.slug} ${skill.group || ''} ${skill.description || ''}`,
			);
			return words.every((word) => haystack.includes(word));
		};

		function groupBlock(group, members, searching) {
			const tickedCount = members.filter((skill) => chosen.has(skill.slug)).length;
			// While searching every matching group is open: a filter that still needs a click
			// per group would not help.
			const open = searching || openGroups.has(group);
			const block = document.createElement('div');
			block.className = 'sp-g' + (open ? ' open' : '');
			block.innerHTML =
				'<button type="button" class="sp-g-head">' +
				`<span class="sp-g-caret">${ic('chevron-right')}</span>` +
				`<span class="sp-g-name">${escHtml(group)}</span>` +
				`<span class="sp-g-n">${tickedCount ? `${tickedCount}/${members.length}` : members.length}</span>` +
				'</button><div class="sp-g-body"></div>';
			const body = block.querySelector('.sp-g-body');
			for (const skill of members) {
				const row = document.createElement('label');
				row.className = 'sp';
				row.title = skill.description || skill.name;
				row.innerHTML =
					`<input type="checkbox" value="${escHtml(skill.slug)}"${chosen.has(skill.slug) ? ' checked' : ''}> ` +
					`<span>${escHtml(skill.name)}</span>`;
				row.querySelector('input').onchange = (change) => {
					if (change.target.checked) {
						chosen.add(skill.slug);
						openGroups.add(group);
					} else {
						chosen.delete(skill.slug);
					}
					// Redraw so the group count and the counter agree; the Set is the truth.
					draw();
				};
				body.appendChild(row);
			}
			block.querySelector('.sp-g-head').onclick = () => {
				if (openGroups.has(group)) openGroups.delete(group);
				else openGroups.add(group);
				block.classList.toggle('open');
			};
			return block;
		}

		function draw() {
			const folded = foldAccents(query.trim());
			const words = folded ? folded.split(/\s+/) : null;
			const groups = new Map();
			for (const skill of skills) {
				if (!matches(skill, words)) continue;
				const group = groupName(skill);
				if (!groups.has(group)) groups.set(group, []);
				groups.get(group).push(skill);
			}
			if (counter) counter.textContent = t('studio.sp_count', { a: chosen.size, b: skills.length });
			if (!groups.size) {
				holder.innerHTML = `<div class="dim sp-empty">${escHtml(t('studio.sp_empty', { q: query }))}</div>`;
				return;
			}
			holder.innerHTML = '';
			const names = [...groups.keys()].sort((x, y) => x.localeCompare(y, uiLocale()));
			for (const group of names) holder.appendChild(groupBlock(group, groups.get(group), !!words));
		}

		if (search) {
			search.oninput = () => {
				query = search.value;
				draw();
			};
		}
		const clearButton = box.querySelector('#spClear');
		if (clearButton) {
			clearButton.onclick = () => {
				chosen.clear();
				draw();
			};
		}
		draw();
	}

	// ---------- Skills page ----------
	// Each card has an export tick at the start and an on/off switch at the end (two look-alike
	// tick boxes used to switch skills off when people meant to select them). The card body
	// opens the detail panel; one tick or more shows the export bar.
	const skillView = {
		cat: 'ALL',
		q: '',
		skills: [],
		status: 'all',
		sort: 'used',
		page: 0,
		open: '',
		merged: [],
		bodies: Object.create(null),
	};

	// Longest skill description, matching server/skill_router.SKILL_DESC_MAX (1,024, the Agent
	// Skills standard). Naota routes on the whole description; past the cap the tail is ignored
	// and POST /skills refuses to save, so the form counts for the writer.
	// tests/python/test_trang_ky_nang.py pins both numbers equal.
	const SKILL_DESC_MAX = 1024;
	// Counts characters the way Python's len() does.
	const charCount = (text) => [...String(text || '').trim()].length;

	// One style sheet for all three Studio pages: `.gr*` is the shared group frame, `.sk3*`,
	// `.ag-group` and `.wf-group` belong to each page's cards.
	function injectStudioCss() {
		if (window._skCss) return;
		window._skCss = true;
		const style = document.createElement('style');
		style.textContent = STUDIO_CSS;
		document.head.appendChild(style);
	}

	const STUDIO_CSS = `
    .gr{display:flex;gap:16px;align-items:flex-start}
    .gr-side{width:210px;flex:none;border:1px solid var(--hairline);border-radius:10px;padding:8px;max-height:72vh;overflow:auto}
    .gr-side .sec{font-size:12px;letter-spacing:.08em;color:var(--text3);padding:8px 10px 4px;text-transform:uppercase}
    .gr-cat{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 10px;border-radius:7px;cursor:pointer;font-size:15px;color:var(--text)}
    .gr-cat:hover{background:rgba(120,180,255,.08)} .gr-cat.sel{background:var(--info-wash);color:var(--info-ink)}
    .gr-cat .n{color:var(--text3);font-size:13px;flex:none}
    .gr-pick{display:none}
    .gr-main{flex:1;min-width:0}
    .gr-bar{display:flex;gap:10px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
    .gr-bar h4{margin:0;font-size:17px;color:var(--text)} .gr-bar .cnt{color:var(--text3);font-size:14px}
    .gr-bar input{flex:1;min-width:160px;max-width:340px;padding:7px 11px;border-radius:8px;border:1px solid var(--hairline);background:var(--field-bg);color:var(--text);font-size:15px;outline:none}
    /* Group label on agent cards and workflow rows, with the folder icon the skill cards use. */
    .ag-group{color:var(--text3);font-size:13px;margin-top:7px;display:flex;align-items:center;gap:5px;flex-wrap:wrap;min-width:0}
    .ag-group .chip-tag{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:12px;padding:1px 7px;border-radius:9px;background:var(--surface-2);color:var(--text2)}
    .wf-group{color:var(--text3);font-size:13px;display:inline-flex;align-items:center;gap:4px;flex:none}
    .sk2-list{display:flex;flex-direction:column;gap:8px;flex:1;min-width:0}
    /* The list is a flex column, so the pager row centres itself instead of hugging the left edge. */
    .sk2-list .nt-pager{justify-content:center}

    /* ---- Skills page ---- one accent: the app's orange */
    #panel-skills .gr-cat.sel{background:var(--accent-wash-2);color:var(--accent-ink);font-weight:600}
    #panel-skills .gr-cat.sel .n{color:var(--accent-ink)}
    #panel-skills .gr-cat:hover{background:var(--surface-2)}
    .sk3-top h3{font-weight:600}
    .sk3-top .pb-actions{flex-wrap:wrap}
    .sk3-top .pb-actions button{display:inline-flex;align-items:center;gap:6px}
    .sk3-new{background:var(--accent-solid)!important}
    .sk3-all{display:flex;align-items:center;justify-content:center;width:40px;height:40px;flex:none;cursor:pointer}
    .sk3-all input,.sk3-pick input{width:18px;height:18px;accent-color:var(--accent-solid);cursor:pointer;margin:0}
    .sk3-seg{display:flex;gap:3px;padding:3px;border-radius:10px;background:var(--surface-2)}
    .sk3-seg button{height:34px;padding:0 12px;border:0;border-radius:8px;background:transparent;color:var(--text2);font-size:13.5px;font-weight:500;cursor:pointer}
    .sk3-seg button.sel{background:var(--panel-solid);color:var(--text);box-shadow:var(--shadow-1)}
    .sk3-sort{display:flex;align-items:center;gap:6px;font-size:13.5px;color:var(--text2)}
    .sk3-sort select{height:36px;padding:0 8px;border-radius:8px;border:1px solid var(--hairline);background:var(--field-bg);color:var(--text);font-size:14px}
    .sk3-merged{margin:10px 6px 2px;padding-top:10px;border-top:1px solid var(--hairline);font-size:12.5px;line-height:1.5;color:var(--text3)}
    .sk3-cols{display:flex;gap:16px;align-items:flex-start}
    .sk3-card{display:flex;align-items:center;gap:6px;padding:2px 6px 2px 2px;border:1px solid var(--hairline);border-radius:12px;background:var(--panel-bg)}
    .sk3-card:hover{border-color:var(--accent-line)}
    .sk3-card.open{border-color:var(--accent-line);background:var(--accent-wash)}
    .sk3-pick{display:flex;align-items:center;justify-content:center;width:40px;height:44px;flex:none;cursor:pointer}
    .sk3-pick input:disabled{cursor:not-allowed;opacity:.45}
    .sk3-main{flex:1;min-width:0;display:flex;flex-direction:column;gap:5px;padding:11px 8px;border:0;border-radius:10px;background:transparent;color:inherit;text-align:left;cursor:pointer;font:inherit}
    .sk3-card.off .sk3-main{opacity:.55}
    .sk3-main:focus-visible,.sk3-sw:focus-visible{outline:2px solid var(--accent-solid);outline-offset:2px}
    .sk3-nm{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:15px;font-weight:600;color:var(--text)}
    .sk3-main:hover .sk3-nm{color:var(--accent-ink)}
    .sk3-ds{font-size:14px;line-height:1.5;color:var(--text2);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
    .sk3-meta{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12.5px;color:var(--text3)}
    .sk3-chip{padding:2px 9px;border-radius:999px;background:var(--surface-2);color:var(--text2);font-weight:500}
    .sk3-warn{display:inline-flex;align-items:center;gap:4px;padding:2px 9px;border-radius:999px;background:var(--warn-wash);color:var(--warn-ink);font-weight:500}
    .sysb{display:inline-flex;align-items:center;gap:4px;padding:1px 8px;border-radius:999px;border:1px solid var(--hairline);font-size:11.5px;font-weight:600;color:var(--text2)}
    .sk3-sw{flex:none;display:flex;align-items:center;justify-content:center;width:52px;height:44px;padding:0;border:0;background:transparent;cursor:pointer}
    .sk3-tr{position:relative;display:block;width:40px;height:22px;border-radius:999px;background:var(--surface-3);transition:background .15s}
    .sk3-kn{position:absolute;top:2px;left:2px;width:18px;height:18px;border-radius:50%;background:#fff;box-shadow:0 1px 3px rgba(28,26,36,.3);transition:left .15s}
    .sk3-sw[aria-checked="true"] .sk3-tr{background:var(--accent-solid)}
    .sk3-sw[aria-checked="true"] .sk3-kn{left:20px}
    .sk3-sw:disabled{opacity:.5;cursor:wait}
    /* Export bar in inverted colours: it is work in progress, not one more card. */
    .sk3-bulk{display:flex;flex-direction:column;gap:8px;padding:12px 14px;margin-bottom:10px;border-radius:12px;background:var(--text);color:var(--bg)}
    .sk3-bulk-row{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
    .sk3-bulk-row strong{font-size:14.5px;margin-right:auto}
    .sk3-bulk-row.sub{font-size:13px}
    .sk3-bulk button{height:34px;padding:0 12px;border-radius:8px;border:1px solid color-mix(in srgb, var(--bg) 35%, transparent);background:transparent;color:var(--bg);font-size:13.5px;cursor:pointer;display:inline-flex;align-items:center;gap:6px}
    .sk3-bulk button.main{border:0;background:var(--accent-solid);color:var(--on-accent);font-weight:600;height:38px;padding:0 16px;font-size:14px}
    .sk3-bulk button.link{border:0;text-decoration:underline}
    .sk3-bulk button:disabled{opacity:.55;cursor:wait}
    .sk3-bulk .info-i{height:20px;padding:0;border:0;color:inherit;opacity:.8}   /* the (i) on the dark bar is not a bar button */
    .sk3-detail{flex:0 0 360px;max-width:400px;box-sizing:border-box;display:flex;flex-direction:column;gap:16px;padding:18px;border:1px solid var(--hairline);border-radius:14px;background:var(--panel-solid);box-shadow:var(--shadow-2)}
    .sk3-detail[hidden],.sk3-scrim[hidden],#skBulk[hidden],.sk3-d-sec[hidden]{display:none}   /* display:flex would override hidden */
    .sk3-d-head{display:flex;justify-content:space-between;align-items:flex-start;gap:10px}
    .sk3-d-head h4{margin:0;font-size:18px;line-height:1.3;color:var(--text);word-break:break-word}
    .sk3-d-sub{font-size:13px;color:var(--text3);margin-top:4px}
    .sk3-x{flex:none;width:36px;height:36px;border-radius:8px;border:0;background:var(--surface-2);color:var(--text2);cursor:pointer;display:flex;align-items:center;justify-content:center;font-size:16px}
    .sk3-d-state{display:flex;justify-content:space-between;align-items:center;padding:4px 4px 4px 12px;border-radius:10px;background:var(--surface-1);font-size:14px;font-weight:500;color:var(--text)}
    .sk3-d-sec{display:flex;flex-direction:column;gap:7px}
    .sk3-d-sec h5{margin:0;font-size:13px;font-weight:600;color:var(--text2);display:flex;justify-content:space-between;gap:8px}
    .sk3-d-sec p{margin:0;font-size:14px;line-height:1.55;color:var(--text)}
    .sk3-d-sec ul{margin:0;padding-left:18px;display:flex;flex-direction:column;gap:4px;font-size:14px;line-height:1.5;color:var(--text)}
    .sk3-n{font-variant-numeric:tabular-nums;color:var(--green)} .sk3-n.over{color:var(--red)}
    .sk3-cut{background:var(--danger-wash);color:var(--red);text-decoration:line-through}
    .sk3-note{padding:8px 10px;border-radius:8px;background:var(--warn-wash);font-size:13px!important;line-height:1.5;color:var(--warn-ink)!important}
    .sk3-path{font-size:12.5px!important;color:var(--text3)!important}
    .sk3-path code{font-family:ui-monospace,Consolas,monospace;font-size:12px;padding:1px 5px;border-radius:4px;background:var(--code-bg);color:var(--code-ink);word-break:break-all}
    .sk3-full summary{cursor:pointer;font-size:13px;font-weight:600;color:var(--text2)}
    .sk3-full .sk3-md{margin-top:8px;max-height:320px;overflow:auto;font-size:13.5px;line-height:1.55;padding:10px 12px;border-radius:8px;background:var(--surface-1)}
    .sk3-d-act{display:flex;flex-wrap:wrap;gap:8px;padding-top:14px;border-top:1px solid var(--hairline)}
    .sk3-d-act button{height:40px;padding:0 14px;border-radius:9px;font-size:14px;font-weight:500;cursor:pointer;display:inline-flex;align-items:center;gap:6px;border:1px solid var(--hairline);background:var(--panel-solid);color:var(--text)}
    .sk3-d-act button.pri{border:0;background:var(--accent-solid);color:var(--on-accent);font-weight:600}
    .sk3-d-act button.del{margin-left:auto;border:0;background:transparent;color:var(--red)}
    .sk3-scrim{position:fixed;inset:0;background:var(--scrim);z-index:59;display:none}
    /* Edit form: one column with Save at the end, like the settings page. */
    .sk3-form{display:flex;flex-direction:column;gap:18px;max-width:720px}
    .sk3-form .fld{display:flex;flex-direction:column;gap:6px}
    .sk3-form .fld > label,.sk3-form .lbl{font-size:14px;font-weight:600;color:var(--text)}
    .sk3-form .row{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
    .sk3-form .hint{font-size:12.5px;line-height:1.5;color:var(--text3)}
    .sk3-form .hint.over{color:var(--red)}
    .sk3-form textarea.over{border-color:var(--red)!important}
    .sk3-form .tabs{display:flex;gap:3px;padding:3px;border-radius:9px;background:var(--surface-2)}
    .sk3-form .tabs button{height:30px;padding:0 12px;border:0;border-radius:7px;background:transparent;color:var(--text2);font-size:13px;cursor:pointer}
    .sk3-form .tabs button.sel{background:var(--panel-solid);color:var(--text);box-shadow:var(--shadow-1)}
    .sk3-form .prev{min-height:200px;padding:12px 14px;border:1px solid var(--hairline);border-radius:9px;background:var(--panel-solid);font-size:14px;line-height:1.55}
    .sk3-form .err{padding:9px 12px;border-radius:9px;background:var(--danger-wash);border:1px solid var(--danger-line);color:var(--red);font-size:13.5px}
    .sk3-form .acts{display:flex;gap:10px}
    .sk3-form .acts .s-btn{background:var(--accent-solid)}
    /* Medium screens (small laptops, tablets): the detail panel becomes a drawer over the page
       instead of a third column squeezing the list. */
    @media (max-width:1180px){
      .sk3-detail{position:fixed;top:0;right:0;bottom:0;z-index:60;width:min(420px,100vw);max-width:none;border-radius:0;overflow:auto}
      .sk3-scrim:not([hidden]){display:block}
    }
    /* Phones (<=860px): stacked. The group column becomes one dropdown on top and the list
       takes the full width (the 210px column used to squeeze the list to about 150px). */
    @media (max-width:860px){
      .gr{flex-direction:column;gap:12px}
      .gr-side{width:auto;max-height:none;border:0;padding:0;overflow:visible}
      .gr-side .sec,.gr-side .gr-cat{display:none}
      .gr-pick{display:flex;align-items:center;gap:10px;font-size:15px;color:var(--text2)}
      .gr-pick span{flex:none}
      .gr-sel{flex:1;min-width:0;height:44px;padding:0 10px;border:1px solid var(--hairline);border-radius:10px;
        background:var(--field-bg);color:var(--text);font-size:16px}   /* 16px keeps iOS from zooming */
      .gr-bar input{max-width:none;font-size:16px}   /* 16px keeps iOS from zooming on focus */
      .sk3-merged{display:none}
      .sk3-top{flex-wrap:wrap;gap:10px}
      .sk3-top h3{flex:1 1 100%}
      .sk3-pick{width:44px}
      .sk3-pick input,.sk3-all input{width:20px;height:20px}
      .sk3-nm{font-size:16px}
      .sk3-detail{top:auto;left:0;width:100%;max-height:86vh;border-radius:16px 16px 0 0}
    }`;

	// ---------- Same-name groups ----------
	// The old free-text group box left long-used brains with "ai" next to "AI" and "van-hanh"
	// next to "Van hanh". Groups merge on a key without accents, case or hyphens; the most
	// used spelling names the group (ties prefer accents, a capital, no hyphen). Only the
	// display merges; saving a skill through the form rewrites its file to that name.
	const groupMergeKey = (group) =>
		foldAccents(group).replace(/[-_]+/g, ' ').replace(/\s+/g, ' ').trim();

	function spellingScore(group) {
		let score = 0;
		if (/[^\x00-\x7f]/.test(group)) score += 2;
		if (group && group[0] !== group[0].toLowerCase()) score += 1;
		if (!/[-_]/.test(group)) score += 1;
		return score;
	}

	function mergeSkillGroups(skills) {
		const spellingsByKey = new Map();
		for (const skill of skills) {
			const group = groupOf(skill);
			const key = groupMergeKey(group);
			if (!spellingsByKey.has(key)) spellingsByKey.set(key, new Map());
			const spellings = spellingsByKey.get(key);
			spellings.set(group, (spellings.get(group) || 0) + 1);
		}
		const canonical = new Map();
		const mergedNotes = [];
		for (const [key, spellings] of spellingsByKey) {
			const ranked = [...spellings.entries()].sort(
				(x, y) => y[1] - x[1] || spellingScore(y[0]) - spellingScore(x[0]),
			);
			const winner = ranked[0][0];
			canonical.set(key, winner);
			for (const [loser] of ranked.slice(1)) mergedNotes.push(loser + ' → ' + winner);
		}
		for (const skill of skills) {
			skill.groupRaw = groupOf(skill);
			skill.group = canonical.get(groupMergeKey(skill.groupRaw));
		}
		return mergedNotes;
	}

	const groupsInUse = () =>
		[...new Set(skillView.skills.map(groupOf))].sort((x, y) => x.localeCompare(y, uiLocale()));

	const skillListUrl = () => `/skills?${brainQuery()}`;

	async function loadSkills() {
		injectStudioCss();
		const panel = document.getElementById('panel-skills');
		panel.innerHTML = loadingHtml();
		let data;
		try {
			data = await requestJson(skillListUrl());
		} catch (err) {
			panel.innerHTML = `<div class="empty">${escHtml(t('studio.sk_load_err'))}</div>`;
			return;
		}
		refreshStats();
		// A reload starts a fresh selection: the list may have changed.
		picked.skill.clear();
		skillView.bodies = Object.create(null);
		applySkillList(data);
		drawSkillPage();
	}

	function applySkillList(data) {
		skillView.skills = (data && data.skills) || [];
		skillView.merged = mergeSkillGroups(skillView.skills);
		const stillThere = skillView.skills.some((skill) => skill.slug === skillView.open);
		if (skillView.open && !stillThere) skillView.open = '';
	}

	// Reload while keeping the page and the ticks (after switching a batch on or off).
	async function reloadKeepingPlace() {
		const data = await requestJson(skillListUrl());
		if (!data || !Array.isArray(data.skills)) return;
		applySkillList(data);
		const present = new Set(skillView.skills.map((skill) => skill.slug));
		for (const slug of [...picked.skill]) {
			if (!present.has(slug)) picked.skill.delete(slug);
		}
		drawSkillPage();
		refreshStats();
	}

	const isOn = (skill) => skill.enabled !== false;

	const STATUS_FILTERS = {
		on: (skill) => isOn(skill),
		off: (skill) => !isOn(skill),
		system: (skill) => skill.system,
	};

	// Sorting is stable, so ties keep the server's order.
	const SORT_ORDERS = {
		name: (x, y) => String(x.name).localeCompare(String(y.name), uiLocale()),
		off: (x, y) => (isOn(x) ? 1 : 0) - (isOn(y) ? 1 : 0),
		used: (x, y) => (y.use_count || 0) - (x.use_count || 0),
	};

	function visibleSkills() {
		let shown = filterByGroup(
			skillView.skills,
			skillView,
			(skill) => `${skill.name} ${skill.slug} ${skill.description || ''} ${skill.group || ''}`,
		);
		const keep = STATUS_FILTERS[skillView.status];
		if (keep) shown = shown.filter(keep);
		return shown.slice().sort(SORT_ORDERS[skillView.sort] || SORT_ORDERS.used);
	}

	const exportableSlugs = (skills) =>
		skills.filter((skill) => !skill.system).map((skill) => skill.slug);

	const STATUS_TABS = [
		['all', 'studio.sk_st_all'],
		['on', 'studio.sk_st_on'],
		['off', 'studio.sk_st_off'],
		['system', 'studio.sk_st_sys'],
	];
	const SORT_CHOICES = [
		['used', 'studio.sk_sort_used'],
		['name', 'studio.sk_sort_name'],
		['off', 'studio.sk_sort_off'],
	];

	function skillToolbarHtml() {
		const tabs = STATUS_TABS.map(([key, label]) => {
			const on = skillView.status === key;
			return `<button type="button" data-st="${key}" class="${on ? 'sel' : ''}" aria-pressed="${on}">${escHtml(t(label))}</button>`;
		}).join('');
		const sorts = SORT_CHOICES.map(
			([key, label]) =>
				`<option value="${key}"${skillView.sort === key ? ' selected' : ''}>${escHtml(t(label))}</option>`,
		).join('');
		return (
			`<div class="sk3-seg" role="group" aria-label="${escHtml(t('studio.sk_status_aria'))}">${tabs}</div>` +
			`<label class="sk3-sort">${escHtml(t('studio.sk_sort'))} <select id="skSort">${sorts}</select></label>`
		);
	}

	const skillHeadline = () => {
		const all = skillView.skills;
		return t('studio.sk_count', { n: all.length, on: all.filter(isOn).length });
	};

	// "Select all" adds or removes only what is shown now (group, filter and search), never
	// system skills, which cannot be exported. Unlike the other pages it does not replace the
	// whole set: the export bar keeps ticks across groups.
	function toggleShownSkills() {
		const slugs = exportableSlugs(visibleSkills());
		const allTicked = slugs.length > 0 && slugs.every((slug) => picked.skill.has(slug));
		for (const slug of slugs) {
			if (allTicked) picked.skill.delete(slug);
			else picked.skill.add(slug);
		}
		for (const box of document.querySelectorAll('.sk2-sel'))
			box.checked = picked.skill.has(box.dataset.slug);
		drawBulkBar();
	}

	function drawSkillPage() {
		const panel = document.getElementById('panel-skills');
		if (!panel) return;
		const all = skillView.skills;
		const header =
			`<div class="panel-bar sk3-top"><h3 id="skHead">${escHtml(skillHeadline())}</h3>` +
			'<div class="pb-actions">' +
			`<button class="s-btn-ghost" id="skImport">${ic('package')} ${escHtml(t('studio.sk_import'))}</button>` +
			`<button class="s-btn sk3-new" id="skNew">${ic('plus')} ${escHtml(t('studio.sk_new_btn'))}</button></div></div>`;
		const body = all.length
			? groupFrameHtml(all, skillView, {
					bodyId: 'skBody',
					bodyCls: 'sk3-body',
					searchId: 'skSearch',
					searchPh: t('studio.sk_search_ph2'),
				})
			: `<div class="empty">${escHtml(t('studio.sk_empty'))}</div>`;
		panel.innerHTML = header + body;
		document.getElementById('skNew').onclick = () => openSkillForm(null);
		document.getElementById('skImport').onclick = () => importItems(loadSkills);
		if (!all.length) return;

		const bar = panel.querySelector('.gr-bar');
		const selectAllLabel = escHtml(t('studio.sk_selall_aria'));
		bar.insertAdjacentHTML(
			'afterbegin',
			`<label class="sk3-all" title="${selectAllLabel}"><input type="checkbox" id="skAll" aria-label="${selectAllLabel}"></label>`,
		);
		bar.insertAdjacentHTML('beforeend', skillToolbarHtml());
		if (skillView.merged.length) {
			const note = t('studio.sk_merged', { ds: skillView.merged.join(', ') });
			panel
				.querySelector('.gr-side')
				.insertAdjacentHTML('beforeend', `<div class="sk3-merged">${escHtml(note)}</div>`);
		}
		document.getElementById('skBody').innerHTML =
			'<div id="skBulk" hidden></div>' +
			'<div class="sk3-cols"><div class="sk2-list" id="skList"></div>' +
			`<aside class="sk3-detail" id="skDetail" aria-label="${escHtml(t('studio.sk_detail_aria'))}" hidden></aside></div>` +
			'<div class="sk3-scrim" id="skScrim" hidden></div>';

		document.getElementById('skAll').onchange = toggleShownSkills;
		for (const tab of panel.querySelectorAll('.sk3-seg [data-st]')) {
			tab.onclick = () => {
				skillView.status = tab.dataset.st;
				skillView.page = 0;
				drawSkillPage();
			};
		}
		document.getElementById('skSort').onchange = (change) => {
			skillView.sort = change.target.value;
			skillView.page = 0;
			drawSkillList();
		};
		document.getElementById('skScrim').onclick = closeDetail;
		// A new group, filter or search goes back to page one; switching one skill does not.
		const firstPageThen = (draw) => () => {
			skillView.page = 0;
			draw();
		};
		wireGroupFrame(panel, skillView, {
			searchId: 'skSearch',
			redraw: firstPageThen(drawSkillPage),
			redrawList: firstPageThen(drawSkillList),
		});
		drawSkillList();
		drawBulkBar();
		drawDetail();
	}

	// Long-used brains hold a hundred skills; one page at a time instead of endless scrolling.
	const SKILLS_PER_PAGE = 20;

	function drawSkillList() {
		const holder = document.getElementById('skList');
		if (!holder) return;
		const shown = visibleSkills();
		setCountLabel(document.getElementById('panel-skills'), t('studio.sk_n', { n: shown.length }));
		syncSelectAll(shown);
		if (!shown.length) {
			holder.innerHTML = `<div class="empty">${escHtml(t('studio.sk_no_match'))}</div>`;
			return;
		}
		const cardsFor = (slice) => {
			const fragment = document.createDocumentFragment();
			for (const skill of slice) fragment.appendChild(skillCard(skill));
			return fragment;
		};
		// The shared pager from console.js keeps the current page across a single switch.
		if (typeof window.NaotaPager === 'function') {
			window.NaotaPager(holder, shown, SKILLS_PER_PAGE, cardsFor, '', {
				page: skillView.page,
				onPage: (page) => {
					skillView.page = page;
				},
			});
		} else {
			holder.innerHTML = '';
			holder.appendChild(cardsFor(shown));
		}
	}

	const usedOnText = (skill) =>
		skill.last_used_at ? new Date(skill.last_used_at * 1000).toLocaleDateString(uiLocale()) : '';

	const switchHtml = (skill, on, titled) =>
		`<button type="button" class="sk3-sw" role="switch" aria-checked="${on}"` +
		(titled ? ` title="${escHtml(on ? t('studio.tog_on') : t('studio.tog_off'))}"` : '') +
		` aria-label="${escHtml(t('studio.sk_sw_aria', { ten: skill.name }))}"><span class="sk3-tr"><span class="sk3-kn"></span></span></button>`;

	function skillCardHtml(skill, on) {
		const systemBadge = skill.system
			? ` <span class="sysb" title="${escHtml(t('studio.sys_title'))}">${ic('lock')} ${escHtml(t('studio.sk_sys_badge'))}</span>`
			: '';
		// Usage is a positive-only signal: skills loaded natively through .claude/skills bypass
		// the counter, so no count means silence, not "never used" on most cards.
		let usage = '';
		if (skill.use_count > 0) {
			const when = usedOnText(skill);
			const last = when ? ', ' + escHtml(t('studio.last_used')) + ' ' + when : '';
			usage = `<span>${escHtml(t('studio.used', { n: skill.use_count }))}${last}</span>`;
		}
		const tooLong =
			charCount(skill.description) > SKILL_DESC_MAX
				? `<span class="sk3-warn">${ic('triangle-alert')} ${escHtml(t('studio.sk_too_long'))}</span>`
				: '';
		const pickTitle = skill.system ? t('studio.sk_pick_sys') : t('studio.sel_one');
		return (
			`<label class="sk3-pick" title="${escHtml(pickTitle)}">` +
			`<input type="checkbox" class="sk2-sel" data-slug="${escHtml(skill.slug)}"${skill.system ? ' disabled' : ''} aria-label="${escHtml(t('studio.sk_pick_aria', { ten: skill.name }))}"></label>` +
			'<button type="button" class="sk3-main">' +
			`<span class="sk3-nm">${escHtml(skill.name)}${systemBadge}</span>` +
			`<span class="sk3-ds">${escHtml(skill.description || '')}</span>` +
			`<span class="sk3-meta"><span class="sk3-chip">${escHtml(groupOf(skill))}</span>${usage}${tooLong}</span></button>` +
			switchHtml(skill, on, true)
		);
	}

	// One skill card, built alone so the pager can build a page at a time and a switch can
	// replace just its own card.
	function skillCard(skill) {
		const on = isOn(skill);
		const card = document.createElement('div');
		card.className =
			'sk3-card' + (on ? '' : ' off') + (skillView.open === skill.slug ? ' open' : '');
		card.dataset.slug = skill.slug;
		card.innerHTML = skillCardHtml(skill, on);
		if (!skill.system) {
			const tick = card.querySelector('.sk2-sel');
			bindPickBox('skill', 'skDl', tick, skill.slug);
			tick.addEventListener('change', drawBulkBar);
		}
		card.querySelector('.sk3-main').onclick = () => openDetail(skill.slug);
		wireSwitch(card.querySelector('.sk3-sw'), skill, on);
		return card;
	}

	function wireSwitch(button, skill, on) {
		button.onclick = () => {
			button.disabled = true;
			toggleSkill(skill, !on);
		};
	}

	// The select-all box: ticked when every exportable shown skill is picked, dashed when some are.
	function syncSelectAll(shown) {
		const box = document.getElementById('skAll');
		if (!box) return;
		const exportable = (shown || visibleSkills()).filter((skill) => !skill.system);
		const pickedCount = exportable.filter((skill) => picked.skill.has(skill.slug)).length;
		box.checked = exportable.length > 0 && pickedCount === exportable.length;
		box.indeterminate = pickedCount > 0 && pickedCount < exportable.length;
		box.disabled = !exportable.length;
	}

	// The export bar shows once a skill is ticked. The .zip already holds
	// skills/<slug>/SKILL.md, so there is no format choice: Naota imports it and Claude Code
	// reads it unpacked into .claude.
	function drawBulkBar() {
		const holder = document.getElementById('skBulk');
		if (!holder) return;
		syncSelectAll();
		const count = picked.skill.size;
		if (!count) {
			holder.hidden = true;
			holder.innerHTML = '';
			return;
		}
		holder.hidden = false;
		const title = escHtml(t('studio.sk_picked', { n: count }));
		holder.innerHTML =
			`<div class="sk3-bulk" role="region" aria-label="${title}">` +
			`<div class="sk3-bulk-row"><strong>${title}${infoToggle()}</strong>` +
			`<button type="button" class="main" id="skBulkExport">${ic('download')} ${escHtml(t('studio.sk_export_n', { n: count }))}</button></div>` +
			infoPanel(escHtml(t('studio.sk_export_hint'))) +
			'<div class="sk3-bulk-row sub">' +
			`<button type="button" id="skBulkOn">${escHtml(t('studio.sk_bulk_on'))}</button>` +
			`<button type="button" id="skBulkOff">${escHtml(t('studio.sk_bulk_off'))}</button>` +
			`<button type="button" class="link" id="skBulkClear">${escHtml(t('studio.sk_bulk_clear'))}</button></div></div>`;
		document.getElementById('skBulkExport').onclick = () => downloadPicked('skill');
		document.getElementById('skBulkOn').onclick = () => switchPicked(true);
		document.getElementById('skBulkOff').onclick = () => switchPicked(false);
		document.getElementById('skBulkClear').onclick = () => {
			picked.skill.clear();
			for (const box of document.querySelectorAll('.sk2-sel')) box.checked = false;
			drawBulkBar();
		};
	}

	const sendToggle = (skill, enabled) =>
		postForm('/skills/toggle', {
			slug: skill.slug,
			enabled: enabled ? '1' : '0',
			brain: currentBrain(),
		});

	async function switchPicked(enabled) {
		const targets = skillView.skills.filter(
			(skill) => picked.skill.has(skill.slug) && isOn(skill) !== enabled,
		);
		for (const button of document.querySelectorAll('#skBulk button')) button.disabled = true;
		const failures = [];
		// One at a time: each switch renames a folder and syncs the mirror on disk.
		for (const skill of targets) {
			const answer = await sendToggle(skill, enabled);
			if (!answer || !answer.ok) {
				failures.push(skill.name + (answer && answer.error ? ': ' + answer.error : ''));
			}
		}
		forgetFormCache();
		if (failures.length) alert(t('studio.toggle_err') + '\n' + failures.join('\n'));
		await reloadKeepingPlace();
	}

	async function toggleSkill(skill, enabled) {
		const answer = await sendToggle(skill, enabled);
		// The assistant form's skill list just changed.
		forgetFormCache();
		if (answer && answer.ok) {
			skill.enabled = enabled;
			refreshStats();
		} else {
			alert(t('studio.toggle_err') + ' ' + ((answer && answer.error) || t('studio.sk_net_err')));
		}
		refreshCard(skill);
	}

	// Replace one card, the page headline and the detail panel without redrawing the page.
	function refreshCard(skill) {
		const list = document.getElementById('skList');
		const old =
			list && [...list.querySelectorAll('.sk3-card')].find((el) => el.dataset.slug === skill.slug);
		if (old) old.replaceWith(skillCard(skill));
		const headline = document.getElementById('skHead');
		if (headline) headline.textContent = skillHeadline();
		if (skillView.open === skill.slug) drawDetail();
	}

	// ---------- Detail panel ----------
	function markOpenCard() {
		for (const card of document.querySelectorAll('#skList .sk3-card')) {
			card.classList.toggle('open', card.dataset.slug === skillView.open);
		}
	}

	function openDetail(slug) {
		skillView.open = slug;
		markOpenCard();
		drawDetail();
		const closeButton = document.querySelector('#skDetail .sk3-x');
		if (closeButton) closeButton.focus({ preventScroll: true });
	}

	function closeDetail() {
		skillView.open = '';
		markOpenCard();
		drawDetail();
	}

	// Bullets under the "When to use" heading of SKILL.md (the naota-builder convention puts
	// trigger examples in the body, the description being short).
	const WHEN_HEADING = /^#{1,4}\s*(when to use|dùng khi nào|khi nào dùng|khi nào nên dùng)\b/i;

	function whenToUseItems(body) {
		const lines = String(body || '').split(/\r?\n/);
		const start = lines.findIndex((line) => WHEN_HEADING.test(line.trim()));
		if (start < 0) return [];
		const items = [];
		for (const raw of lines.slice(start + 1)) {
			if (items.length >= 8) break;
			const line = raw.trim();
			if (/^#{1,4}\s/.test(line)) break;
			const bullet = line.match(/^(?:[-*+]|\d+[.)])\s+(.*)$/);
			if (bullet) items.push(bullet[1].replace(/\*\*|__|`/g, ''));
		}
		return items;
	}

	function descriptionSectionHtml(description) {
		const length = charCount(description);
		const chars = [...description];
		const kept = chars.slice(0, SKILL_DESC_MAX).join('');
		const dropped = chars.slice(SKILL_DESC_MAX).join('');
		const counter = escHtml(t('studio.sk_chars', { n: length, max: SKILL_DESC_MAX }));
		return (
			'<section class="sk3-d-sec">' +
			`<h5><span>${escHtml(t('studio.sk_desc_h'))}</span><span class="sk3-n${length > SKILL_DESC_MAX ? ' over' : ''}">${counter}</span></h5>` +
			`<p>${escHtml(kept)}${dropped ? `<span class="sk3-cut">${escHtml(dropped)}</span>` : ''}</p>` +
			(dropped
				? `<p class="sk3-note">${escHtml(t('studio.sk_cut_note', { max: SKILL_DESC_MAX }))}</p>`
				: '') +
			'</section>'
		);
	}

	function detailHtml(skill, on) {
		const usage =
			skill.use_count > 0
				? t('studio.used', { n: skill.use_count }) +
					(skill.last_used_at ? ', ' + t('studio.last_used') + ' ' + usedOnText(skill) : '')
				: t('studio.sk_no_usage');
		const folder = skill.source === '.agents' ? '.agents/skills/' : 'skills/';
		const owner = skill.system ? t('studio.sk_system_lbl') : t('studio.sk_by_you');
		const actions = skill.system
			? ''
			: `<button type="button" id="skDExp" title="${escHtml(t('studio.export_title'))}">${ic('download')} ${escHtml(t('studio.sk_export_one'))}</button>` +
				`<button type="button" class="del" id="skDDel">${ic('trash-2')} ${escHtml(t('common.delete'))}</button>`;
		return (
			'<div class="sk3-d-head">' +
			`<div><h4>${escHtml(skill.name)}</h4><div class="sk3-d-sub">${escHtml(groupOf(skill))} · ${escHtml(owner)}${skill.system ? infoToggle() : ''}</div></div>` +
			`<button type="button" class="sk3-x" aria-label="${escHtml(t('studio.sk_close'))}">${ic('x')}</button></div>` +
			(skill.system ? infoPanel(escHtml(t('studio.sk_sys_note'))) : '') +
			`<div class="sk3-d-state"><span>${escHtml(on ? t('studio.sk_state_on') : t('studio.sk_state_off'))}</span>` +
			switchHtml(skill, on, false) +
			'</div>' +
			descriptionSectionHtml(String(skill.description || '').trim()) +
			`<section class="sk3-d-sec" id="skWhen" hidden><h5>${escHtml(t('studio.sk_when_h'))}</h5><ul></ul></section>` +
			`<section class="sk3-d-sec"><h5>${escHtml(t('studio.sk_activity_h'))}</h5><p>${escHtml(usage)}</p>` +
			`<p class="sk3-path">${escHtml(t('studio.sk_file'))}: <code>${escHtml(folder + skill.slug + '/SKILL.md')}</code></p></section>` +
			`<details class="sk3-full"><summary>${escHtml(t('studio.sk_full'))}</summary>` +
			`<div class="sk3-md" id="skMd"><div class="pg-loading">${escHtml(t('common.loading'))}</div></div></details>` +
			`<div class="sk3-d-act"><button type="button" class="pri" id="skDEdit">${ic('pencil')} ${escHtml(t('common.edit'))}</button>${actions}</div>`
		);
	}

	// Offer the improvement review for a user skill that is switched on.
	function addImproveButton(panel, skill, on) {
		const review = window.NaotaImprovementCandidates;
		if (!on || skill.system || skill.source === '.agents' || !review) return;
		const button = document.createElement('button');
		button.type = 'button';
		button.textContent = t('improve.title');
		const stillCurrent = () =>
			skillView.open === skill.slug &&
			skillView.skills.some((entry) => entry.slug === skill.slug && isOn(entry) && !entry.system);
		button.onclick = () =>
			review.open({ brain: currentBrain(), slug: skill.slug, isCurrent: stillCurrent });
		panel.querySelector('.sk3-d-act').append(button);
	}

	function drawDetail() {
		const panel = document.getElementById('skDetail');
		const scrim = document.getElementById('skScrim');
		if (!panel) return;
		const skill = skillView.skills.find((entry) => entry.slug === skillView.open);
		panel.hidden = !skill;
		if (scrim) scrim.hidden = !skill;
		if (!skill) {
			panel.innerHTML = '';
			return;
		}
		const on = isOn(skill);
		panel.innerHTML = detailHtml(skill, on);
		panel.querySelector('.sk3-x').onclick = closeDetail;
		wireSwitch(panel.querySelector('.sk3-sw'), skill, on);
		panel.querySelector('#skDEdit').onclick = () => openSkillForm(skill.slug);
		addImproveButton(panel, skill, on);
		const exportButton = panel.querySelector('#skDExp');
		if (exportButton) exportButton.onclick = () => exportItem('skill', skill.slug);
		const deleteButton = panel.querySelector('#skDDel');
		if (deleteButton) deleteButton.onclick = () => deleteSkill(skill.slug, skill.name);
		fillSkillBody(skill.slug);
	}

	const markdownHtml = (text) =>
		window.mdToHtml ? window.mdToHtml(text, null) : `<pre>${escHtml(text)}</pre>`;

	// The SKILL.md body feeds "When to use" and "Show all"; fetched once per skill, then kept.
	async function fillSkillBody(slug) {
		let body = skillView.bodies[slug];
		if (body == null) {
			const answer = await requestJson(
				`/skills/get?slug=${encodeURIComponent(slug)}&${brainQuery()}`,
			);
			body = answer && typeof answer.body === 'string' ? answer.body : '';
			skillView.bodies[slug] = body;
		}
		// The user may have opened another skill while this one loaded.
		if (skillView.open !== slug) return;
		const items = whenToUseItems(body);
		const section = document.getElementById('skWhen');
		if (section && items.length) {
			section.querySelector('ul').innerHTML = items
				.map((item) => `<li>${escHtml(item)}</li>`)
				.join('');
			section.hidden = false;
		}
		const full = document.getElementById('skMd');
		if (full)
			full.innerHTML = body.trim() ? markdownHtml(body) : escHtml(t('studio.sk_empty_body'));
	}

	if (!window._skEscGan) {
		window._skEscGan = true;
		document.addEventListener('keydown', (key) => {
			if (key.key === 'Escape' && skillView.open && document.getElementById('skDetail'))
				closeDetail();
		});
	}

	// ---------- Skill create / edit form ----------
	// A file may carry a duplicate spelling of its group ("ai"): the canonical name shown in
	// the group column is preselected, and saving rewrites the file with it.
	function groupSelectOptions(fileGroup) {
		const groups = groupsInUse();
		const key = groupMergeKey(fileGroup || DEFAULT_GROUP);
		const preselected = groups.find((group) => groupMergeKey(group) === key) || '';
		const options =
			groups
				.map(
					(group) =>
						`<option value="${escHtml(group)}"${group === preselected ? ' selected' : ''}>${escHtml(group)}</option>`,
				)
				.join('') +
			`<option value="__new__"${preselected ? '' : ' selected'}>${escHtml(t('studio.group_new'))}</option>`;
		return { options, preselected };
	}

	function skillFormHtml(slug, skill) {
		const { options, preselected } = groupSelectOptions(skill.group);
		const newGroupValue = preselected ? '' : skill.group || '';
		const tab = (name, key, selected) =>
			`<button type="button" role="tab"${selected ? ' class="sel"' : ''} aria-selected="${selected}" data-tab="${name}">${escHtml(t(key))}</button>`;
		return (
			`<div class="panel-bar"><h3>${escHtml(slug ? t('studio.sk_edit') : t('studio.sk_new'))}</h3></div>` +
			'<div class="sk3-form">' +
			`<div class="fld"><label for="skName">${escHtml(t('studio.sk_name'))}</label>` +
			`<input id="skName" class="js-input" value="${escHtml(skill.name)}" placeholder="${escHtml(t('studio.sk_name_ph'))}"></div>` +
			`<div class="fld"><label for="skGroupSel">${escHtml(t('studio.groups'))}</label>` +
			`<select id="skGroupSel" class="js-input">${options}</select>` +
			`<input id="skGroupNew" class="js-input" placeholder="${escHtml(t('studio.sk_group_ph'))}" value="${escHtml(newGroupValue)}"${preselected ? ' hidden' : ''}>` +
			`<span class="hint">${escHtml(t('studio.sk_group_hint'))}</span></div>` +
			`<div class="fld"><div class="row"><label for="skDesc">${escHtml(t('studio.sk_desc_lbl'))}${infoToggle()}</label><span class="hint" id="skDescN"></span></div>` +
			`<textarea id="skDesc" class="js-input" style="min-height:76px">${escHtml(skill.description || '')}</textarea>` +
			infoPanel(escHtml(t('studio.sk_desc_hint', { max: SKILL_DESC_MAX }))) +
			'<span class="hint" id="skDescHint" hidden></span></div>' +
			`<div class="fld"><div class="row"><span class="lbl">${escHtml(t('studio.sk_body_lbl'))}</span>` +
			`<div class="tabs" role="tablist">${tab('edit', 'studio.sk_tab_edit', true)}${tab('preview', 'studio.sk_tab_preview', false)}</div></div>` +
			`<textarea id="skBody" class="js-input" aria-label="${escHtml(t('studio.sk_body_lbl'))}" style="min-height:260px;font-family:ui-monospace,monospace">${escHtml(skill.body || '')}</textarea>` +
			'<div class="prev" id="skPrev" hidden></div></div>' +
			'<div class="err" id="skErr" role="alert" hidden></div>' +
			`<div class="acts"><button class="s-btn" id="skSave">${ic('save')} ${escHtml(t('common.save'))}</button>` +
			`<button class="s-btn-ghost" id="skCancel">${escHtml(t('common.cancel'))}</button></div>` +
			'</div>'
		);
	}

	async function openSkillForm(slug) {
		const panel = document.getElementById('panel-skills');
		let skill = { slug: '', name: '', group: 'Chung', description: '', body: '' };
		if (slug) {
			try {
				skill = await requestJson(`/skills/get?slug=${encodeURIComponent(slug)}&${brainQuery()}`);
			} catch (err) {
				// requestJson never throws; the empty form stays as the fallback.
			}
		}
		panel.innerHTML = skillFormHtml(slug, skill);
		const find = (selector) => panel.querySelector(selector);
		const groupSelect = find('#skGroupSel');
		const newGroup = find('#skGroupNew');
		const description = find('#skDesc');
		const errorBox = find('#skErr');
		const counter = find('#skDescN');
		const overHint = find('#skDescHint');

		groupSelect.onchange = () => {
			newGroup.hidden = groupSelect.value !== '__new__';
			if (!newGroup.hidden) newGroup.focus();
		};
		// Returns true when the description is over the cap; the warning sits under the box.
		const checkLength = () => {
			const length = charCount(description.value);
			const over = length > SKILL_DESC_MAX;
			counter.textContent = t('studio.sk_chars', { n: length, max: SKILL_DESC_MAX });
			counter.classList.toggle('over', over);
			description.classList.toggle('over', over);
			overHint.textContent = over
				? t('studio.sk_desc_over', { n: length, max: SKILL_DESC_MAX })
				: '';
			overHint.hidden = !over;
			overHint.classList.toggle('over', over);
			return over;
		};
		description.oninput = checkLength;
		checkLength();

		const tabs = panel.querySelectorAll('.tabs [data-tab]');
		for (const tab of tabs) {
			tab.onclick = () => {
				const previewing = tab.dataset.tab === 'preview';
				for (const other of tabs) {
					other.classList.toggle('sel', other === tab);
					other.setAttribute('aria-selected', String(other === tab));
				}
				const source = find('#skBody');
				const preview = find('#skPrev');
				preview.innerHTML = previewing ? markdownHtml(source.value) : '';
				preview.hidden = !previewing;
				source.hidden = previewing;
			};
		}
		find('#skCancel').onclick = () => loadSkills();
		find('#skSave').onclick = async () => {
			const name = find('#skName').value.trim();
			const showError = (message) => {
				errorBox.textContent = message;
				errorBox.hidden = false;
			};
			errorBox.hidden = true;
			if (!name) {
				showError(t('studio.need_sk_name'));
				find('#skName').focus();
				return;
			}
			if (checkLength()) {
				description.focus();
				return;
			}
			const chosenGroup =
				groupSelect.value === '__new__' ? newGroup.value.trim() : groupSelect.value;
			const saveButton = find('#skSave');
			saveButton.disabled = true;
			saveButton.textContent = t('settings.saving');
			// Server errors (a description over the cap, say) used to vanish while the form
			// closed as if saved.
			const answer = await postForm('/skills', {
				name,
				group: chosenGroup || DEFAULT_GROUP,
				description: description.value,
				body: find('#skBody').value,
				slug: skill.slug || '',
				brain: currentBrain(),
			});
			if (!answer || answer.error || answer.ok === false) {
				showError(
					t('studio.sk_save_err') + ' ' + ((answer && answer.error) || t('studio.sk_net_err')),
				);
				saveButton.disabled = false;
				saveButton.innerHTML = `${ic('save')} ${escHtml(t('common.save'))}`;
				return;
			}
			forgetFormCache();
			if (skill.slug) delete skillView.bodies[skill.slug];
			loadSkills();
		};
	}

	async function deleteSkill(slug, name) {
		if (!confirm(t('studio.del_sk', { ten: name, slug }))) return;
		await postForm('/skills/delete', { slug, brain: currentBrain() });
		forgetFormCache();
		if (skillView.open === slug) skillView.open = '';
		loadSkills();
	}

	// Studio is split into separate rail pages. The console reaches the loaders through this
	// object; the workspace page borrows both editors and the export button. window.openStudio
	// and the Studio button live in app.js, because this file loads with the lazy "congviec"
	// group and those must work from the first second.
	window.NaotaStudio = {
		workflows: loadWorkflows,
		agents: loadAgents,
		skills: loadSkills,
		editAgent,
		editWorkflow,
		exportItem,
		importItems,
		// The Models page calls this after adding or removing a key: the assistant form's
		// model list is built from /settings.
		quenForm: forgetFormCache,
		// Tag counting and filtering of the agent page, so tests run the real code.
		tags: () => ({
			demTag: countTags,
			tagCap: tagPairs,
			locTheoNhom: filterByGroup,
			khungNhomHtml: groupFrameHtml,
			TAG_NONE,
		}),
	};
})();
