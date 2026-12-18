// NAOTA chat history column. chat-zoom.js and the Partners page give it a container through
// window.NaotaChatSide.attach; it draws the "new chat" button, the search box, the project picker and the
// chats grouped by day. Each row has one "..." menu (pin, move, rename, share, export, read state, archive,
// delete), shown as a dropdown on a desktop and as a bottom sheet on a phone. The same file owns the
// project / chat / assistant documents drawer and the chip in the chat title bar.
(() => {
	'use strict';

	// Dates follow the interface language, not a fixed Vietnamese locale.
	const uiLocale = () => (window.NaotaI18n && NaotaI18n.locale()) || 'vi-VN';
	function htmlToNode(markup) {
		const holder = document.createElement('div');
		holder.innerHTML = markup.trim();
		return holder.firstChild;
	}
	function escapeHtml(raw) {
		return (raw || '')
			.replace(/&/g, '&amp;')
			.replace(/</g, '&lt;')
			.replace(/>/g, '&gt;')
			.replace(/"/g, '&quot;')
			.replace(/'/g, '&#39;');
	}
	// Value of `read()`, or `fallback` when it throws (blocked storage, a module that is not loaded yet).
	function attempt(read, fallback) {
		try {
			return read();
		} catch (failure) {
			return fallback;
		}
	}
	const sessionsApi = () => window.NaotaSessions;
	const activeBrain = () => attempt(() => sessionsApi() && sessionsApi().brain(), '') || 'brain';
	const openChatId = () => attempt(() => sessionsApi() && sessionsApi().current(), null) || null;

	// Unread state. The server flags a chat once Naota answers after the owner last looked; the chat visible on
	// screen counts as read.
	function chatVisible() {
		if (document.visibilityState && document.visibilityState !== 'visible') return false;
		const chatArea = document.getElementById('chatArea');
		return !!(chatArea && chatArea.getClientRects().length);
	}
	// A chat that is still running shows a spinner instead of a dot, so it is left out of the server's unread
	// counts.
	function chatBusy(sid) {
		return !!(sid && window.NaotaRunning && window.NaotaRunning.has(sid));
	}
	// "Mark as unread" on the open chat: keep it unread until the owner leaves it or a new turn starts there.
	let keptUnreadId = null;
	function isKeptUnread(sid) {
		if (keptUnreadId && (keptUnreadId !== openChatId() || chatBusy(keptUnreadId)))
			keptUnreadId = null;
		return !!keptUnreadId && sid === keptUnreadId;
	}
	function skipIdsForUnread() {
		const skipIds = [];
		if (window.NaotaRunning)
			for (const id of window.NaotaRunning) {
				if (id && skipIds.length < 50) skipIds.push(String(id));
			}
		const current = openChatId();
		if (current && chatVisible() && !isKeptUnread(current) && skipIds.indexOf(current) < 0)
			skipIds.push(current);
		return skipIds;
	}
	function skipParam() {
		const skipIds = skipIdsForUnread();
		return skipIds.length ? `&skip=${encodeURIComponent(skipIds.join(','))}` : '';
	}
	// One pending timer per chat, so switching quickly still reports every chat as read.
	const readDebounce = {};
	const READ_REPORT_DELAY_MS = 400;
	function reportRead(sid) {
		if (!sid || readDebounce[sid]) return;
		// Many events fire per turn; send a single request.
		const send = () => {
			delete readDebounce[sid];
			attempt(() =>
				fetch(`/sessions/${encodeURIComponent(sid)}/read`, { method: 'POST' }).catch(() => {}),
			);
		};
		readDebounce[sid] = setTimeout(send, READ_REPORT_DELAY_MS);
	}
	function readOpenChat() {
		const sid = openChatId();
		if (sid && chatVisible() && !isKeptUnread(sid)) {
			reportRead(sid);
			dropUnreadDot(sid);
		}
	}
	// Remove one chat's dot from the visible rows and the cache without a reload.
	function dropUnreadDot(sid) {
		for (const item of (listCache && listCache.items) || []) {
			if (item.id === sid) item.unread = false;
		}
		for (const rowEl of chatRows()) {
			if (rowEl.getAttribute('data-sid') !== sid) continue;
			rowEl.classList.remove('has-unread');
			const dotEl = rowEl.querySelector('.ci-unread');
			if (dotEl) dotEl.remove();
		}
	}
	// Chat rows currently drawn in the history list (none before the column is mounted).
	function chatRows() {
		return historyList ? Array.from(historyList.querySelectorAll('.cside-item[data-sid]')) : [];
	}

	const twoDigits = (n) => String(n).padStart(2, '0');
	// Time for today's chats, day/month for this year, day/month/yy before that.
	function shortStamp(ts) {
		return attempt(() => {
			const when = new Date(ts * 1000);
			const today = new Date();
			if (when.toDateString() === today.toDateString()) {
				return when.toLocaleTimeString(uiLocale(), { hour: '2-digit', minute: '2-digit' });
			}
			const dayMonth = `${twoDigits(when.getDate())}/${twoDigits(when.getMonth() + 1)}`;
			const sameYear = when.getFullYear() === today.getFullYear();
			return sameYear ? dayMonth : `${dayMonth}/${String(when.getFullYear()).slice(2)}`;
		}, '');
	}

	function dayBucket(ts) {
		const midnight = new Date();
		midnight.setHours(0, 0, 0, 0);
		const dayStart = midnight.getTime() / 1000;
		// Day group labels have their own keys, independent from the usage page wording.
		if (ts >= dayStart) return window.t('sess.grp_hom_nay');
		if (ts >= dayStart - 86400) return window.t('sess.grp_hom_qua');
		if (ts >= dayStart - 6 * 86400) return window.t('sess.grp_7days');
		return window.t('cs.cl_older');
	}

	// The mounted column and the nodes inside it.
	let columnEl = null;
	let historyList = null;
	let searchBox = null;
	let searchDelay = null;
	let refreshDelay = null;
	// Channel filter, used by the Partners page: the same column, showing only one assistant's or workflow's
	// chats. State lives at file level because only one page mounts the column at a time.
	let channelFilter = '';
	let newChatHandler = null; // Partners page override for the "new chat" button.
	// Optional row decorator from the host page: returns {dau, meta} HTML for a row. The column never fetches
	// that data itself.
	let rowDecorator = null;
	// Which side tab (chats or brain folders) was last used.
	const SIDE_TAB_KEY = 'naota.chatside.tab';
	let sideTab = 'chat';
	let treePane = null;
	const storedSideTab = () =>
		attempt(() => localStorage.getItem(SIDE_TAB_KEY), '') === 'files' ? 'files' : 'chat';

	// The picked project is a per-device view choice, kept in localStorage per brain: "" means all, "none"
	// means chats without a project, anything else is a project id.
	const PROJECT_PICK_KEY = 'naota.chatside.project';
	let projectList = [];
	let projectBar = null;
	let looseUnread = 0;
	let autoFileChats = false;
	let projectsTimer = null;
	let projectsSeq = 0;
	let projectsFor = ''; // Channel whose counts projectList currently holds.

	// Each history column remembers its own project pick; the Chat page keeps the original key.
	function pickKeyFor(channel) {
		return `${PROJECT_PICK_KEY}.${activeBrain()}${channel ? `|${channel}` : ''}`;
	}
	const pickKey = () => pickKeyFor(channelFilter);
	const storedPick = (key) => attempt(() => localStorage.getItem(key), '') || '';
	const pickedProject = () => storedPick(pickKey());
	// The Chat page pick, whichever column is mounted. Chats minted in the browser are always Naota's own, so
	// claim() reads this one.
	const chatPageProject = () => storedPick(pickKeyFor(''));
	// Workflow histories have no projects; the Chat page, assistants and coding chats do.
	function channelUsesProjects(channel) {
		return !channel || /^(agent|coding):/.test(String(channel));
	}
	const usesProjects = () => channelUsesProjects(channelFilter);
	const filterProject = () => (usesProjects() ? pickedProject() : '');
	// Channel query for /sessions, /sessions/search and /projects. An assistant's history includes its bots
	// (bots=1).
	function channelParams() {
		if (!channelFilter) return '';
		const bots = channelFilter.startsWith('agent:') ? '&bots=1' : '';
		return `&channel=${encodeURIComponent(channelFilter)}${bots}`;
	}
	function storePickedProject(id) {
		attempt(() => (id ? localStorage.setItem(pickKey(), id) : localStorage.removeItem(pickKey())));
	}
	const findProject = (id) => projectList.find((proj) => proj.id === id) || null;
	// The picked project's unread chats already show dots in the list; only the others need a folder dot.
	function projectHasNews(proj) {
		return proj.id !== pickedProject() && Number(proj.unread_count) > 0;
	}
	function looseChatsHaveNews() {
		return pickedProject() !== 'none' && looseUnread > 0;
	}
	function someFolderUnread() {
		return looseChatsHaveNews() || projectList.some(projectHasNews);
	}
	function pickerRowHasNews(id) {
		if (id === 'none') return looseChatsHaveNews();
		const proj = findProject(id);
		return !!(proj && projectHasNews(proj));
	}
	function unreadDotHtml(unread) {
		const caption = escapeHtml(window.t('sess.proj_unread'));
		const hidden = unread ? '' : ' hidden';
		return `<span class="cs-proj-unread" role="img" title="${caption}" aria-label="${caption}"${hidden}></span>`;
	}
	function syncUnreadDots() {
		if (projectBar) {
			const dotEl = projectBar.querySelector('.cs-proj-unread');
			if (dotEl) dotEl.hidden = !someFolderUnread();
		}
		// Update an open picker in place so it keeps focus.
		if (popoverEl)
			for (const rowEl of popoverEl.querySelectorAll('[data-unread-project]')) {
				let dotEl = rowEl.querySelector('.cs-proj-unread');
				if (dotEl) dotEl.hidden = !pickerRowHasNews(rowEl.getAttribute('data-unread-project'));
			}
	}
	function queueProjectsReload() {
		if (!projectBar) return;
		clearTimeout(projectsTimer);
		projectsTimer = setTimeout(() => fetchProjects(), 150);
	}
	// Returns HTML (the icon is an svg); the typed name is escaped here.
	function pickerLabelHtml() {
		const current = pickedProject();
		if (!current) return `${ic('layers')} ${window.t('sess.proj_all')}`;
		if (current === 'none') return `${ic('circle')} ${window.t('sess.proj_none')}`;
		const proj = findProject(current);
		if (!proj) return `${ic('layers')} ${window.t('sess.proj_all')}`;
		return `${projectIcon(proj)} ${escapeHtml(proj.name)}`;
	}

	// Folder icon when the project has none.
	function projectIcon(proj) {
		return projectIconSvg((proj || {}).icon) || ic('folder');
	}

	// Parsed JSON of a GET; rejects on a network or parse error.
	const getJson = (url) => fetch(url).then((res) => res.json());

	async function postForm(endpoint, payload) {
		const form = new FormData();
		for (const field of Object.keys(payload || {})) {
			form.append(field, payload[field]);
		}
		return fetch(endpoint, { method: 'POST', body: form })
			.then((res) => res.json())
			.catch((failure) => ({ error: String(failure) }));
	}

	async function fetchProjects() {
		const askedBrain = activeBrain(),
			askedChannel = channelFilter,
			ticket = ++projectsSeq;
		const labelBefore = pickerLabelHtml();
		try {
			// Counts are for the column on screen.
			const reply = await (
				await fetch(
					`/projects?brain=${encodeURIComponent(askedBrain)}${channelParams()}${skipParam()}`,
				)
			).json();
			if (ticket !== projectsSeq || askedBrain !== activeBrain() || askedChannel !== channelFilter)
				return;
			projectList = reply.projects || [];
			projectsFor = askedChannel;
			looseUnread = Number(reply.ungrouped_unread) || 0;
			autoFileChats = reply.auto_project === true;
		} catch (failure) {
			return;
		}
		// The picked project was deleted elsewhere: fall back to all chats.
		const current = pickedProject();
		if (current && current !== 'none' && !findProject(current)) storePickedProject('');
		// Usually only counts changed: keep the picker button (and its focus) unless the label moved.
		if (
			labelBefore !== pickerLabelHtml() ||
			(projectBar && !projectBar.querySelector('.cs-proj-cur'))
		)
			drawProjectBar();
		drawChatChips();
		paintProjectTags();
		syncUnreadDots();
	}

	// Project tag on a chat row. Rows can be drawn before /projects answers, so the tag is a placeholder filled
	// in later.
	function projectTagHtml(pid) {
		const proj = findProject(pid);
		return proj
			? `${projectIcon(proj)}<span class="ci-proj-name">${escapeHtml(proj.name || '')}</span>`
			: '';
	}
	function paintProjectTags() {
		if (!historyList) return;
		for (const tagEl of historyList.querySelectorAll('.ci-proj[data-pid]')) {
			let proj = findProject(tagEl.getAttribute('data-pid'));
			tagEl.innerHTML = projectTagHtml(tagEl.getAttribute('data-pid'));
			tagEl.title = proj ? window.t('sess.proj_tag_title', { ten: proj.name || '' }) : '';
		}
	}

	function drawProjectBar() {
		if (!projectBar) return;
		const current = pickedProject();
		projectBar.innerHTML = [
			`<button class="cs-proj-cur" type="button" title="`,
			`${escapeHtml(window.t('sess.proj_pick_title'))}"><span class="cs-proj-name">`,
			`${pickerLabelHtml()}</span>${unreadDotHtml(someFolderUnread())}`,
			`<span class="cs-proj-caret">${ic('chevron-down')}</span></button>`,
			`${current ? `<button class="cs-proj-x" type="button" title="${escapeHtml(window.t('sess.proj_clear_title'))}">${ic('x')}</button>` : ''}`,
			`<button class="cs-proj-add" type="button" title="`,
			`${escapeHtml(window.t('sess.proj_add_title'))}">${ic('folder-plus')}</button>`,
		].join('');
		projectBar.querySelector('.cs-proj-cur').onclick = (evt) => {
			showProjectPicker(evt.currentTarget);
		};
		projectBar.querySelector('.cs-proj-add').onclick = () => {
			createProject();
		};
		const clearBtn = projectBar.querySelector('.cs-proj-x');
		if (clearBtn)
			clearBtn.onclick = () => {
				selectProject('');
			};
	}

	function selectProject(id) {
		storePickedProject(id);
		shownCount = HISTORY_STEP;
		listCache = null; // the cache belongs to the old filter
		drawProjectBar();
		drawChatChips();
		reloadHistory();
	}

	function showProjectPicker(anchorEl) {
		const current = pickedProject();
		const entries = [
			{
				label: window.t('sess.proj_all'),
				icon: 'layers',
				on: !current,
				run: () => selectProject(''),
			},
			// "none" never collides with a real id (ids are hex uuids).
			{
				label: window.t('sess.proj_none'),
				icon: 'circle',
				on: current === 'none',
				projectId: 'none',
				unread: looseChatsHaveNews(),
				run: () => selectProject('none'),
			},
		];
		if (projectList.length) entries.push(SEPARATOR);
		for (const proj of projectList) {
			entries.push({
				label: proj.name,
				icon: proj.icon || 'folder',
				right: proj.session_count == null ? '' : String(proj.session_count), // null while this column's counts load
				on: current === proj.id,
				projectId: proj.id,
				unread: projectHasNews(proj),
				run: () => selectProject(proj.id),
				pinIcon: proj.pinned ? 'pin' : '',
				// One "..." button per project instead of hover icons: room for long names, and it works on touch screens.
				acts: [
					{
						icon: 'ellipsis-vertical',
						title: window.t('sess.proj_acts'),
						run: () => showProjectActions(anchorEl, proj),
					},
				],
			});
		}
		entries.push(SEPARATOR);
		entries.push({ label: window.t('sess.proj_new'), run: () => createProject() });
		// Automatic filing of chats into a matching project; off unless ticked.
		if (projectList.length) {
			entries.push({
				label: window.t('sess.auto_project'),
				icon: autoFileChats ? 'circle-check' : 'circle',
				on: autoFileChats,
				run: () => flipAutoFiling(),
			});
		}
		if (projectList.length > 1 && window.NaotaReorder) {
			entries.push({
				label: window.t('reorder.menu_projects'),
				icon: 'arrow-up-down',
				run: () => sortProjects(),
			});
		}
		showPopover(anchorEl, entries);
	}

	function flipAutoFiling() {
		const enable = !autoFileChats,
			form = new FormData();
		form.append('section', 'chat');
		form.append('data', JSON.stringify({ auto_project: enable }));
		fetch('/settings', { method: 'POST', body: form, credentials: 'same-origin' })
			.then((res) => res.json())
			.then((reply) => {
				if (!reply || reply.ok === false) throw new Error('save');
				autoFileChats = enable;
				if (window.NaotaToast)
					window.NaotaToast(window.t(enable ? 'sess.auto_project_on' : 'sess.auto_project_off'));
			})
			.catch(() => {
				if (window.NaotaToast) window.NaotaToast(window.t('sess.auto_project_fail'), true);
			});
	}

	function sortProjects() {
		const reorder = window.NaotaReorder,
			brainId = activeBrain();
		reorder.open({
			title: window.t('reorder.title_projects'),
			items: projectList.map((proj) => ({
				id: proj.id,
				label: proj.name,
				icon: proj.icon || 'folder',
			})),
			save: (orderedIds) =>
				reorder
					.post('/projects/order', { brain: brainId, order: JSON.stringify(orderedIds) })
					.then((res) => {
						if (!res.ok) return (res.d && res.d.error) || window.t('reorder.save_err');
						return Promise.resolve(fetchProjects()).then(() => '');
					}),
		});
	}

	// Reorder pinned chats; receives the pinned rows currently listed.
	function sortPinnedChats(pinnedList) {
		const reorder = window.NaotaReorder;
		reorder.open({
			title: window.t('reorder.title_pins'),
			items: pinnedList.map((chat) => ({
				id: chat.id,
				label: chat.title || chat.preview || window.t('sess.untitled'),
				icon: 'pin',
			})),
			save: (orderedIds) =>
				reorder.post('/sessions/pin-order', { order: JSON.stringify(orderedIds) }).then((res) => {
					if (!res.ok) return (res.d && res.d.error) || window.t('reorder.save_err');
					listCache = null;
					return Promise.resolve(reloadHistory()).then(() => '');
				}),
		});
	}

	// Actions of one project, shown inside the same popover with a way back, so there is never a second layer
	// to close.
	function showProjectActions(anchorEl, proj) {
		showPopover(anchorEl, [
			// The full project name, wrapped, so the owner can confirm which project is being changed.
			{
				label: proj.name,
				icon: proj.icon || 'folder',
				wrap: true,
				run: () => selectProject(proj.id),
			},
			SEPARATOR,
			{
				label: proj.pinned ? window.t('sess.proj_unpin') : window.t('sess.proj_pin'),
				icon: 'pin',
				run: () => toggleProjectPin(proj),
			},
			{
				label: window.t('sess.proj_drawer'),
				icon: 'sliders-horizontal',
				run: () => showProjectDrawer(proj.id),
			},
			{
				label: window.t('sess.proj_icon'),
				icon: 'palette',
				run: () =>
					showIconPicker(anchorEl, proj.icon || '', (picked) => {
						postForm(`/projects/${encodeURIComponent(proj.id)}/update`, { icon: picked }).then(
							fetchProjects,
						);
					}),
			},
			{ label: window.t('proj.rename'), icon: 'pencil', run: () => retitleProject(proj) },
			SEPARATOR,
			{ label: window.t('sess.proj_delete'), icon: 'trash-2', run: () => deleteProject(proj) },
			SEPARATOR,
			{
				label: window.t('sess.proj_back'),
				icon: 'chevron-left',
				run: () => showProjectPicker(anchorEl),
			},
		]);
	}

	// Form flag for a boolean field.
	const flag = (on) => (on ? '1' : '0');
	const pinUrl = (kind, id) => `/${kind}/${encodeURIComponent(id)}/pin`;

	async function toggleProjectPin(proj) {
		await postForm(pinUrl('projects', proj.id), { pinned: flag(!proj.pinned) });
		await fetchProjects();
		// drawProjectBar() replaced the old anchor, so look it up again.
		const anchorBtn = projectBar && projectBar.querySelector('.cs-proj-cur');
		// Pinning changes the order, so show the reordered list next.
		if (anchorBtn) showProjectPicker(anchorBtn);
	}

	// Trimmed answer of a prompt, or '' when cancelled or blank.
	const askName = (key, current) => (prompt(window.t(key), current) || '').trim();

	async function createProject() {
		const name = askName('sess.proj_new_q', '');
		if (!name) return;
		const created = await postForm('/projects', { name, brain: activeBrain() });
		await fetchProjects();
		if (!created || !created.id) return;
		selectProject(created.id);
		// Start an empty chat that will be claimed into the new project, then open the drawer with the welcome
		// banner. On the Partners page the host makes a chat with that assistant instead.
		attempt(() => (newChatHandler ? newChatHandler() : sessionsApi() && sessionsApi().new()));
		forgetChatMeta();
		showWelcome = true;
		showProjectDrawer(created.id);
	}

	async function retitleProject(proj) {
		const name = askName('sess.proj_rename_q', proj.name || '');
		if (name) await postForm(`/projects/${encodeURIComponent(proj.id)}/update`, { name });
		else return;
		await fetchProjects();
		drawProjectBar();
	}

	async function deleteProject(proj) {
		// total_count covers every page and archived chats; session_count only this column.
		const chatTotal =
			proj.total_count != null ? Number(proj.total_count) || 0 : proj.session_count || 0;
		const countLine = chatTotal
			? window.t('sess.proj_del_n', { count: chatTotal })
			: window.t('sess.proj_del_empty');
		if (!confirm(`${window.t('sess.proj_del_q', { ten: proj.name || '' })}\n\n${countLine}`))
			return;
		await postForm(`/projects/${encodeURIComponent(proj.id)}/delete`, {});
		if (projectDetail && projectDetail.id === proj.id) {
			projectDetail = null;
			closeDrawer();
		}
		forgetChatMeta();
		if (pickedProject() === proj.id) storePickedProject('');
		await fetchProjects();
		reloadHistory();
	}

	// Project drawer (instructions, learned notes, documents). The chip describes the project of the open chat
	// (sessions.project_id), which can differ from the list filter.

	const INSTRUCTIONS_CHAR_LIMIT = 4000; // PROJECT_INSTRUCTIONS_MAX in server/sessions.py
	let projectDetail = null;
	let drawerTab = 'instr';
	let drawerEl = null; // built once, attached to body
	let instructionsTimer = null;
	let showWelcome = false; // welcome banner right after creating a project
	// Add form mode: "search" (brain file), "upload", "link" or "repo".
	let addFormOpen = false,
		addMode = 'search';
	// "project", "cuoc" (the open chat) or "agent" (one assistant)
	let drawerMode = 'project';
	let chatMeta = { sid: '', pid: '', title: '', archived: false }; // cached /meta answer for the open chat

	function phrase(key, vars) {
		return window.t ? window.t(key, vars) : key;
	}

	// The project that applies to the current chat.
	async function projectOfChat() {
		const sid = openChatId();
		// Before the server knows the chat, use the pick that will claim it: the assistant column on the Partners
		// page, the Chat page otherwise.
		const picked = onPartnersPage() ? pickedProject() : chatPageProject();
		const pickedReal = picked && picked !== 'none' ? picked : '';
		if (!sid) return pickedReal;
		if (chatMeta.sid === sid) return chatMeta.pid;
		let pid = '',
			heading = '',
			archived = false;
		try {
			const res = await fetch(`/sessions/${encodeURIComponent(sid)}/meta`);
			if (res.ok) {
				const reply = await res.json();
				pid = (reply && reply.project_id) || '';
				heading = (reply && reply.title) || '';
				archived = !!(reply && reply.archived);
			} else pid = pickedReal; // 404: the id exists only in the browser so far
		} catch (failure) {
			return pickedReal;
		} // network error: do not cache a guess
		chatMeta = { sid: sid, pid: pid, title: heading, archived: archived };
		return pid;
	}

	function forgetChatMeta() {
		chatMeta = { sid: '', pid: '', title: '', archived: false };
	}
	// Partners page visible with an assistant column mounted.
	function projectChipHtml(proj) {
		const counts = [
			proj.file_count ? `<span class="pc-n">${ic('file-text')}${proj.file_count}</span>` : '',
			proj.link_count ? `<span class="pc-n">${ic('link')}${proj.link_count}</span>` : '',
		].join('');
		// A dot marks a project that already feeds the chat something.
		const feeds = proj.has_instructions || proj.file_count || proj.link_count;
		const name = `<span class="pc-name">${escapeHtml(proj.name)}</span>`;
		const meta = counts ? `<span class="pc-meta">${counts}</span>` : '';
		const title = escapeHtml(phrase('proj.chip_title'));
		return `<button class="proj-chip${feeds ? ' co-gi' : ''}" type="button" title="${title}"><span class="pc-ico">${projectIcon(proj)}</span>${name}${meta}<span class="pc-dot"></span></button>`;
	}
	function onPartnersPage() {
		const chipHost = document.querySelector('.proj-chip-host[data-proj-only]');
		return !!(channelFilter && chipHost && chipHost.getClientRects().length);
	}

	// Title of the open chat beside the collapse button; it reuses the /meta answer, and clicking it renames a
	// saved chat.
	function drawChatTitle() {
		const hostEls = document.querySelectorAll('.cp-conv-host');
		if (!hostEls.length) return;
		const sid = openChatId();
		const done = !!(sid && chatMeta.sid === sid && chatMeta.title);
		const text = done ? chatMeta.title : phrase('top.new_chat');
		for (const host of hostEls) {
			let existing = host.querySelector('.cp-conv');
			if (existing && existing.dataset.sid === (sid || '') && existing.dataset.text === text)
				continue; // unchanged, skip the redraw
			const hint = escapeHtml(done ? phrase('cs.cp_title_rename', { ten: text }) : text);
			const label = `<span class="cp-conv-t">${escapeHtml(text)}</span>${done ? ic('pencil') : ''}`;
			host.innerHTML = `<button class="cp-conv${done ? '' : ' is-new'}" type="button" title="${hint}" aria-label="${hint}">${label}</button>`;
			const btn = host.querySelector('.cp-conv');
			btn.dataset.sid = sid || '';
			btn.dataset.text = text;
			if (done) btn.onclick = () => promptRename({ id: sid, title: text });
		}
	}

	async function drawChatChips() {
		const hostEls = document.querySelectorAll('.proj-chip-host');
		if (!hostEls.length) return;
		const pid = await projectOfChat();
		drawChatTitle();
		let proj = pid ? findProject(pid) : null;
		// After a reload the project list may not be there yet. Load it here directly: fetchProjects() calls back
		// into this function.
		if (pid && !proj && !projectList.length) {
			// Ask for the mounted column's counts, and keep the answer only if that column is still mounted.
			const askedChannel = channelFilter;
			const url = `/projects?brain=${encodeURIComponent(activeBrain())}${channelParams()}`;
			const reply = await getJson(url).catch(() => null);
			if (reply && !projectList.length && askedChannel === channelFilter) {
				projectList = reply.projects || [];
				projectsFor = askedChannel;
			}
			proj = findProject(pid);
		}
		// Paperclip (documents of this chat) and share buttons, whenever the chat is saved.
		let markup = openChatId()
			? [
					`<button class="cts-btn" type="button" title="${escapeHtml(phrase('cts.open'))}">`,
					`${ic('paperclip')}</button><button class="cts-btn cts-share" type="button" title="`,
					`${escapeHtml(phrase('cts.share'))}" aria-label="${escapeHtml(phrase('cts.share'))}">`,
					`${ic('share-2')}</button>`,
				].join('')
			: '';
		// The chip is built alone (the Partners bar shows only the chip) and appended to the buttons.
		const chipHtml = proj ? projectChipHtml(proj) : '';
		markup += chipHtml;
		// Archived chat: say so in the bar, with a way back.
		const sidOpen = openChatId();
		if (sidOpen && chatMeta.sid === sidOpen && chatMeta.archived) {
			markup = [
				`<button class="cs-arch-chip" type="button" title="`,
				`${escapeHtml(phrase('sess.arch_back'))}">${ic('archive')}<span>`,
				`${escapeHtml(phrase('sess.arch_chip'))}</span><b>`,
				`${escapeHtml(phrase('sess.arch_back'))}</b></button>${markup}`,
			].join('');
		}
		// The Partners page bar has its own paperclip, so hosts marked data-proj-only get the project chip alone.
		for (const host of hostEls) {
			host.innerHTML = host.hasAttribute('data-proj-only') ? chipHtml : markup;
			let archBtn = host.querySelector('.cs-arch-chip');
			if (archBtn)
				archBtn.onclick = () => {
					setArchived({ id: sidOpen }, false);
				};
			let btn = host.querySelector('.proj-chip');
			if (btn)
				btn.onclick = () => {
					showProjectDrawer(pid);
				};
			let clipBtn = host.querySelector('.cts-btn:not(.cts-share)');
			if (clipBtn)
				clipBtn.onclick = () => {
					showChatDrawer();
				};
			let shareBtn = host.querySelector('.cts-share');
			if (shareBtn)
				shareBtn.onclick = () => {
					openSharePopup(shareBtn);
				};
		}
	}

	// Share popup. The click creates the link right away; the popup can copy, open, refresh the snapshot to the
	// latest message (same token) or revoke it.
	let sharePopup = null;
	function closeSharePopup() {
		if (sharePopup) {
			sharePopup.remove();
			sharePopup = null;
		}
		document.removeEventListener('keydown', onSharePopupKey, true);
	}
	function onSharePopupKey(evt) {
		if (evt.key === 'Escape') closeSharePopup();
	}
	function copyText(text) {
		if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
		return new Promise((resolve) => {
			const area = document.createElement('textarea');
			area.value = text;
			area.style.cssText = 'position:fixed;opacity:0';
			document.body.appendChild(area);
			area.select();
			attempt(() => document.execCommand('copy'));
			area.remove();
			resolve();
		});
	}
	async function createShareLink(sid) {
		const res = await fetch('/share/chat', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ session_id: sid }),
		});
		const reply = await res.json().catch(() => ({}));
		if (!res.ok || !reply.ok) throw new Error((reply && reply.error) || phrase('cts.share_fail'));
		return reply;
	}
	async function openSharePopup(trigger, targetSid) {
		const sid = targetSid || openChatId();
		if (!sid) return undefined;
		closeSharePopup();
		const popup = htmlToNode(
			[
				`<div class="cts-share-pop" role="dialog" aria-label="`,
				`${escapeHtml(phrase('cts.share_head'))}"><div class="csp-head"><b>`,
				`${escapeHtml(phrase('cts.share_head'))}</b>`,
				`<button class="csp-x" type="button" aria-label="`,
				`${escapeHtml(phrase('common.close'))}">${ic('x')}</button></div>`,
				`<div class="csp-body">${ic('loader', { cls: 'ic-spin' })}</div></div>`,
			].join(''),
		);
		document.body.appendChild(popup);
		sharePopup = popup;
		// Below the button on desktop; CSS turns it into a bottom sheet on phones.
		try {
			const rect = trigger.getBoundingClientRect();
			popup.style.top = `${Math.round(rect.bottom + 8)}px`;
			popup.style.left = `${Math.round(Math.max(12, Math.min(window.innerWidth - 372, rect.right - 360)))}px`;
		} catch (failure) {}
		popup.querySelector('.csp-x').onclick = closeSharePopup;
		document.addEventListener('keydown', onSharePopupKey, true);
		const bodyEl = popup.querySelector('.csp-body');
		let share;
		try {
			share = await createShareLink(sid);
		} catch (failure) {
			bodyEl.textContent = String(failure.message || failure);
			return;
		}
		if (sharePopup !== popup) return;
		const address = location.origin + share.path;
		bodyEl.innerHTML = [
			`<p class="csp-note">${escapeHtml(phrase('cts.share_note'))}</p>`,
			`<input class="csp-url" type="text" readonly value="${escapeHtml(address)}">`,
			`<div class="csp-acts"><button class="gcard-btn" type="button" data-csp="copy">`,
			`${ic('copy')} ${escapeHtml(phrase('cts.share_copy'))}</button>`,
			`<a class="gcard-btn ghost" href="${escapeHtml(address)}`,
			`" target="_blank" rel="noopener">${ic('external-link')} `,
			`${escapeHtml(phrase('cts.share_open'))}</a></div><div class="csp-acts">`,
			`<button class="gcard-btn ghost" type="button" data-csp="update">${ic('rotate-cw')} `,
			`${escapeHtml(phrase('cts.share_update'))}</button>`,
			`<button class="gcard-btn ghost csp-danger" type="button" data-csp="revoke">`,
			`${escapeHtml(phrase('cts.share_revoke'))}</button></div>`,
			`<a class="csp-manage" href="#" data-csp="manage">`,
			`${escapeHtml(phrase('cts.share_manage'))} →</a>`,
		].join('');
		const urlBox = bodyEl.querySelector('.csp-url');
		urlBox.onclick = () => {
			urlBox.select();
		};
		const copyBtn = bodyEl.querySelector('[data-csp="copy"]');
		function copyNow() {
			copyText(address).then(
				() => {
					copyBtn.innerHTML = `${ic('check')} ${escapeHtml(phrase('cts.share_copied'))}`;
					setTimeout(() => {
						copyBtn.innerHTML = `${ic('copy')} ${escapeHtml(phrase('cts.share_copy'))}`;
					}, 1400);
				},
				() => {},
			);
		}
		copyBtn.onclick = copyNow;
		copyNow(); // copy straight away
		const refreshBtn = bodyEl.querySelector('[data-csp="update"]');
		refreshBtn.onclick = async () => {
			refreshBtn.disabled = true;
			try {
				await createShareLink(sid);
				refreshBtn.innerHTML = `${ic('check')} ${escapeHtml(phrase('cts.share_updated'))}`;
			} catch (failure) {
				refreshBtn.textContent = String(failure.message || failure);
			}
			setTimeout(() => {
				refreshBtn.disabled = false;
				refreshBtn.innerHTML = `${ic('rotate-cw')} ${escapeHtml(phrase('cts.share_update'))}`;
			}, 1600);
		};
		bodyEl.querySelector('[data-csp="revoke"]').onclick = async () => {
			try {
				await fetch('/share/revoke', {
					method: 'POST',
					headers: { 'Content-Type': 'application/json' },
					body: JSON.stringify({ token: share.token }),
				});
			} catch (failure) {}
			closeSharePopup();
		};
		bodyEl.querySelector('[data-csp="manage"]').onclick = (evt) => {
			evt.preventDefault();
			closeSharePopup();
			attempt(() => window.NaotaNav.go('share'));
		};
	}

	// Header buttons of the drawer: class suffix, icon, tooltip key. The pin button is filled in by paintDrawer.
	const DRAWER_HEAD_BUTTONS = [
		['pd-pin', '', ''],
		['pd-ren', 'pencil', 'proj.rename'],
		['pd-x', 'x', 'proj.close'],
	];
	function drawerShellHtml() {
		const headButtons = DRAWER_HEAD_BUTTONS.map(
			([cls]) => `<button class="pd-hbtn ${cls}" type="button"></button>`,
		).join('');
		// Order inside the panel: grip, header, tabs, scope switch (hidden on the Learned tab), body.
		const panelInner = [
			'<div class="pd-grip"></div>',
			`<div class="pd-head"><span class="pd-ico"></span><span class="pd-name"></span>${headButtons}</div>`,
			'<div class="pd-tabs"></div><div class="pd-scope" hidden></div><div class="pd-body"></div>',
		].join('');
		return `<div class="pd-wrap" id="projDrawer"><div class="pd-scrim"></div><div class="pd-panel" role="dialog" aria-modal="true">${panelInner}</div></div>`;
	}
	// Built on first use and kept attached to <body> afterwards.
	function ensureDrawer() {
		if (drawerEl) return drawerEl;
		drawerEl = htmlToNode(drawerShellHtml());
		document.body.appendChild(drawerEl);
		enableDropZone(drawerEl.querySelector('.pd-panel'));
		for (const [cls, icon, tip] of DRAWER_HEAD_BUTTONS) {
			if (!icon) continue;
			const btn = drawerEl.querySelector(`.${cls}`);
			btn.innerHTML = ic(icon);
			btn.title = phrase(tip);
		}
		drawerEl.querySelector('.pd-scrim').onclick = closeDrawer;
		drawerEl.querySelector('.pd-x').onclick = closeDrawer;
		drawerEl.querySelector('.pd-ren').onclick = renameFromDrawer;
		return drawerEl;
	}
	function renameFromDrawer() {
		if (!projectDetail) return;
		retitleProject(projectDetail).then(() => {
			const fresh = findProject(projectDetail.id);
			if (fresh) projectDetail.name = fresh.name;
			paintDrawer();
		});
	}

	// The whole drawer panel accepts dropped files and stops the event, so app.js does not push them into the
	// chat box (data-localdrop marks it too).
	function enableDropZone(panel) {
		if (!panel) return;
		const carriesFiles = (evt) => {
			const types = evt.dataTransfer && evt.dataTransfer.types;
			return !!types && [].indexOf.call(types, 'Files') >= 0;
		};
		panel.addEventListener('dragover', (evt) => {
			if (!carriesFiles(evt)) return;
			evt.preventDefault();
			evt.dataTransfer.dropEffect = 'copy';
			panel.classList.add('tha-file');
		});
		panel.addEventListener('dragleave', (evt) => {
			if (!panel.contains(evt.relatedTarget)) panel.classList.remove('tha-file');
		});
		panel.addEventListener('drop', (evt) => {
			panel.classList.remove('tha-file');
			if (!carriesFiles(evt)) return;
			evt.preventDefault();
			evt.stopPropagation();
			const fileList = evt.dataTransfer.files;
			if (fileList && fileList.length) acceptDroppedFiles(fileList);
		});
	}

	// A drop anywhere on the drawer attaches the files to whatever is open: switch to the upload form and reuse
	// the upload path.
	async function acceptDroppedFiles(incoming) {
		const target = drawerData();
		if (!target || target.dangTai || target.loi) return;
		drawerTab = 'files';
		addFormOpen = true;
		addMode = 'upload';
		paintDrawer();
		const paneEl = drawerEl.querySelector('[data-pane="files"]');
		const dropBtn = paneEl && paneEl.querySelector('.pd-drop');
		if (dropBtn) await uploadAll(incoming, dropBtn);
	}

	// Chat mode: the same drawer shell, listing the files and links of the open chat. Rows the owner attached
	// (manual) have ids; rows Naota spotted in messages do not.
	let chatDocs = null;

	function inChatMode() {
		return drawerMode === 'cuoc';
	}
	function inAssistantMode() {
		return drawerMode === 'agent';
	}
	// Projects and assistants keep GitHub repos; plain chats pick repos in the composer.
	function drawerHasRepos() {
		return drawerMode === 'project' || drawerMode === 'agent';
	}
	function drawerData() {
		return inChatMode() ? chatDocs : inAssistantMode() ? assistantDocs : projectDetail;
	}

	// The three modes expose the same route shapes under different roots.
	function assetBase() {
		if (inAssistantMode())
			return `/agents/${encodeURIComponent((assistantDocs || {}).slug || '')}/assets`;
		return inChatMode()
			? `/sessions/${encodeURIComponent(openChatId() || '')}/assets`
			: `/projects/${encodeURIComponent((projectDetail || {}).id || '')}`;
	}

	// Assistants live in brain files, so writes must say which brain.
	function extraFields() {
		return inAssistantMode() ? { brain: activeBrain() } : {};
	}

	function postAsset(suffix, additions) {
		const payload = extraFields();
		for (const field of Object.keys(additions || {})) {
			payload[field] = additions[field];
		}
		return postForm(assetBase() + suffix, payload);
	}

	// Dictionary key for the current mode; every suffix must exist under cts., ags. and proj.
	function modeKey(suffix) {
		return (inChatMode() ? 'cts.' : inAssistantMode() ? 'ags.' : 'proj.') + suffix;
	}

	async function reloadDrawerData() {
		if (inChatMode()) await loadChatDocs();
		else if (inAssistantMode())
			await loadAssistantDocs((assistantDocs || {}).slug || '', (assistantDocs || {}).name || '');
		else await loadProjectDetail((projectDetail || {}).id || '');
	}

	// Only a project chip shows document counts.
	function refreshChipCounts() {
		if (drawerMode === 'project') fetchProjects();
	}

	// Tabs of the open drawer, each with its count. Files, folders and links share the documents tab. A project
	// has Instructions, Learned (what Naota learnt about it) and Documents; an assistant has Documents and its
	// own Learned (its prompt lives in its editor); a plain chat only Documents.
	function drawerTabs() {
		const data = drawerData() || {};
		const tab = (k, ico, labelKey, n) => ({ k, ico, nhan: phrase(labelKey), n });
		const repoCount = drawerHasRepos() ? (data.repos || []).length : 0;
		const docCount = (data.files || []).length + (data.links || []).length + repoCount;
		const tabDocs = tab('files', 'files', 'proj.tab_docs', docCount);
		if (showsAssistantLessons())
			return [tabDocs, tab('learned', 'brain', 'proj.tab_learned', lessonCount())];
		if (inChatMode() || inAssistantMode()) return [tabDocs];
		const tabLearned = tab('learned', 'brain', 'proj.tab_learned', (data.notes || []).length);
		return [tab('instr', 'scroll-text', 'proj.tab_instr', 0), tabLearned, tabDocs];
	}

	function paintTabBar() {
		const tabs = drawerTabs();
		if (tabs.map((tab) => tab.k).indexOf(drawerTab) < 0) drawerTab = tabs[0].k;
		const hostEl = drawerEl.querySelector('.pd-tabs');
		// Hide a bar with a single tab.
		hostEl.style.display = tabs.length > 1 ? '' : 'none';
		hostEl.innerHTML = tabs
			.map((tab) =>
				[
					`<button class="pd-tab${tab.k === drawerTab ? ' on' : ''}" data-tab="${tab.k}`,
					`" type="button">${ic(tab.ico)} ${escapeHtml(tab.nhan)}`,
					`${tab.n ? ` <span class="pd-tab-n">${tab.n}</span>` : ''}</button>`,
				].join(''),
			)
			.join('');
		for (const btn of hostEl.querySelectorAll('.pd-tab')) {
			btn.onclick = () => {
				selectDrawerTab(btn.dataset.tab);
			};
		}
	}

	async function showChatDrawer(keepPartner) {
		if (!openChatId()) return;
		ensureDrawer();
		if (!keepPartner) partnerContext = null;
		drawerMode = 'cuoc';
		clearPagers(); // fresh pager and search
		showWelcome = false;
		// Close any add form left open last time.
		addFormOpen = false;
		addMode = 'search';
		drawerEl.classList.add('on');
		document.body.classList.add('pd-open');
		chatDocs = { files: [], links: [], dangTai: true };
		paintDrawer();
		await loadChatDocs();
		paintDrawer();
	}

	// Documents attached to the open chat; `loi` marks a failed load so the pane can say so.
	async function loadChatDocs() {
		const sid = openChatId();
		const failed = { files: [], links: [], loi: true };
		const url = `/sessions/${encodeURIComponent(sid)}/assets?brain=${encodeURIComponent(activeBrain())}`;
		const reply = sid ? await getJson(url).catch(() => null) : null;
		chatDocs = reply && reply.ok ? { files: reply.files || [], links: reply.links || [] } : failed;
	}

	function chatFootnote() {
		return `<div class="pd-note">${ic('info')}<span>${escapeHtml(phrase('cts.note'))}</span></div>`;
	}

	// Assistant mode: documents stored in the assistant's own file (server/agent_assets.py), seen in every run
	// of that assistant.
	let assistantDocs = null;

	async function showAssistantDrawer(slug, name, keepPartner) {
		if (!slug || !ensureDrawer()) return;
		if (!keepPartner) partnerContext = null;
		drawerMode = 'agent';
		clearPagers(); // fresh pager and search
		showWelcome = false;
		addFormOpen = false;
		addMode = 'search';
		// No Instructions tab here; start on documents.
		drawerTab = 'files';
		drawerEl.classList.add('on');
		document.body.classList.add('pd-open');
		assistantDocs = { slug: slug, name: name || slug, files: [], links: [], dangTai: true };
		refreshLessonsLater(slug);
		paintDrawer();
		await loadAssistantDocs(slug, name);
		paintDrawer();
	}

	// Documents of one assistant; a failed load keeps the name and marks `loi` so the pane can say so.
	async function loadAssistantDocs(slug, name) {
		const knownName = name || (assistantDocs && assistantDocs.name) || slug;
		const failed = { slug, name: slug ? knownName : name || '', files: [], links: [], loi: true };
		const url = `/agents/${encodeURIComponent(slug)}/assets?brain=${encodeURIComponent(activeBrain())}`;
		const reply = slug ? await getJson(url).catch(() => null) : null;
		assistantDocs =
			reply && reply.ok
				? {
						slug,
						name: reply.name || knownName,
						files: reply.files || [],
						links: reply.links || [],
						repos: reply.repos || [],
					}
				: failed;
	}

	// Footnote saying where the listed documents belong, for chats and assistants.
	function drawerFootnote() {
		// The scope switch already says it.
		if (partnerContext) return '';
		return inChatMode() ? chatFootnote() : inAssistantMode() ? assistantFootnote() : '';
	}

	function assistantFootnote() {
		return `<div class="pd-note">${ic('info')}<span>${escapeHtml(phrase('ags.note'))}</span></div>`;
	}

	// Partners page: one drawer with a switch between the assistant's documents and this chat's.
	let partnerContext = null; // {slug, name} when opened from the Partners page
	const SCOPE_STORAGE_KEY = 'naota_pd_pham_vi';

	const rememberedScope = () =>
		attempt(() => localStorage.getItem(SCOPE_STORAGE_KEY), '') === 'cuoc' ? 'cuoc' : 'agent';

	// Open documents for an assistant on the Partners page. `requested` is "agent", "cuoc" or empty for the
	// last scope used (default: the assistant).
	async function showPartnerDocuments(slug, name, requested) {
		if (!slug) return undefined;
		partnerContext = { slug: slug, name: name || slug };
		drawerTab = 'files'; // start on documents
		if (!assistantLessons || assistantLessons.slug !== slug) assistantLessons = null;
		refreshLessonsLater(slug);
		let scope = requested || rememberedScope();
		if (scope === 'cuoc' && !openChatId()) scope = 'agent'; // no chat yet, nothing to attach to
		// Load the other scope too so the switch shows both counts.
		const repaintSwitch = () => partnerContext && paintScopeSwitch();
		if (scope === 'agent') {
			if (openChatId()) loadChatDocs().then(repaintSwitch);
			else chatDocs = null;
			await showAssistantDrawer(slug, name, true);
		} else {
			loadAssistantDocs(slug, name).then(repaintSwitch);
			await showChatDrawer(true);
		}
	}

	function switchScope(scope) {
		if (!partnerContext || (scope === 'cuoc' ? inChatMode() : inAssistantMode())) return;
		if (scope === 'cuoc' && !openChatId()) return;
		attempt(() => localStorage.setItem(SCOPE_STORAGE_KEY, scope));
		if (scope === 'agent') showAssistantDrawer(partnerContext.slug, partnerContext.name, true);
		else showChatDrawer(true);
	}

	function docCountOf(docs) {
		return docs && !docs.dangTai && !docs.loi
			? (docs.files || []).length + (docs.links || []).length
			: null;
	}

	function paintScopeSwitch() {
		if (!drawerEl) return;
		const hostEl = drawerEl.querySelector('.pd-scope');
		if (!hostEl) return;
		if (!partnerContext || !(inAssistantMode() || inChatMode()) || drawerTab === 'learned') {
			hostEl.hidden = true;
			hostEl.innerHTML = '';
			return;
		}
		hostEl.hidden = false;
		const hasChat = !!openChatId();
		const ownDocs =
			assistantDocs && assistantDocs.slug === partnerContext.slug ? assistantDocs : null;
		const agentHalf = scopeButtonHtml(
			'agent',
			'bot',
			phrase('pds.agent'),
			phrase('pds.agent_sub'),
			docCountOf(ownDocs),
			false,
		);
		const chatSub = hasChat ? phrase('pds.chat_sub') : phrase('pds.chat_none_short');
		const chatCount = hasChat ? docCountOf(chatDocs) : null;
		// With no chat yet the chat half is locked instead of failing on click.
		const chatHalf = scopeButtonHtml(
			'cuoc',
			'message-circle',
			phrase('pds.chat'),
			chatSub,
			chatCount,
			!hasChat,
		);
		const hint = escapeHtml(phrase(inAssistantMode() ? 'pds.hint_agent' : 'pds.hint_chat'));
		hostEl.innerHTML = `<div class="pd-sc-row" role="group">${agentHalf}${chatHalf}</div><div class="pd-sc-hint">${hint}</div>`;
		for (const btn of hostEl.querySelectorAll('.pd-sc'))
			btn.onclick = () => switchScope(btn.dataset.pv);
	}
	// One half of the scope switch: icon, caption with the document count, and a one-line explanation.
	function scopeButtonHtml(scope, iconName, caption, sub, count, disabled) {
		const on = scope === 'agent' ? inAssistantMode() : inChatMode();
		const lock = disabled ? ` disabled title="${escapeHtml(phrase('pds.chat_none'))}"` : '';
		const badge = count != null ? ` <span class="pd-sc-n">${count}</span>` : '';
		const text = `<span class="pd-sc-txt"><b>${escapeHtml(caption)}${badge}</b><small>${escapeHtml(sub)}</small></span>`;
		return `<button type="button" class="pd-sc${on ? ' on' : ''}" data-pv="${scope}"${lock} aria-pressed="${on}"><span class="pd-sc-ico">${ic(iconName)}</span>${text}</button>`;
	}

	async function showProjectDrawer(pid) {
		const id = pid || (projectDetail && projectDetail.id) || '';
		if (!id || !ensureDrawer()) return;
		drawerMode = 'project';
		partnerContext = null; // no scope switch for projects
		clearPagers(); // fresh pager and search
		addFormOpen = false;
		addMode = 'search';
		drawerEl.classList.add('on');
		document.body.classList.add('pd-open');
		projectDetail = {
			id: id,
			name: (findProject(id) || {}).name || '',
			icon: (findProject(id) || {}).icon || '',
			files: [],
			links: [],
			instructions: '',
			dangTai: true,
		};
		paintDrawer();
		await loadProjectDetail(id);
		paintDrawer();
	}

	function closeDrawer() {
		// Save pending typing first.
		flushInstructions();
		if (drawerEl) drawerEl.classList.remove('on');
		document.body.classList.remove('pd-open');
		showWelcome = false;
		partnerContext = null;
	}

	async function loadProjectDetail(id) {
		try {
			const res = await fetch(`/projects/${encodeURIComponent(id)}`);
			const reply = await res.json();
			if (reply && reply.project) {
				projectDetail = reply.project;
				return;
			}
		} catch (failure) {}
		projectDetail = {
			id: id,
			name: (findProject(id) || {}).name || '',
			loi: true,
			files: [],
			links: [],
		};
	}

	// "links" is the old name of the documents tab; a chat drawer has no Instructions tab to fall back on.
	const TAB_ALIASES = { files: 'files', links: 'files', learned: 'learned' };
	function selectDrawerTab(tab) {
		flushInstructions();
		drawerTab = TAB_ALIASES[tab] || (inChatMode() ? 'files' : 'instr');
		addFormOpen = false;
		paintDrawer();
	}

	function paintDrawer() {
		if (!drawerEl) return;
		const chatMode = inChatMode();
		const data = drawerData();
		if (!data) return;
		// Every mode accepts drops.
		drawerEl.querySelector('.pd-panel').setAttribute('data-localdrop', '1');
		drawerEl.querySelector('.pd-ico').innerHTML = chatMode
			? ic('files')
			: inAssistantMode()
				? ic('bot')
				: projectIcon(findProject(data.id) || data);
		// From the Partners page the header always shows the assistant.
		if (partnerContext) drawerEl.querySelector('.pd-ico').innerHTML = ic('bot');
		drawerEl.querySelector('.pd-name').textContent = partnerContext
			? partnerContext.name
			: chatMode
				? phrase('cts.title')
				: data.name || '';
		// Only projects are renamed here.
		drawerEl.querySelector('.pd-ren').style.display = chatMode || inAssistantMode() ? 'none' : '';
		paintTabBar();
		paintScopeSwitch(); // after the tabs: may change drawerTab
		paintChatPinButton();
		const bodyEl = drawerEl.querySelector('.pd-body');
		if (drawerTab === 'learned' && showsAssistantLessons()) {
			bodyEl.innerHTML = lessonsPaneHtml();
			wireLessonsPane();
			return;
		}
		if (data.dangTai) {
			bodyEl.innerHTML = `<div class="pd-empty pg-loading">${escapeHtml(phrase('proj.loading'))}…</div>`;
			return;
		}
		if (data.loi) {
			bodyEl.innerHTML = `<div class="pd-empty">${escapeHtml(phrase(modeKey('err_load')))}</div>`;
			return;
		}
		bodyEl.innerHTML =
			(showWelcome
				? [
						`<div class="pd-onboard">${ic('sparkles')}<span>${escapeHtml(phrase('proj.onboard'))}`,
						`</span><button class="pd-ob-x" type="button">`,
						`${escapeHtml(phrase('proj.onboard_close'))}</button></div>`,
					].join('')
				: '') +
			(drawerTab === 'learned'
				? notesPaneHtml(data)
				: drawerTab === 'instr'
					? instructionsPaneHtml(data)
					: documentsPaneHtml(data));
		const dismissBtn = bodyEl.querySelector('.pd-ob-x');
		if (dismissBtn)
			dismissBtn.onclick = () => {
				showWelcome = false;
				paintDrawer();
			};
		if (drawerTab === 'instr') wireInstructions();
		else if (drawerTab === 'learned') wireNotesPane();
		else wireDocumentsPane();
	}

	// Pin button for the open chat; hidden when there is no saved chat or in assistant mode.
	function paintChatPinButton() {
		const btn = drawerEl.querySelector('.pd-pin');
		const sid = openChatId();
		if (inAssistantMode()) {
			btn.style.display = 'none';
			return;
		}
		const listed = (sid && listCache && listCache.items) || [];
		const chat = listed.find((item) => item.id === sid);
		if (!chat) {
			btn.style.display = 'none';
			return;
		}
		btn.style.display = '';
		btn.innerHTML = ic('pin');
		btn.classList.toggle('on', !!chat.pinned);
		btn.title = phrase('proj.pin_session');
		btn.onclick = () => {
			flipChatPin(chat);
			btn.classList.toggle('on');
		};
	}

	function instructionsPaneHtml(data) {
		const text = data.instructions || '';
		return [
			`<div class="pd-pane"><textarea class="pd-instr" maxlength="`,
			`${INSTRUCTIONS_CHAR_LIMIT}" placeholder="${escapeHtml(phrase('proj.instr_ph'))}">`,
			`${escapeHtml(text)}</textarea><div class="pd-instr-foot"><span class="pd-hint">`,
			`${escapeHtml(phrase('proj.instr_hint'))}</span><span class="pd-save"></span></div>`,
			`<div class="pd-count"></div></div>`,
		].join('');
	}

	function wireInstructions() {
		const ta = drawerEl.querySelector('.pd-instr');
		if (ta === null) return;
		updateCharCount();
		ta.oninput = () => {
			updateCharCount();
			setSaveState('saving');
			clearTimeout(instructionsTimer);
			instructionsTimer = setTimeout(() => saveInstructions(ta.value), 800);
		};
		ta.onblur = flushInstructions;
	}

	function updateCharCount() {
		const ta = drawerEl && drawerEl.querySelector('.pd-instr');
		const boxEl = drawerEl && drawerEl.querySelector('.pd-count');
		if (!ta || !boxEl) return;
		const length = ta.value.length;
		const full = length >= INSTRUCTIONS_CHAR_LIMIT;
		boxEl.className = `pd-count${full ? ' day' : ''}`;
		boxEl.textContent = full ? phrase('proj.instr_full') : `${length}/${INSTRUCTIONS_CHAR_LIMIT}`;
	}

	// Send a pending debounced save now.
	function flushInstructions() {
		if (!instructionsTimer) return;
		clearTimeout(instructionsTimer);
		instructionsTimer = null;
		const ta = drawerEl && drawerEl.querySelector('.pd-instr');
		if (ta) saveInstructions(ta.value);
	}

	function setSaveState(deco) {
		const badge = drawerEl && drawerEl.querySelector('.pd-save');
		if (!badge) return;
		badge.className = `pd-save ${deco}`;
		badge.textContent =
			deco === 'saved'
				? phrase('proj.instr_saved')
				: deco === 'err'
					? phrase('proj.instr_err')
					: `${phrase('proj.instr_saving')}…`;
	}

	async function saveInstructions(text) {
		instructionsTimer = null;
		if (!projectDetail) return;
		const res = await postForm(`/projects/${encodeURIComponent(projectDetail.id)}/update`, {
			instructions: text,
		});
		if (res && res.ok) {
			projectDetail.instructions = text;
			setSaveState('saved');
			// The chip reads has_instructions from the project list.
			fetchProjects();
		} else setSaveState('err');
	}

	// Long drawer lists: 20 rows a page, a search box from SEARCH_BOX_THRESHOLD rows, accent-insensitive
	// matching.
	const ROWS_PER_PAGE = 20;
	const SEARCH_BOX_THRESHOLD = 10;
	let pagerState = {};
	function pagerFor(key) {
		return pagerState[key] || (pagerState[key] = { page: 0, q: '', kind: '' });
	}
	function clearPagers() {
		pagerState = {};
	}

	// Clamp a page index and return its row range.
	function pageWindow(count, page, perPage) {
		perPage = perPage || ROWS_PER_PAGE;
		const pageCount = Math.max(1, Math.ceil(count / perPage));
		const idx = Math.min(Math.max(0, page || 0), pageCount - 1);
		return {
			page: idx,
			pages: pageCount,
			from: idx * perPage,
			to: Math.min(count, (idx + 1) * perPage),
		};
	}
	function plainText(raw) {
		const lower = String(raw == null ? '' : raw).toLowerCase();
		// Strip combining accents where normalize() exists.
		const folded = attempt(() => lower.normalize('NFD').replace(/[̀-ͯ]/g, ''), lower);
		return folded.replace(/\u0111/g, 'd');
	}
	// True when every word of the query is found.
	function textMatches(query, pieces) {
		const terms = plainText(query).trim().split(/\s+/).filter(Boolean);
		if (!terms.length) return true;
		const haystack = plainText((pieces || []).join(' '));
		return terms.every((word) => haystack.indexOf(word) >= 0);
	}

	function pagerButtonsHtml(span) {
		if (span.pages <= 1) return '';
		return [
			`<div class="pd-pager"><button class="pd-pg" type="button" data-step="-1" title="`,
			`${escapeHtml(phrase('proj.page_prev'))}" aria-label="`,
			`${escapeHtml(phrase('proj.page_prev'))}"${span.page > 0 ? '' : ' disabled'}>`,
			`${ic('chevron-left')}</button><span class="pd-pg-n">`,
			`${escapeHtml(phrase('proj.page_of', { page: span.page + 1, pages: span.pages }))}`,
			`</span><button class="pd-pg" type="button" data-step="1" title="`,
			`${escapeHtml(phrase('proj.page_next'))}" aria-label="`,
			`${escapeHtml(phrase('proj.page_next'))}"`,
			`${span.page < span.pages - 1 ? '' : ' disabled'}>${ic('chevron-right')}</button></div>`,
		].join('');
	}
	function searchBoxVisible(key, count) {
		return count >= SEARCH_BOX_THRESHOLD || !!pagerFor(key).q;
	}
	function searchBoxHtml(key, count, hint) {
		return [
			`<label class="pd-find"${searchBoxVisible(key, count) ? '' : ' hidden'}>`,
			`${ic('search')}<input class="pd-find-in" type="search" enterkeyhint="search" value="`,
			`${escapeHtml(pagerFor(key).q)}" placeholder="${escapeHtml(hint)}" aria-label="`,
			`${escapeHtml(hint)}"></label>`,
		].join('');
	}
	// Search box and add button above a list.
	function toolbarHtml(search, addBtn) {
		return `<div class="pd-ltools">${search}${addBtn}</div>`;
	}
	function toggleSearchBox(paneEl, key, count) {
		const boxEl = paneEl && paneEl.querySelector('.pd-find');
		if (boxEl) boxEl.hidden = !searchBoxVisible(key, count);
	}
	function wirePager(paneEl, key, repaint) {
		const searchInput = paneEl.querySelector('.pd-find-in');
		if (searchInput)
			searchInput.oninput = () => {
				const view = pagerFor(key);
				view.q = searchInput.value;
				view.page = 0;
				repaint();
			};
		for (const btn of paneEl.querySelectorAll('.pd-pg')) {
			btn.onclick = () => {
				pagerFor(key).page += Number(btn.dataset.step) || 0;
				repaint();
				const bodyEl = drawerEl && drawerEl.querySelector('.pd-body');
				if (bodyEl) bodyEl.scrollTop = 0;
			};
		}
	}
	function emptySearchHtml() {
		return `<div class="pd-empty">${escapeHtml(phrase('proj.find_none'))}</div>`;
	}

	// Text edit dialog (text-edit-dialog.js), falling back to prompt().
	function openTextEditor(opts) {
		const textEditor = window.NaotaTextEdit;
		if (textEditor && textEditor.open) return textEditor.open(opts);
		const text = prompt(opts.title, opts.value || '');
		if (text === null || text === undefined) return Promise.resolve(false);
		return Promise.resolve(opts.save(text.trim(), opts.kind || '')).then((message) => {
			if (message) alert(message);
			return !message;
		});
	}
	function failureText(keyBase, res) {
		return phrase(keyBase) + (res && res.error ? `: ${res.error}` : '');
	}

	// Learned notes of a project: kind, text and source. Owner notes come first.
	const LEARNED_KINDS = ['fact', 'decision', 'term'];
	// Full keys so the i18n test can find them.
	const LEARNED_KIND_LABELS = {
		fact: 'proj.kind_fact',
		decision: 'proj.kind_decision',
		term: 'proj.kind_term',
	};
	const NOTE_CHAR_LIMIT = 300;
	const DESCRIPTION_CHAR_LIMIT = 200; // PROJECT_ASSET_NOTE_MAX and DESCRIPTION_MAX on the server

	function kindOptions() {
		return LEARNED_KINDS.map((kind) => ({ value: kind, label: phrase(LEARNED_KIND_LABELS[kind]) }));
	}
	function kindOfNote(note) {
		return LEARNED_KINDS.indexOf(note.kind) >= 0 ? note.kind : 'fact';
	}
	function notesInOrder(data) {
		return ((data || {}).notes || []).slice().sort((left, right) => {
			if ((left.source === 'owner') !== (right.source === 'owner'))
				return left.source === 'owner' ? -1 : 1;
			return (right.created_at || 0) - (left.created_at || 0);
		});
	}

	// One learned row (project note or assistant lesson).
	function learnedItemHtml(id, textMarkup, metaMarkup, editLabel, removeLabel) {
		return [
			`<div class="pd-nrow" data-id="${escapeHtml(id)}"><span class="pd-nbody" title="`,
			`${escapeHtml(editLabel)}"><span class="pd-ntext">${textMarkup}</span>`,
			`<span class="pd-nmeta">${metaMarkup}</span></span>`,
			`<button class="pd-row-act pd-nedit" type="button" title="${escapeHtml(editLabel)}`,
			`" aria-label="${escapeHtml(editLabel)}">${ic('pencil')}</button>`,
			`<button class="pd-row-act pd-go pd-ndel" type="button" title="`,
			`${escapeHtml(removeLabel)}" aria-label="${escapeHtml(removeLabel)}">${ic('x')}</button></div>`,
		].join('');
	}

	// Kind filter chips, only when at least two kinds are present.
	function kindFilterHtml(list) {
		const view = pagerFor('learned');
		const tally = {};
		for (const note of list) {
			let kind = kindOfNote(note);
			tally[kind] = (tally[kind] || 0) + 1;
		}
		const present = LEARNED_KINDS.filter((kind) => tally[kind]);
		if (present.length < 2 && !view.kind) return '';
		const chipFor = (kind, caption, count) => {
			const on = (view.kind || '') === kind;
			return [
				`<button class="pd-chip${on ? ' on' : ''}${kind ? ` k-${kind}` : ''}`,
				`" type="button" data-kind="${kind}" aria-pressed="${on}">${escapeHtml(caption)} `,
				`<span class="pd-chip-n">${count}</span></button>`,
			].join('');
		};
		return [
			`<div class="pd-chips" role="group">`,
			`${chipFor('', phrase('proj.kind_all'), list.length)}`,
			`${present.map((kind) => chipFor(kind, phrase(LEARNED_KIND_LABELS[kind]), tally[kind])).join('')}</div>`,
		].join('');
	}

	function projectNotesHtml(data) {
		const list = notesInOrder(data);
		if (!list.length)
			return `<div class="pd-empty">${escapeHtml(phrase('proj.learned_empty'))}</div>`;
		const view = pagerFor('learned');
		if (view.kind && !list.some((note) => kindOfNote(note) === view.kind)) view.kind = '';
		const visible = list.filter(
			(note) => (!view.kind || kindOfNote(note) === view.kind) && textMatches(view.q, [note.text]),
		);
		const span = pageWindow(visible.length, view.page);
		view.page = span.page;
		return (
			kindFilterHtml(list) +
			(visible.length
				? visible
						.slice(span.from, span.to)
						.map((note) => {
							const kind = kindOfNote(note);
							return learnedItemHtml(
								note.id,
								escapeHtml(note.text),
								[
									`<span class="pd-ntag k-${kind}">${escapeHtml(phrase(LEARNED_KIND_LABELS[kind]))}`,
									`</span><span class="pd-nsrc${note.source === 'owner' ? ' own' : ''}">`,
									`${escapeHtml(phrase(note.source === 'owner' ? 'proj.src_owner' : 'proj.src_naota'))}</span>`,
								].join(''),
								phrase('proj.note_edit'),
								phrase('proj.note_remove'),
							);
						})
						.join('')
				: emptySearchHtml()) +
			pagerButtonsHtml(span)
		);
	}

	function notesPaneHtml(data) {
		const infoKit = window.NaotaInfo;
		const about = escapeHtml(phrase('proj.learned_info'));
		return [
			`<div class="pd-pane" data-pane="learned"><div class="pd-learn-head">`,
			`<span class="pd-hint">${escapeHtml(phrase('proj.learned_hint'))}</span>`,
			`${infoKit ? infoKit.btn(phrase('info.more')) : ''}</div>`,
			`${infoKit ? infoKit.body(about) : `<div class="pd-note">${ic('info')}<span>${about}</span></div>`}`,
			`${toolbarHtml(
				searchBoxHtml('learned', (data.notes || []).length, phrase('proj.find_notes')),
				`<button class="pd-add pd-nadd" type="button">${ic('plus')} ${escapeHtml(phrase('proj.note_add'))}</button>`,
			)}`,
			`<div class="pd-list">${projectNotesHtml(data)}</div>`,
			`<div class="pd-fmsg pd-nmsg" role="status" hidden></div></div>`,
		].join('');
	}

	function showLearnedMessage(text) {
		const boxEl = drawerEl && drawerEl.querySelector('.pd-nmsg');
		if (!boxEl) return;
		boxEl.hidden = !text;
		boxEl.className = `pd-fmsg pd-nmsg${text ? ' loi' : ''}`;
		boxEl.textContent = text || '';
	}

	// Redraw the list, its tools and tab counts without touching the search box.
	function repaintLearned() {
		const paneEl = drawerEl && drawerEl.querySelector('[data-pane="learned"]');
		const boxEl = paneEl && paneEl.querySelector('.pd-list');
		if (!boxEl) {
			paintDrawer();
			return;
		}
		if (showsAssistantLessons()) {
			const lessons = lessonsOnScreen();
			if (!lessons || lessons.loi) {
				paintDrawer();
				return;
			}
			boxEl.innerHTML = lessonRowsHtml(lessons);
			toggleSearchBox(paneEl, 'learned', lessons.lessons.length);
			wireLessonRows(paneEl);
		} else {
			if (!projectDetail) {
				paintDrawer();
				return;
			}
			boxEl.innerHTML = projectNotesHtml(projectDetail);
			toggleSearchBox(paneEl, 'learned', (projectDetail.notes || []).length);
			bindNoteRows(paneEl);
		}
		wirePager(boxEl, 'learned', repaintLearned);
		paintTabCounts();
	}

	async function reloadProjectNotes() {
		await loadProjectDetail((projectDetail || {}).id || '');
		repaintLearned();
	}

	function bindNoteRows(paneEl) {
		const list = (projectDetail || {}).notes || [];
		for (const rowEl of paneEl.querySelectorAll('.pd-nrow')) {
			let note = list.filter((other) => other.id === rowEl.dataset.id)[0];
			if (!note) continue;
			rowEl.querySelector('.pd-nbody').onclick = () => {
				reviseProjectNote(note);
			};
			rowEl.querySelector('.pd-nedit').onclick = () => {
				reviseProjectNote(note);
			};
			rowEl.querySelector('.pd-ndel').onclick = () => {
				deleteProjectNote(note);
			};
		}
		for (const btn of paneEl.querySelectorAll('.pd-chip')) {
			btn.onclick = () => {
				const view = pagerFor('learned');
				view.kind = btn.dataset.kind || '';
				view.page = 0;
				repaintLearned();
			};
		}
	}

	function wireNotesPane() {
		const paneEl = drawerEl.querySelector('[data-pane="learned"]');
		if (!paneEl) return;
		bindNoteRows(paneEl);
		wirePager(paneEl, 'learned', repaintLearned);
		paneEl.querySelector('.pd-nadd').onclick = () => {
			createProjectNote();
		};
	}

	function notesEndpoint(tail) {
		return `/projects/${encodeURIComponent((projectDetail || {}).id || '')}/notes${tail || ''}`;
	}

	// After adding a note or a lesson: back to page one with the search cleared, so the new row is in view.
	function showFirstLearnedPage() {
		const view = pagerFor('learned');
		view.page = 0;
		view.q = '';
		const input = drawerEl && drawerEl.querySelector('[data-pane="learned"] .pd-find-in');
		if (input) input.value = '';
		showLearnedMessage('');
	}

	async function createProjectNote() {
		const view = pagerFor('learned');
		const done = await openTextEditor({
			title: phrase('proj.note_add'),
			value: '',
			max: NOTE_CHAR_LIMIT,
			placeholder: phrase('proj.note_ph'),
			kinds: kindOptions(),
			kind: view.kind || 'fact',
			kindLabel: phrase('proj.note_kind'),
			saveLabel: phrase('proj.add'),
			save: async (text, kind) => {
				const res = await postForm(notesEndpoint(''), { text: text, kind: kind || 'fact' });
				return res && res.ok ? '' : failureText('proj.err_note', res);
			},
		});
		if (!done) return;
		showFirstLearnedPage();
		await reloadProjectNotes();
	}

	async function reviseProjectNote(note) {
		const done = await openTextEditor({
			title: phrase('proj.note_edit'),
			value: note.text || '',
			max: NOTE_CHAR_LIMIT,
			placeholder: phrase('proj.note_ph'),
			kinds: kindOptions(),
			kind: kindOfNote(note),
			kindLabel: phrase('proj.note_kind'),
			save: async (text, kind) => {
				const payload = { text: text };
				if (kind && kind !== kindOfNote(note)) payload.kind = kind;
				const res = await postForm(
					notesEndpoint(`/${encodeURIComponent(note.id)}/update`),
					payload,
				);
				return res && res.ok ? '' : failureText('proj.err_note', res);
			},
		});
		if (!done) return;
		showLearnedMessage('');
		await reloadProjectNotes();
	}

	async function deleteProjectNote(note) {
		if (!confirm(phrase('proj.confirm_remove_note'))) return;
		await postForm(notesEndpoint(`/${encodeURIComponent(note.id)}/delete`), {});
		await reloadProjectNotes();
	}

	// Lessons an assistant learnt (server/agent_learned.py), editable like project notes.
	let assistantLessons = null;
	let lessonsLoading = null; // one request per assistant at a time
	const LESSON_CHAR_LIMIT = 300;
	// "customers": lessons taught from the inbox
	const LESSON_SCOPE_KEYS = {
		all: 'ags.where_all',
		dm: 'ags.where_dm',
		team: 'ags.where_team',
		customers: 'ags.where_customers',
	};
	const LESSON_SOURCE_KEYS = {
		owner: 'ags.src_owner',
		learnt: 'ags.src_learnt',
		legacy: 'ags.src_legacy',
	};

	// Assistant drawer, or a chat opened from the Partners page.
	function showsAssistantLessons() {
		return inAssistantMode() || (inChatMode() && !!partnerContext);
	}
	function lessonsSlug() {
		return inAssistantMode()
			? (assistantDocs || {}).slug || ''
			: partnerContext
				? partnerContext.slug
				: '';
	}
	function lessonsOnScreen() {
		return assistantLessons && assistantLessons.slug === lessonsSlug() ? assistantLessons : null;
	}
	function lessonCount() {
		const lessons = lessonsOnScreen();
		return lessons && !lessons.loi ? lessons.lessons.length : 0;
	}

	function fetchLessons(slug) {
		if (lessonsLoading && lessonsLoading.slug === slug) return lessonsLoading.p;
		const url = `/agents/${encodeURIComponent(slug)}/learned?brain=${encodeURIComponent(activeBrain())}`;
		const pending = getJson(url)
			.catch(() => null)
			.then((reply) => {
				assistantLessons =
					reply && reply.ok
						? { slug, lessons: reply.lessons || [], memory: reply.memory || null }
						: { slug, lessons: [], loi: true };
				if (lessonsLoading && lessonsLoading.p === pending) lessonsLoading = null;
			});
		lessonsLoading = { slug: slug, p: pending };
		return pending;
	}

	// Load lessons, then refresh the tab count or the open list.
	function refreshLessonsLater(slug) {
		if (slug)
			fetchLessons(slug).then(() => {
				if (!drawerEl || lessonsSlug() !== slug || !showsAssistantLessons()) return;
				if (drawerTab === 'learned') paintDrawer();
				else paintTabCounts();
			});
	}

	// One lesson: its text, who taught it, and where it applies (old file lines have no scope).
	function lessonRowHtml(lesson) {
		const source = phrase(LESSON_SOURCE_KEYS[lesson.source] || 'ags.src_learnt');
		const scope = phrase(LESSON_SCOPE_KEYS[lesson.where] || 'ags.where_all');
		const tags = [
			`<span class="pd-nsrc${lesson.source === 'owner' ? ' own' : ''}">${escapeHtml(source)}</span>`,
			lesson.source === 'legacy' ? '' : `<span class="pd-nsrc">${escapeHtml(scope)}</span>`,
		].join('');
		const editLabel = phrase('ags.lesson_edit');
		return learnedItemHtml(
			lesson.id,
			escapeHtml(lesson.text),
			tags,
			editLabel,
			phrase('ags.lesson_remove'),
		);
	}
	function lessonRowsHtml(lessons) {
		if (!lessons.lessons.length)
			return `<div class="pd-empty">${escapeHtml(phrase('ags.learned_empty'))}</div>`;
		const view = pagerFor('learned');
		const visible = lessons.lessons.filter((lesson) => textMatches(view.q, [lesson.text]));
		const span = pageWindow(visible.length, view.page);
		view.page = span.page;
		if (!visible.length) return emptySearchHtml();
		return visible.slice(span.from, span.to).map(lessonRowHtml).join('') + pagerButtonsHtml(span);
	}

	function lessonsPaneHtml() {
		const lessons = lessonsOnScreen();
		if (!lessons)
			return `<div class="pd-empty pg-loading">${escapeHtml(phrase('proj.loading'))}…</div>`;
		if (lessons.loi) return `<div class="pd-empty">${escapeHtml(phrase('ags.err_learned'))}</div>`;
		const infoKit = window.NaotaInfo;
		const about = escapeHtml(phrase('ags.learned_info'));
		return [
			`<div class="pd-pane" data-pane="learned"><div class="pd-learn-head">`,
			`<span class="pd-hint">${escapeHtml(phrase('ags.learned_hint'))}</span>`,
			`${infoKit ? infoKit.btn(phrase('info.more')) : ''}</div>`,
			`${infoKit ? infoKit.body(about) : `<div class="pd-note">${ic('info')}<span>${about}</span></div>`}`,
			`${window.NaotaMemStrip ? window.NaotaMemStrip(lessons.memory) : ''}`,
			`${toolbarHtml(
				searchBoxHtml('learned', lessons.lessons.length, phrase('proj.find_notes')),
				`<button class="pd-add pd-nadd" type="button">${ic('plus')} ${escapeHtml(phrase('ags.lesson_add'))}</button>`,
			)}`,
			`<div class="pd-list">${lessonRowsHtml(lessons)}</div>`,
			`<div class="pd-fmsg pd-nmsg" role="status" hidden></div></div>`,
		].join('');
	}

	function wireLessonRows(paneEl) {
		const lessons = lessonsOnScreen();
		if (!lessons) return;
		for (const rowEl of paneEl.querySelectorAll('.pd-nrow')) {
			const lesson = lessons.lessons.find((other) => other.id === rowEl.dataset.id);
			if (!lesson) continue;
			// The text itself opens the editor too.
			const edit = () => reviseLesson(lesson);
			rowEl.querySelector('.pd-nbody').onclick = edit;
			rowEl.querySelector('.pd-nedit').onclick = edit;
			rowEl.querySelector('.pd-ndel').onclick = () => deleteLesson(lesson);
		}
	}

	function wireLessonsPane() {
		const paneEl = drawerEl.querySelector('[data-pane="learned"]');
		if (!paneEl) return;
		wireLessonRows(paneEl);
		wirePager(paneEl, 'learned', repaintLearned);
		paneEl.querySelector('.pd-nadd').onclick = () => {
			createLesson();
		};
	}

	function lessonsEndpoint(tail) {
		return `/agents/${encodeURIComponent(lessonsSlug())}/learned${tail || ''}`;
	}
	// Every lesson write names the brain: an assistant is a file in one brain, not a database row.
	const lessonPost = (tail, fields) =>
		postForm(lessonsEndpoint(tail), Object.assign({}, fields, { brain: activeBrain() }));
	const lessonPath = (lesson, verb) => `/${encodeURIComponent(lesson.id)}/${verb}`;
	function showLessonError(res) {
		showLearnedMessage(failureText('ags.err_lesson', res));
	}

	async function reloadLessons() {
		await fetchLessons(lessonsSlug());
		repaintLearned();
	}

	async function createLesson() {
		const done = await openTextEditor({
			title: phrase('ags.lesson_add'),
			value: '',
			max: LESSON_CHAR_LIMIT,
			placeholder: phrase('ags.lesson_ph'),
			saveLabel: phrase('proj.add'),
			save: async (text) => {
				const res = await lessonPost('', { text });
				return res && res.ok ? '' : failureText('ags.err_lesson', res);
			},
		});
		if (!done) return;
		showFirstLearnedPage();
		await reloadLessons();
	}

	async function reviseLesson(lesson) {
		const done = await openTextEditor({
			title: phrase('ags.lesson_edit'),
			value: lesson.text || '',
			max: LESSON_CHAR_LIMIT,
			placeholder: phrase('ags.lesson_ph'),
			save: async (text) => {
				const res = await lessonPost(lessonPath(lesson, 'update'), { text });
				return res && res.ok ? '' : failureText('ags.err_lesson', res);
			},
		});
		if (!done) return;
		showLearnedMessage('');
		await reloadLessons();
	}

	async function deleteLesson(lesson) {
		if (!confirm(phrase('ags.confirm_remove_lesson'))) return;
		const res = await lessonPost(lessonPath(lesson, 'delete'), {});
		if (!res || !res.ok) {
			showLessonError(res);
			return;
		}
		await reloadLessons();
	}

	// Edit the one-line description of a file or link (projects and assistants only).
	async function describeAsset(asset, isFile) {
		const done = await openTextEditor({
			title: phrase('proj.desc_edit'),
			value: asset.description || '',
			max: DESCRIPTION_CHAR_LIMIT,
			placeholder: phrase('proj.desc_ph'),
			hint: asset.label || asset.name || asset.url || asset.path || '',
			allowEmpty: true,
			save: async (text) => {
				const res = await postAsset('/describe', {
					kind: isFile ? 'file' : 'link',
					ref: isFile ? asset.path : asset.url,
					description: text,
				});
				return res && res.ok ? '' : failureText('proj.err_desc', res);
			},
		});
		if (!done) return;
		await reloadDrawerData();
		repaintDocuments();
	}

	// Documents tab. Returns an icon name.
	function fileIconName(fileName) {
		const ext = (String(fileName).split('.').pop() || '').toLowerCase();
		if (['png', 'jpg', 'jpeg', 'gif', 'webp', 'svg', 'bmp'].indexOf(ext) >= 0) return 'image';
		if (['md', 'txt', 'csv', 'json', 'yaml', 'yml', 'log'].indexOf(ext) >= 0) return 'file-text';
		return 'file';
	}

	// A stored path ending in "/" (or a chat row with dir) is a folder.
	function isFolderEntry(file) {
		return !!(file && (file.dir || /\/$/.test(String(file.path || ''))));
	}
	function asFolderPath(raw) {
		return `${String(raw == null ? '' : raw).replace(/\/+$/, '')}/`;
	}

	// Copy button with the brain path (or the URL for a link).
	function copyButtonHtml(spec) {
		if (!spec.sao) return '';
		const label = spec.saoTitle || phrase('common.copy_path');
		return [
			`<button class="pd-row-act pd-sao" type="button" data-sao="${escapeHtml(spec.sao)}`,
			`" title="${escapeHtml(`${label}: ${spec.sao}`)}">${ic('copy')}</button>`,
		].join('');
	}

	// Opening part of a row body: files open on click (a button); links stay a span because their subtitle is
	// already an anchor.
	function rowBodyOpen(spec, title) {
		return spec.moDuoc
			? `<button class="pd-row-body mo-duoc" type="button" title="${escapeHtml(title)}">`
			: '<span class="pd-row-body">';
	}
	const rowBodyClose = (spec) => (spec.moDuoc ? '</button>' : '</span>');
	const rowSubHtml = (spec) =>
		`<span class="pd-row-sub">${spec.subHtml || escapeHtml(spec.sub || '')}</span>`;
	const rowIconHtml = (spec) => `<span class="pd-row-ico">${ic(spec.icon)}</span>`;
	const rowActButton = (cls, title, icon) =>
		`<button class="pd-row-act ${cls}" type="button" title="${escapeHtml(title)}">${ic(icon)}</button>`;

	// A file or link row of the drawer.
	function assetRowHtml(spec) {
		if (spec.tuDong) return autoRowHtml(spec);
		const kind = spec.kind === 'link' ? 'link' : 'file';
		const body = [
			rowBodyOpen(spec, spec.moTitle || phrase('proj.open_file')),
			`<span class="pd-row-name">${escapeHtml(spec.ten)}</span>`,
			rowSubHtml(spec),
			spec.desc ? `<span class="pd-row-desc">${escapeHtml(spec.desc)}</span>` : '',
			rowBodyClose(spec),
		].join('');
		const actions = [
			copyButtonHtml(spec),
			spec.descEditable
				? rowActButton(`pd-desc${spec.desc ? ' on' : ''}`, phrase('proj.desc_edit'), 'pencil')
				: '',
			rowActButton(
				`pd-ghim${spec.pinned ? ' on' : ''}`,
				spec.pinned ? phrase('proj.pin_off') : spec.ghimTitle,
				'pin',
			),
			rowActButton('pd-go', phrase(modeKey('remove')), 'x'),
			// Delete-from-brain exists for files only.
			spec.xoaDuoc ? rowActButton('pd-xoa', phrase('proj.delete_file'), 'trash-2') : '',
		].join('');
		const head = `<div class="pd-row${spec.mat ? ' mat' : ''}" data-id="${escapeHtml(spec.id)}" data-kind="${kind}">`;
		return `${head}${rowIconHtml(spec)}${body}${actions}</div>`;
	}
	// A row Naota spotted by itself: it has no id, so there is no pin or remove button, only open and copy.
	function autoRowHtml(spec) {
		const body = [
			rowBodyOpen(spec, phrase('proj.open_file')),
			`<span class="pd-row-name">${spec.tenHtml || escapeHtml(spec.ten)}</span>`,
			rowSubHtml(spec),
			rowBodyClose(spec),
		].join('');
		const head = `<div class="pd-row${spec.mat ? ' mat' : ''}" data-path="${escapeHtml(spec.duong || '')}">`;
		return `${head}${rowIconHtml(spec)}${body}${copyButtonHtml(spec)}</div>`;
	}

	// Open a file: pinned editor, then the popup editor, then the Files page.
	function openDocument(file) {
		if (isFolderEntry(file)) {
			openFolderEntry(file);
			return;
		}
		const title =
			file.name ||
			String(file.path || '')
				.split('/')
				.pop();
		closeDrawer(); // the editor opens behind the drawer
		const hasNoteEditor = typeof window.NaotaOpenNoteAt === 'function';
		if (hasNoteEditor && attempt(() => window.NaotaOpenNoteAt(file.path, title), false)) return;
		if (typeof window.NaotaEditFile === 'function') {
			window.NaotaEditFile(file.path);
			return;
		}
		if (typeof window.NaotaOpenFiles === 'function') window.NaotaOpenFiles(file.path);
	}

	// Folders open on the Files page, which wants a path relative to the brain root.
	async function openFolderEntry(file) {
		let pathText = String(file.brain_path || file.path || '');
		closeDrawer();
		if (!file.brain_path) {
			try {
				const reply = await (
					await fetch(`/files/list?brain=${encodeURIComponent(activeBrain())}`)
				).json();
				const home = reply && reply.home ? `${String(reply.home).replace(/\/+$/, '')}/` : '';
				if (home && pathText.indexOf(home) === 0) pathText = pathText.slice(home.length);
			} catch (failure) {}
		}
		if (typeof window.NaotaOpenFiles === 'function') window.NaotaOpenFiles(asFolderPath(pathText));
	}

	function linkTagHtml(link) {
		return [
			`<a href="${escapeHtml(link.url)}" target="_blank" rel="noopener noreferrer">`,
			`${escapeHtml(link.url)}</a>`,
		].join('');
	}

	// One list for files, folders and links: pinned first, then the rest, then what Naota spotted (chats only).
	function documentListHtml(data) {
		const fileList = data.files || [],
			linkList = data.links || [];
		const chatMode = inChatMode();
		// Descriptions only matter where they reach the prompt.
		const descOk = !chatMode; // a project or an assistant
		const manual = (entry) => !chatMode || entry.manual;
		const fileRow = (file) => {
			// A moved file stays listed in chat mode, dimmed.
			const present = !chatMode || file.exists !== false;
			const isDir = isFolderEntry(file);
			return assetRowHtml({
				id: file.id,
				kind: 'file',
				ten: file.label || file.name || file.path,
				sub: present
					? chatMode
						? file.brain_path || file.path
						: file.path
					: phrase('cts.file_gone'),
				sao: file.brain_path || file.path,
				// Folders get no delete button.
				icon: isDir ? 'folder' : file.image ? 'image' : fileIconName(file.name || file.path),
				pinned: !!file.pinned,
				ghimTitle: phrase(isDir ? 'proj.pin_on_dir' : 'proj.pin_on'),
				moTitle: isDir ? phrase('proj.open_dir') : '',
				desc: file.description || '',
				descEditable: descOk,
				moDuoc: present,
				xoaDuoc: present && !isDir,
				mat: !present,
			});
		};
		const linkRow = (link) =>
			assetRowHtml({
				id: link.id,
				kind: 'link',
				ten: link.label || link.url,
				icon: 'link',
				pinned: !!link.pinned,
				ghimTitle: phrase('proj.pin_link_on'),
				subHtml: linkTagHtml(link),
				desc: link.description || '',
				descEditable: descOk,
				sao: link.url,
				saoTitle: phrase('common.copy_link'),
			});
		const autoFileRow = (file) =>
			assetRowHtml({
				tuDong: true,
				duong: file.path,
				ten: file.label || file.name,
				sub: file.exists ? file.brain_path : phrase('cts.file_gone'),
				sao: file.brain_path || file.path,
				icon: file.image ? 'image' : fileIconName(file.name),
				moDuoc: !!file.exists,
				mat: !file.exists,
			});
		const autoLinkRow = (link) =>
			assetRowHtml({
				tuDong: true,
				icon: 'link',
				tenHtml: linkTagHtml(link),
				sub: link.vai === 'user' ? phrase('cts.from_you') : phrase('cts.from_naota'),
				sao: link.url,
				saoTitle: phrase('common.copy_link'),
			});
		const view = pagerFor('files');
		const repoHtml = repoListHtml(data);
		if (!fileList.length && !linkList.length)
			return (
				repoHtml || `<div class="pd-empty">${escapeHtml(phrase(modeKey('files_empty')))}</div>`
			);
		// Flatten every row with its group, so search and paging cut one list and a page repeats its group title.
		const fileWords = (file) => [
			file.label,
			file.name,
			file.path,
			file.brain_path,
			file.description,
		];
		const linkWords = (link) => [link.label, link.url, link.description];
		const rows = fileList
			.filter(manual)
			.map((file) => ({
				id: file.id,
				pinned: !!file.pinned,
				words: fileWords(file),
				html: () => fileRow(file),
			}))
			.concat(
				linkList.filter(manual).map((link) => ({
					id: link.id,
					pinned: !!link.pinned,
					words: linkWords(link),
					html: () => linkRow(link),
				})),
			);
		const pinnedRows = rows.filter((entry) => entry.pinned);
		const regular = rows.filter((entry) => !entry.pinned);
		const otherGroup =
			pinnedRows.length || chatMode
				? phrase(chatMode ? 'cts.added_group' : 'proj.other_group')
				: '';
		const all = pinnedRows
			.map((entry) => {
				entry.group = phrase('proj.pinned_group');
				return entry;
			})
			.concat(
				regular.map((entry) => {
					entry.group = otherGroup;
					return entry;
				}),
			)
			.concat(
				fileList
					.filter((file) => !manual(file))
					.map((file) => ({
						group: phrase('cts.auto_group'),
						words: fileWords(file),
						html: () => autoFileRow(file),
					})),
			)
			.concat(
				linkList
					.filter((link) => !manual(link))
					.map((link) => ({
						group: phrase('cts.auto_group'),
						words: linkWords(link),
						html: () => autoLinkRow(link),
					})),
			);
		const visible = all.filter((entry) => textMatches(view.q, entry.words));
		visibleDocIds = visible.map((entry) => entry.id || '');
		const span = pageWindow(visible.length, view.page);
		view.page = span.page;
		if (!visible.length) return repoHtml || emptySearchHtml();
		let markup = '',
			currentGroup = null;
		for (const entry of visible.slice(span.from, span.to)) {
			if (entry.group !== currentGroup) {
				currentGroup = entry.group;
				if (currentGroup) markup += groupTitleHtml(currentGroup);
			}
			markup += entry.html();
		}
		return (span.page === 0 ? repoHtml : '') + markup + pagerButtonsHtml(span);
	}

	// Ids of the visible document rows in order, used by flashRow.
	let visibleDocIds = [];
	function documentTotal(data) {
		data = data || {};
		return (data.files || []).length + (data.links || []).length;
	}

	function groupTitleHtml(caption) {
		return `<div class="pd-group">${escapeHtml(caption)}</div>`;
	}

	// GitHub repos of a project or an assistant (team-github.js picker, saved to assetBase() + "/repos").
	function githubMark() {
		const gh = window.NaotaGithubRepos;
		return gh && gh.logo ? gh.logo : ic('git-branch');
	}
	function repoIds(data) {
		return ((data || {}).repos || []).map((repo) => repo.full_name).filter(Boolean);
	}

	function repoListHtml(data) {
		// Search filters repos too.
		const query = pagerFor('files').q;
		const matching = (drawerHasRepos() ? repoIds(data) : []).filter((repo) =>
			textMatches(query, [repo]),
		);
		if (!matching.length) return '';
		return (
			groupTitleHtml(phrase('proj.repos_group')) +
			matching
				.map((repo) => {
					const pieces = String(repo).split('/');
					return [
						`<div class="pd-row pd-repo-row" data-kind="repo" data-repo="${escapeHtml(repo)}">`,
						`<span class="pd-row-ico">${githubMark()}</span><span class="pd-row-body">`,
						`<span class="pd-row-name">${escapeHtml(pieces[1] || repo)}</span>`,
						`<span class="pd-row-sub">${escapeHtml(pieces[0])}</span></span>`,
						`<button class="pd-row-act pd-go pd-repo-x" type="button" title="`,
						`${escapeHtml(phrase(modeKey('repo_remove')))}">${ic('x')}</button></div>`,
					].join('');
				})
				.join('')
		);
	}

	// Save the repo list; returns the server answer.
	async function storeRepos(repoList) {
		const res = await postAsset('/repos', { repos: (repoList || []).join(',') });
		// Treat both a network error and a missing ok as a failure.
		if (!res || !res.ok) return { ok: false, error: (res && res.error) || '' };
		const data = drawerData();
		if (data) data.repos = res.repos || [];
		return res;
	}

	function wireRepoRows(paneEl) {
		for (const btn of paneEl.querySelectorAll('.pd-repo-x')) {
			btn.onclick = async () => {
				const rowEl = btn.closest('.pd-repo-row');
				const repo = rowEl && rowEl.dataset.repo;
				if (!repo) return;
				btn.disabled = true;
				const res = await storeRepos(repoIds(drawerData()).filter((other) => other !== repo));
				if (!res || !res.ok) {
					btn.disabled = false;
					alert(phrase('proj.err_repo') + (res && res.error ? `: ${res.error}` : ''));
					return;
				}
				// redraw so the picker unticks the repo
				paintDrawer();
			};
		}
	}

	async function mountRepoPicker(paneEl) {
		const boxEl = paneEl.querySelector('.pd-repo-box');
		if (!boxEl) return;
		// team-github.js is loaded lazily with the "teams" group.
		if (!window.NaotaTeamGithub && window.NaotaNapCham) {
			boxEl.innerHTML = `<div class="pd-empty pg-loading">${escapeHtml(phrase('proj.loading'))}…</div>`;
			await Promise.resolve()
				.then(() => window.NaotaNapCham.cho('teams'))
				.catch(() => {});
		}
		if (!boxEl.isConnected) return;
		if (!window.NaotaTeamGithub) {
			boxEl.innerHTML = `<div class="pd-empty">${escapeHtml(phrase('proj.err_repo'))}</div>`;
			return;
		}
		window.NaotaTeamGithub.panel(boxEl, {
			brain: activeBrain,
			current: () => repoIds(drawerData()),
			save: storeRepos,
			// only the list, keep the picker
			changed: () => {
				repaintDocuments();
			},
			close: () => {
				addFormOpen = false;
				paintDrawer();
			},
			connections: () => {
				const viaNav = () => (window.Alpine.store('nav').go('mcp'), true);
				if (!attempt(viaNav, false)) location.hash = '#p=mcp';
			},
		});
	}

	// Chat mode with nothing attached has no pin buttons to explain.
	function hasPinnableRows(data) {
		if (!inChatMode()) return true;
		return ((data || {}).files || []).some((file) => file.manual);
	}

	function documentsPaneHtml(data) {
		// The list has its own box so adding redraws only the list, not the add form.
		return [
			`<div class="pd-pane" data-pane="files">`,
			`${toolbarHtml(
				searchBoxHtml('files', documentTotal(data), phrase('proj.find_docs')),
				`<button class="pd-add" type="button">${ic('plus')} ${escapeHtml(phrase('proj.add_doc'))}</button>`,
			)}`,
			`${addFormOpen ? addFormHtml() : ''}<div class="pd-list">${documentListHtml(data)}`,
			`</div>`,
			`${
				hasPinnableRows(data)
					? `<div class="pd-note">${ic('info')}<span>${escapeHtml(phrase(modeKey('pin_note')))}</span></div>`
					: ''
			}`,
			`${drawerFootnote()}</div>`,
		].join('');
	}

	// Redraw the list and tab counts, keeping the add form.
	function repaintDocuments() {
		const data = drawerData();
		if (!drawerEl || !data) return;
		const paneEl = drawerEl.querySelector('[data-pane="files"]');
		const boxEl = paneEl && paneEl.querySelector('.pd-list');
		if (!boxEl) {
			paintDrawer();
			return;
		}
		boxEl.innerHTML = documentListHtml(data);
		toggleSearchBox(paneEl, 'files', documentTotal(data));
		wireDocumentRows(paneEl);
		wirePager(boxEl, 'files', repaintDocuments);
		paintTabCounts();
	}

	function paintTabCounts() {
		const counts = drawerTabs().map((tab) => tab.n || '');
		drawerEl.querySelectorAll('.pd-tab').forEach((btn, pos) => {
			const badge = btn.querySelector('.pd-tab-n');
			if (!counts[pos]) {
				if (badge) badge.remove();
				return;
			}
			if (badge) {
				badge.textContent = String(counts[pos]);
				return;
			}
			btn.insertAdjacentHTML('beforeend', ` <span class="pd-tab-n">${counts[pos]}</span>`);
		});
	}

	// Hook up every row; used after each redraw.
	function wireDocumentRows(paneEl) {
		const data = drawerData() || {};
		wireRepoRows(paneEl);
		paneEl.querySelectorAll('.pd-row').forEach((rowEl) => {
			if (rowEl.dataset.kind === 'repo') return; // handled by wireRepoRows
			const isFile = rowEl.dataset.kind !== 'link';
			// Copy button first: auto rows return early below.
			const copyBtn = rowEl.querySelector('.pd-sao');
			if (copyBtn) {
				copyBtn.onclick = (evt) => {
					evt.stopPropagation();
					if (window.NaotaCopy) window.NaotaCopy(copyBtn.dataset.sao, copyBtn);
				};
			}
			// Auto rows only open.
			if (!rowEl.dataset.id) {
				const autoOpen = rowEl.querySelector('.pd-row-body.mo-duoc');
				if (autoOpen)
					autoOpen.onclick = () => {
						openDocument({ path: rowEl.dataset.path });
					};
				return;
			}
			const pool = isFile ? data.files || [] : data.links || [];
			const asset = pool.filter((asset) => asset.id === rowEl.dataset.id)[0];
			if (!asset) return;
			const openBtn = rowEl.querySelector('.pd-row-body.mo-duoc');
			if (openBtn)
				openBtn.onclick = () => {
					openDocument(asset);
				};
			const descBtn = rowEl.querySelector('.pd-desc');
			if (descBtn)
				descBtn.onclick = () => {
					describeAsset(asset, isFile);
				};
			rowEl.querySelector('.pd-ghim').onclick = () => {
				isFile ? toggleFilePin(asset) : toggleLinkPin(asset);
			};
			rowEl.querySelector('.pd-go').onclick = () => {
				isFile ? detachFile(asset) : detachLink(asset);
			};
			const wipeBtn = rowEl.querySelector('.pd-xoa');
			if (wipeBtn)
				wipeBtn.onclick = () => {
					deleteFileForever(asset);
				};
		});
	}

	const upNoteHtml = (text) =>
		`<div class="pd-note pd-up-note">${ic('info')}<span>${escapeHtml(text)}</span></div>`;
	const inputHtml = (cls, placeholderKey) =>
		`<input class="pd-in ${cls}" placeholder="${escapeHtml(phrase(placeholderKey))}">`;
	// Body of each add mode: brain search, upload, link, GitHub repo.
	const ADD_MODE_BODIES = {
		search: () =>
			inputHtml('pd-fsearch', 'proj.search_ph') +
			`<div class="pd-results"><div class="pd-empty">${escapeHtml(phrase('proj.search_hint'))}</div></div>`,
		link: () => {
			const buttons = `<button class="pd-ok" type="button">${escapeHtml(phrase('proj.add'))}</button><button class="pd-huy" type="button">${escapeHtml(phrase('proj.cancel'))}</button>`;
			return [
				inputHtml('pd-lurl', 'proj.link_url_ph'),
				inputHtml('pd-llabel', 'proj.link_label_ph'),
				'<div class="pd-fmsg" role="status" hidden></div>',
				`<div class="pd-frow">${buttons}</div>`,
				upNoteHtml(phrase('proj.link_note')),
			].join('');
		},
		upload: () =>
			`<input type="file" class="pd-file" multiple hidden><button class="pd-drop" type="button">${ic('upload-cloud')} ${escapeHtml(phrase('proj.dropzone'))}</button>${upNoteHtml(phrase('proj.upload_dest'))}`,
		repo: () => `<div class="pd-repo-box"></div>${upNoteHtml(phrase(modeKey('repo_note')))}`,
	};
	// The add form: a row of mode buttons (a fourth, GitHub, where the drawer keeps repos) and the body of the
	// picked mode. An unknown mode, or repo where repos do not apply, shows the upload body.
	function addFormHtml() {
		const withRepos = drawerHasRepos();
		const modeButton = (mode, iconHtml, labelKey) =>
			`<button class="pd-mode${addMode === mode ? ' on' : ''}" data-mode="${mode}" type="button">${iconHtml} ${escapeHtml(phrase(labelKey))}</button>`;
		const buttons = [
			modeButton('search', ic('search'), 'proj.mode_search'),
			modeButton('upload', ic('upload-cloud'), 'proj.mode_upload'),
			modeButton('link', ic('link'), 'proj.mode_link'),
			withRepos ? modeButton('repo', githubMark(), 'proj.mode_repo') : '',
		].join('');
		const usable = (addMode !== 'repo' || withRepos) && ADD_MODE_BODIES[addMode];
		const body = (usable || ADD_MODE_BODIES.upload)();
		return `<div class="pd-form"><div class="pd-modes${withRepos ? ' four' : ''}">${buttons}</div>${body}</div>`;
	}

	function wireDocumentsPane() {
		const paneEl = drawerEl.querySelector('[data-pane="files"]');
		if (!paneEl) return;
		paneEl.querySelector('.pd-add').onclick = () => {
			addFormOpen = !addFormOpen;
			paintDrawer();
		};
		wireDocumentRows(paneEl);
		wirePager(paneEl, 'files', repaintDocuments);
		for (const btn of paneEl.querySelectorAll('.pd-mode')) {
			btn.onclick = () => {
				addMode = btn.dataset.mode;
				paintDrawer();
			};
		}
		if (addFormOpen && addMode === 'repo' && drawerHasRepos()) mountRepoPicker(paneEl);
		wireLinkForm(paneEl);
		const searchInput = paneEl.querySelector('.pd-fsearch');
		if (searchInput) {
			searchInput.focus();
			let delay = null;
			searchInput.oninput = () => {
				clearTimeout(delay);
				const query = searchInput.value.trim();
				delay = setTimeout(() => findFiles(query, paneEl), 280);
			};
		}
		const dropBtn = paneEl.querySelector('.pd-drop');
		const input = paneEl.querySelector('.pd-file');
		if (dropBtn && input) {
			// Drops are handled by the panel; this button only opens the picker.
			dropBtn.onclick = () => {
				input.click();
			};
			input.onchange = () => {
				if (input.files && input.files.length) uploadAll(input.files, dropBtn);
				input.value = ''; // allow picking the same file again
			};
		}
	}

	// One brain search result; its Add / Remove button is filled in by paintResultButtons.
	function searchResultHtml(item) {
		// Folders use the trailing slash spelling the server stores.
		const isDir = item.type === 'dir';
		const pathText = isDir ? asFolderPath(item.path) : item.path;
		const icon = ic(isDir ? 'folder' : fileIconName(item.name));
		const name = escapeHtml(item.name);
		const text = `<span class="pd-res-n"><b>${name}</b><i>${escapeHtml(pathText)}</i></span>`;
		return `<div class="pd-res" data-path="${escapeHtml(pathText)}" data-name="${name}"><span class="pd-res-ico">${icon}</span>${text}<button class="pd-res-add" type="button"></button></div>`;
	}
	async function findFiles(query, paneEl) {
		const boxEl = paneEl.querySelector('.pd-results');
		if (!boxEl) return;
		if (!query) {
			boxEl.innerHTML = `<div class="pd-empty">${escapeHtml(phrase('proj.search_hint'))}</div>`;
			return;
		}
		boxEl.innerHTML = `<div class="pd-empty">${escapeHtml(phrase('proj.searching'))}…</div>`;
		// Search by name; folders can be attached too, so they come back as well.
		const brainArg = encodeURIComponent(activeBrain());
		const url = `/files/search?brain=${brainArg}&mode=name&include_dirs=true&limit=20&q=${encodeURIComponent(query)}`;
		const reply = await getJson(url).catch(() => null);
		const rows = (reply && reply.items) || [];
		if (!rows.length) {
			boxEl.innerHTML = `<div class="pd-empty">${escapeHtml(phrase('proj.search_none'))}</div>`;
			return;
		}
		boxEl.innerHTML = rows.map(searchResultHtml).join('');
		paintResultButtons();
	}

	// Each search result offers Add or Remove, read from the loaded data.
	function paintResultButtons() {
		const data = drawerData();
		const boxEl = drawerEl && drawerEl.querySelector('.pd-results');
		if (!boxEl || !data) return;
		const byPath = {};
		// Only attached files can be matched.
		for (const file of data.files || []) {
			if (file.id) byPath[file.path] = file;
		}
		for (const resultRow of boxEl.querySelectorAll('.pd-res')) {
			let btn = resultRow.querySelector('.pd-res-add');
			if (!btn) continue;
			let file = byPath[resultRow.dataset.path];
			btn.disabled = false;
			btn.classList.toggle('go', !!file);
			btn.textContent = file ? phrase('proj.remove_short') : phrase('proj.add');
			btn.title = file ? phrase('proj.remove') : '';
			const { path: rowPath, name: rowName } = resultRow.dataset;
			btn.onclick = () => (file ? detachFromResults(file, btn) : attachFile(rowPath, rowName, btn));
		}
	}

	async function attachFile(pathText, name, button) {
		if (button) button.disabled = true;
		const res = await postAsset('/files', { path: pathText, name: name || '' });
		if (!res || !res.ok) {
			alert(`${phrase('proj.err_add_file')}: ${(res && res.error) || ''}`);
			if (button) button.disabled = false;
			return;
		}
		await afterDocumentChange(true);
	}
	// After a file or link change: reload the data, update chip counts and redraw only the list (a full redraw
	// would rebuild the search form and lose what was typed), then the result buttons when asked.
	async function afterDocumentChange(withResults) {
		await reloadDrawerData();
		refreshChipCounts();
		repaintDocuments();
		if (withResults) paintResultButtons();
	}

	// Remove from the results list without asking; the button flips back right away.
	async function detachFromResults(file, button) {
		if (button) button.disabled = true;
		await postAsset(detachPath(file), {});
		await afterDocumentChange(true);
	}
	const detachPath = (file) => `/files/${encodeURIComponent(file.id)}/delete`;

	// Upload into the brain's sources folder (the server resolves it), not attachments, which are cleaned up
	// over time.
	async function uploadAll(incoming, dropBtn) {
		const list = [].slice.call(incoming);
		if (!list.length) return;
		const before = dropBtn.innerHTML;
		dropBtn.disabled = true;
		const failures = [];
		for (let pos = 0; pos < list.length; pos++) {
			// show progress as n/total
			dropBtn.innerHTML = `${ic('loader')} ${escapeHtml(phrase('proj.uploading'))}… ${pos + 1}/${list.length}`;
			const problem = await uploadOne(list[pos]);
			if (problem) failures.push(`${list[pos].name}: ${problem}`);
		}
		dropBtn.disabled = false;
		dropBtn.innerHTML = before;
		// Report only the files that failed.
		if (failures.length) alert(`${phrase('proj.err_upload')}:\n${failures.join('\n')}`);
	}

	// Upload one file; returns an error string or "".
	async function uploadOne(upload) {
		let uploaded = null;
		try {
			const form = new FormData();
			form.append('file', upload);
			form.append('brain', activeBrain());
			form.append('folder', 'sources');
			uploaded = await (await fetch('/files/upload', { method: 'POST', body: form })).json();
		} catch (failure) {}
		if (!uploaded || !uploaded.ok) return (uploaded && uploaded.error) || '?';
		await attachFile(uploaded.path, uploaded.name, null);
		return '';
	}

	async function toggleFilePin(file) {
		await postAsset(pinUrl('files', file.id), { pinned: flag(!file.pinned) });
		await reloadDrawerData();
		repaintDocuments();
	}

	// Delete the file from the brain, then detach it.
	async function deleteFileForever(file) {
		const label = file.name || file.path;
		if (!confirm(phrase('proj.confirm_delete_file', { ten: label }))) return;
		const res = await postForm('/files/delete', { brain: activeBrain(), path: file.path });
		if (!res || !res.ok) {
			alert(`${phrase('proj.err_delete_file')}: ${(res && res.error) || ''}`);
			return;
		}
		// Then drop the row that would point at nothing.
		await postAsset(detachPath(file), {});
		await afterDocumentChange(false);
	}

	// Detach from this project, chat or assistant; the file stays in the brain, and the question says so.
	async function detachFile(file) {
		const question = phrase(modeKey('confirm_remove_file'), {
			ten: file.label || file.name || file.path,
		});
		if (!confirm(question)) return;
		await postAsset(detachPath(file), {});
		await afterDocumentChange(false);
	}

	function wireLinkForm(paneEl) {
		const urlBox = paneEl.querySelector('.pd-lurl');
		if (!urlBox) return;
		urlBox.focus();
		const labelInput = paneEl.querySelector('.pd-llabel');
		const submit = () => {
			attachLink(urlBox.value, labelInput.value);
		};
		paneEl.querySelector('.pd-ok').onclick = submit;
		paneEl.querySelector('.pd-huy').onclick = () => {
			addFormOpen = false;
			paintDrawer();
		};
		for (const field of [urlBox, labelInput]) {
			field.onkeydown = (evt) => {
				if (evt.key === 'Enter') {
					evt.preventDefault();
					submit();
				}
			};
			field.oninput = () => showLinkFormMessage('');
		}
	}

	// Status line inside the link form.
	function showLinkFormMessage(text, isError) {
		const line = drawerEl && drawerEl.querySelector('[data-pane="files"] .pd-fmsg');
		if (!line) return;
		line.textContent = text || '';
		line.hidden = !text;
		line.classList.toggle('loi', !!isError);
	}

	// Add https:// to a bare domain; leave other schemes for the server to reject.
	function withScheme(raw) {
		if (/^[a-z][a-z0-9+.-]*:/i.test(raw) && !/^[^\/:]+\.[^\/:]+:\d/.test(raw)) return raw;
		return /^[^\s\/]+\.[^\s\/]+/.test(raw) ? `https://${raw.replace(/^\/+/, '')}` : raw;
	}

	function flashRow(id) {
		let rowEl = drawerEl && drawerEl.querySelector(`[data-pane="files"] .pd-row[data-id="${id}"]`);
		if (!rowEl && id) {
			// Clear the search and turn to the row's page if needed.
			const view = pagerFor('files');
			if (visibleDocIds.indexOf(id) < 0 && view.q) {
				view.q = '';
				const input = drawerEl.querySelector('[data-pane="files"] .pd-find-in');
				if (input) input.value = '';
				repaintDocuments();
			}
			const index = visibleDocIds.indexOf(id);
			if (index < 0) return;
			view.page = Math.floor(index / ROWS_PER_PAGE);
			repaintDocuments();
			rowEl = drawerEl.querySelector(`[data-pane="files"] .pd-row[data-id="${id}"]`);
		}
		if (!rowEl) return;
		rowEl.classList.remove('nhay');
		void rowEl.offsetWidth; // restart the animation
		rowEl.classList.add('nhay');
		if (rowEl.scrollIntoView) rowEl.scrollIntoView({ block: 'nearest' });
	}

	// A field of the add-link form in the documents pane (null while the pane is not drawn).
	function linkFormField(selector) {
		const paneEl = drawerEl && drawerEl.querySelector('[data-pane="files"]');
		return paneEl && paneEl.querySelector(selector);
	}
	async function attachLink(rawUrl, caption) {
		const address = withScheme((rawUrl || '').trim());
		const urlInput = linkFormField('.pd-lurl');
		if (!address) {
			showLinkFormMessage(phrase('proj.link_need_url'), true);
			if (urlInput) urlInput.focus();
			return;
		}
		// A link already in the list: say so and light its row instead of asking the server again.
		const listed = (drawerData() || {}).links || [];
		const existing = listed.find((link) => link.manual !== false && link.url === address);
		if (existing) {
			showLinkFormMessage(phrase('proj.link_dup', { ten: existing.label || existing.url }), false);
			flashRow(existing.id);
			return;
		}
		const res = await postAsset('/links', { url: address, label: (caption || '').trim() });
		if (!res || !res.ok) {
			showLinkFormMessage(`${phrase('proj.err_add_link')}: ${(res && res.error) || ''}`, true);
			return;
		}
		await reloadDrawerData();
		refreshChipCounts();
		// Keep the form open for the next link.
		repaintDocuments();
		const freshUrl = linkFormField('.pd-lurl');
		const labelInput = linkFormField('.pd-llabel');
		if (freshUrl) {
			freshUrl.value = '';
			freshUrl.focus();
		}
		if (labelInput) labelInput.value = '';
		showLinkFormMessage(phrase('proj.link_added'), false);
		if (res.id) flashRow(res.id);
	}

	async function toggleLinkPin(link) {
		await postAsset(pinUrl('links', link.id), { pinned: flag(!link.pinned) });
		await reloadDrawerData();
		repaintDocuments();
	}

	async function detachLink(link) {
		if (!confirm(phrase(modeKey('confirm_remove_link'), { ten: link.label || link.url }))) return;
		await postAsset(`/links/${encodeURIComponent(link.id)}/delete`, {});
		await reloadDrawerData();
		refreshChipCounts();
		repaintDocuments();
	}

	// Shared popover for the project picker and the icon grid.
	let popoverEl = null;
	function dismissPopover() {
		if (popoverEl && popoverEl.parentNode) popoverEl.parentNode.removeChild(popoverEl);
		popoverEl = null;
	}
	function placePopover(anchorEl) {
		document.body.appendChild(popoverEl);
		const rect = anchorEl.getBoundingClientRect();
		const width = popoverEl.offsetWidth,
			height = popoverEl.offsetHeight;
		popoverEl.style.left = `${Math.max(8, Math.min(rect.left, window.innerWidth - width - 8))}px`;
		let y = rect.bottom + 4;
		if (y + height > window.innerHeight - 8) y = Math.max(8, rect.top - height - 4);
		popoverEl.style.top = `${y}px`;
	}
	// One popover row: icon, label, pin marker (kept visible, outside the actions), unread dot for project
	// rows, right-hand count, then the slot for the action buttons.
	function popoverRowHtml(item) {
		const iconSvg = item.icon ? projectIconSvg(item.icon) : '';
		const projectAttr = item.projectId
			? ` data-unread-project="${escapeHtml(item.projectId)}"`
			: '';
		const parts = [
			iconSvg && `<span class="cs-menu-ico">${iconSvg}</span>`,
			`<span class="cs-menu-lbl${item.wrap ? ' nhieu-dong' : ''}">${escapeHtml(item.label)}</span>`,
			item.pinIcon && `<span class="cs-menu-pin">${ic(item.pinIcon)}</span>`,
			item.projectId && unreadDotHtml(item.unread),
			item.right && `<span class="cs-menu-right">${escapeHtml(item.right)}</span>`,
		];
		return `<div class="cs-menu-row${item.on ? ' on' : ''}"${projectAttr}><button class="cs-menu-main" type="button">${parts.filter(Boolean).join('')}</button><span class="cs-menu-acts"></span></div>`;
	}
	// A small action button on a row; it closes the popover unless the action asks to keep it open (giuMo).
	function popoverActionButton(action) {
		const btn = htmlToNode(
			`<button class="cs-menu-act" type="button" title="${escapeHtml(action.title)}">${ic(action.icon)}</button>`,
		);
		btn.onclick = (ev) => {
			ev.stopPropagation();
			if (!action.giuMo) dismissPopover();
			action.run();
		};
		return btn;
	}
	const SEPARATOR = { sep: true };
	function showPopover(anchorEl, entries) {
		dismissPopover();
		popoverEl = document.createElement('div');
		popoverEl.className = 'cs-menu';
		for (const item of entries) {
			if (item.sep) {
				popoverEl.appendChild(htmlToNode('<div class="cs-menu-sep"></div>'));
				continue;
			}
			const rowEl = htmlToNode(popoverRowHtml(item));
			rowEl.querySelector('.cs-menu-main').onclick = () => {
				dismissPopover();
				item.run();
			};
			const actsEl = rowEl.querySelector('.cs-menu-acts');
			for (const action of item.acts || []) actsEl.appendChild(popoverActionButton(action));
			popoverEl.appendChild(rowEl);
		}
		placePopover(anchorEl);
	}

	// Icons come from the bundled Lucide set; the database stores the icon name.
	const allIconNames = () =>
		attempt(() => window.Icons && window.Icons.names && window.Icons.names(), null) || [];
	// Inline svg for a stored icon name; empty for an unknown name so callers can fall back.
	function projectIconSvg(stored) {
		const iconName = String(stored || '').trim();
		if (!iconName || !attempt(() => window.Icons && window.Icons.has(iconName), false)) return '';
		return ic(iconName, { title: iconName });
	}
	function showIconPicker(anchorEl, selected, choose) {
		dismissPopover();
		popoverEl = document.createElement('div');
		popoverEl.className = 'cs-menu cs-ico';
		const headEl = htmlToNode(
			[
				`<div class="cs-ico-head"><input class="cs-ico-in" placeholder="`,
				`${escapeHtml(window.t('sess.icon_ph'))}"><button class="cs-ico-clear" type="button">`,
				`${escapeHtml(window.t('sess.icon_clear'))}</button></div>`,
			].join(''),
		);
		const gridEl = htmlToNode('<div class="cs-ico-grid"></div>');
		const every = allIconNames();

		function paintGrid(filter) {
			const query = String(filter || '')
				.trim()
				.toLowerCase();
			const names = query ? every.filter((iconName) => iconName.indexOf(query) !== -1) : every;
			gridEl.innerHTML = '';
			if (!names.length) {
				gridEl.appendChild(
					htmlToNode(
						`<div class="cs-ico-empty">${escapeHtml(window.t('sess.icon_none', { q: query }))}</div>`,
					),
				);
				return;
			}
			for (const iconName of names) {
				let btn = htmlToNode(
					[
						`<button class="cs-ico-b${iconName === selected ? ' on' : ''}" type="button" title="`,
						`${escapeHtml(iconName)}">${ic(iconName)}</button>`,
					].join(''),
				);
				btn.onclick = () => {
					dismissPopover();
					choose(iconName);
				};
				gridEl.appendChild(btn);
			}
		}

		headEl.querySelector('.cs-ico-in').oninput = (ev) => {
			paintGrid(ev.currentTarget.value);
		};
		headEl.querySelector('.cs-ico-clear').onclick = () => {
			dismissPopover();
			choose('');
		};
		popoverEl.appendChild(headEl);
		popoverEl.appendChild(gridEl);
		paintGrid('');
		placePopover(anchorEl);
		attempt(() => headEl.querySelector('.cs-ico-in').focus());
	}

	// Close on outside press, in the capture phase so the row underneath does not open.
	document.addEventListener(
		'mousedown',
		(evt) => {
			if (popoverEl && !popoverEl.contains(evt.target)) dismissPopover();
		},
		true,
	);
	document.addEventListener('keydown', (evt) => {
		if (evt.key === 'Escape') dismissPopover();
	});

	// The list grows by HISTORY_STEP rows as the end scrolls into view; reset when the brain changes.
	const HISTORY_STEP = 20;
	let shownCount = HISTORY_STEP;
	let listedBrain = null;
	// Last /sessions answer, prefetched at startup so the list paints immediately.
	let listCache = null;
	// Archived view toggle and the archived total from /sessions.
	let showingArchived = false,
		archivedTotal = 0;

	async function requestHistory() {
		const brainId = activeBrain(),
			projectId = filterProject(),
			archived = showingArchived;
		// One row more than shown tells whether the list goes on.
		const params = [`brain=${encodeURIComponent(brainId)}`, `limit=${shownCount + 1}`];
		if (projectId) params.push(`project=${encodeURIComponent(projectId)}`);
		const tail = `${channelParams()}${archived ? '&archived=1' : ''}&unread_first=1`;
		const res = await fetch(`/sessions?${params.join('&')}${tail}`);
		const payload = await res.json();
		archivedTotal = Number(payload.archived_count) || 0;
		// The channel is part of the cache key.
		listCache = {
			brain: brainId,
			project: projectId,
			kenh: channelFilter,
			arch: archived,
			items: payload.sessions || [],
		};
		return listCache;
	}

	// Mount the history column. options.kenh: only that channel; options.chiHoiThoai: no tab row (Partners
	// page); options.onNew: custom "new chat"; options.trangTri: row decorator.
	function attachColumn(target, options) {
		if (!target) return;
		const settings = options || {};
		columnEl = target;
		shownCount = HISTORY_STEP;
		showingArchived = false;
		listedBrain = activeBrain();
		channelFilter = settings.kenh || '';
		newChatHandler = typeof settings.onNew === 'function' ? settings.onNew : null;
		rowDecorator = typeof settings.trangTri === 'function' ? settings.trangTri : null;
		const compact = !!settings.chiHoiThoai;
		// Counts belong to the column that loaded them; clear them until this one answers.
		if (projectsFor !== channelFilter) {
			looseUnread = 0;
			for (const proj of projectList) {
				proj.unread_count = 0;
				proj.session_count = null;
			}
		}
		columnEl.classList.toggle('cside-gon', compact);
		columnEl.innerHTML = compact
			? chatPaneHtml(true, 'on')
			: sideTabsHtml() + chatPaneHtml(false, '');
		historyList = columnEl.querySelector('.cside-list');
		enableHoverPrefetch(historyList);
		attachArchivedFooter();
		searchBox = columnEl.querySelector('.cside-search');
		projectBar = columnEl.querySelector('.cside-proj');
		treePane = compact ? null : columnEl.querySelector('[data-pane="files"]');
		wireSearchAndNew();
		if (compact) {
			if (projectBar) {
				drawProjectBar();
				fetchProjects();
			}
			reloadHistory();
			return;
		}
		for (const btn of columnEl.querySelectorAll('.cside-tab')) {
			btn.onclick = () => {
				switchSideTab(btn.dataset.tab);
			};
		}
		if (projectBar) {
			drawProjectBar(); // paint from localStorage right away
			fetchProjects();
		}
		reloadHistory(); // first load skips the refresh delay
		switchSideTab(storedSideTab());
	}

	// Chat pane: "new chat" button, optional project bar, search box, list. The compact (one channel) column
	// searches only that channel, so it has its own placeholder.
	function chatPaneHtml(compact, extraClass) {
		const phKey = compact ? 'sess.search_ph_kenh' : 'sess.search_ph';
		const projectSlot = usesProjects() ? '<div class="cside-proj"></div>' : '';
		const newLabel = escapeHtml(window.t('sess.new_chat'));
		const search = `<input class="cside-search"${searchInputAttributes()} data-i18n-ph="${phKey}" placeholder="${escapeHtml(window.t(phKey))}">`;
		return `<div class="cside-pane${extraClass ? ` ${extraClass}` : ''}" data-pane="chat"><button class="cside-new" type="button" data-i18n="sess.new_chat">${newLabel}</button>${projectSlot}${search}<div class="cside-list"></div></div>${compact ? '' : '<div class="cside-pane" data-pane="files"></div>'}`;
	}
	// Tab row of the full column; the icons match the rail.
	function sideTabsHtml() {
		const tab = (key, icon, labelKey) =>
			`<button class="cside-tab" data-tab="${key}" type="button">${ic(icon)} <span data-i18n="${labelKey}">${escapeHtml(window.t(labelKey))}</span></button>`;
		return `<div class="cside-tabs">${tab('chat', 'message-circle', 'sess.tab_chat')}${tab('files', 'folder-tree', 'sess.tab_files')}</div>`;
	}

	// Keep password managers from autofilling the chat search box.
	function searchInputAttributes() {
		return ` type="search" name="naota-chat-q" autocomplete="off" spellcheck="false" data-lpignore="true" data-1p-ignore="true" data-bwignore="true" data-form-type="other"`;
	}

	// True when the browser filled the field itself. Either pseudo-class may be unknown (and throw) in a
	// given browser, so each is tried on its own.
	function wasAutofilled(field) {
		return [':autofill', ':-webkit-autofill'].some((selector) =>
			attempt(() => field.matches(selector), false),
		);
	}

	function wireSearchAndNew() {
		const newBtn = columnEl.querySelector('.cside-new');
		if (newBtn)
			newBtn.onclick = () => {
				if (newChatHandler) {
					newChatHandler();
					return;
				}
				if (window.NaotaSessions) window.NaotaSessions.new();
				hideDrawerOnPhone();
			};
		if (!searchBox) return;
		searchBox.oninput = searchBox.onchange = () => {
			// Clear text the browser autofilled.
			if (searchBox.value && wasAutofilled(searchBox)) searchBox.value = '';
			clearTimeout(searchDelay);
			const query = searchBox.value.trim();
			searchDelay = setTimeout(() => (query ? searchChats(query) : reloadHistory()), 280);
		};
	}

	// Switch side tab. The Folders tab borrows the main Vault panel node and gives it back when leaving.
	function switchSideTab(tab) {
		if (!columnEl || !columnEl.querySelector('.cside-tab')) return; // compact mode has no tabs
		sideTab = tab === 'files' ? 'files' : 'chat';
		attempt(() => localStorage.setItem(SIDE_TAB_KEY, sideTab));
		for (const btn of columnEl.querySelectorAll('.cside-tab')) {
			btn.classList.toggle('active', btn.dataset.tab === sideTab);
		}
		for (const paneEl of columnEl.querySelectorAll('.cside-pane')) {
			paneEl.classList.toggle('on', paneEl.dataset.pane === sideTab);
		}
		if (!window.NaotaVaultPanel) return;
		if (sideTab === 'files' && treePane) window.NaotaVaultPanel.borrow(treePane);
		else window.NaotaVaultPanel.giveBack();
	}

	function scheduleRefresh() {
		if (!columnEl) return;
		const brainId = activeBrain();
		const brainSwitched = brainId !== listedBrain;
		if (brainSwitched) {
			listedBrain = brainId;
			shownCount = HISTORY_STEP;
			showingArchived = false;
			// Projects belong to a brain.
			if (projectBar) {
				projectList = [];
				drawProjectBar();
				fetchProjects();
			}
		}
		// short debounce
		const redraw = () => {
			if (projectBar && !brainSwitched) fetchProjects();
			const query = searchBox && searchBox.value.trim();
			query ? searchChats(query) : reloadHistory();
		};
		clearTimeout(refreshDelay);
		refreshDelay = setTimeout(redraw, REFRESH_DEBOUNCE_MS);
	}

	// On narrow screens the column covers the chat, so close it after a pick (860px, same as the chat page
	// CSS).
	const NARROW_SCREEN_PX = 860;
	function hideDrawerOnPhone() {
		const page = window.innerWidth < NARROW_SCREEN_PX && document.getElementById('chatPage');
		if (page) page.classList.remove('side-open');
	}

	// Prefetch a chat when the pointer rests on its row; one listener for the whole list.
	function enableHoverPrefetch(listEl) {
		if (!listEl || listEl._taiTruoc) return;
		listEl._taiTruoc = true;
		let pending = null;
		const sidAt = (evt) => {
			const rowEl = evt.target && evt.target.closest ? evt.target.closest('[data-sid]') : null;
			return rowEl ? rowEl.getAttribute('data-sid') : '';
		};
		const warm = (sid) => {
			const api = window.NaotaSessions;
			if (sid && api && api.prefetch) attempt(() => api.prefetch(sid));
		};
		const passive = { passive: true };
		listEl.addEventListener(
			'pointerover',
			(evt) => {
				const sid = sidAt(evt);
				clearTimeout(pending);
				if (sid) pending = setTimeout(() => warm(sid), 80); // ignore quick passes
			},
			passive,
		);
		listEl.addEventListener(
			'pointerdown',
			(evt) => (clearTimeout(pending), warm(sidAt(evt))),
			passive,
		);
	}

	// Highlight the open chat's row without a fetch; false when a reload is needed.
	function highlightOpenRow() {
		if (!columnEl || !historyList || activeBrain() !== listedBrain) return false;
		if (searchBox && searchBox.value.trim()) return false;
		const current = openChatId();
		if (!current) return false;
		const rows = chatRows();
		if (!rows.some((rowEl) => rowEl.getAttribute('data-sid') === current)) return false;
		for (const rowEl of rows)
			rowEl.classList.toggle('active', rowEl.getAttribute('data-sid') === current);
		return !!rows.length;
	}

	function openChat(id) {
		if (window.NaotaSessions) window.NaotaSessions.open(id);
		hideDrawerOnPhone();
	}

	const REFRESH_DEBOUNCE_MS = 150;
	// The prefetched list still describes what the column would show now.
	const cacheMatchesView = () =>
		!!listCache &&
		listCache.brain === activeBrain() &&
		listCache.kenh === channelFilter &&
		listCache.arch === showingArchived &&
		listCache.project === filterProject() &&
		listCache.items.length > 0;

	async function reloadHistory() {
		if (!historyList) return;
		// Empty list: paint from the prefetched cache if it matches, otherwise a loading line.
		if (!historyList.querySelector('.cside-item')) {
			if (cacheMatchesView()) {
				drawHistory(listCache.items.slice(0, shownCount), listCache.items.length > shownCount);
			} else
				historyList.innerHTML = `<div class="cside-empty pg-loading">${escapeHtml(window.t('sess.loading'))}</div>`;
		}
		try {
			// one extra row tells whether more exist
			const fresh = await requestHistory();
			drawHistory(fresh.items.slice(0, shownCount), fresh.items.length > shownCount);
		} catch (failure) {
			// keep the old rows on a network error
			if (!historyList.querySelector('.cside-item'))
				historyList.innerHTML = `<div class="cside-empty">${escapeHtml(window.t('sess.load_err'))}</div>`;
		}
	}

	// Engine id to brand name; unknown ids are cut to 10 characters.
	const ENGINE_LABELS = {
		'cli': 'Claude',
		'claude-code': 'Claude',
		'anthropic-api': 'Anthropic',
		'codex': 'Codex',
		'openai-oauth': 'Codex',
		'openai': 'OpenAI',
		'grok-cli': 'Grok',
		'antigravity-cli': 'Antigravity',
		'openrouter': 'OpenRouter',
		'gemini': 'Gemini',
		'groq': 'Groq',
		'deepseek': 'DeepSeek',
		'ollama': 'Ollama',
	};
	function engineLabel(engineId) {
		const id = String(engineId || '').trim();
		return ENGINE_LABELS[id.toLowerCase()] || id.slice(0, 10);
	}

	// Channel badge: nothing for web or the filtered channel, "TG" for Telegram, the bot label in an
	// assistant's history. Admin channels such as zalo@slug show without the slug.
	function channelBadge(chat) {
		const channelId = String(chat.channel || '');
		if (channelFilter && channelId.startsWith('bot:')) return window.t('sess.bot_badge');
		const shortChannel =
			channelFilter && channelId === channelFilter ? '' : channelId.split('@')[0];
		if (shortChannel === 'telegram') return 'TG';
		return shortChannel && shortChannel !== 'web' ? shortChannel.slice(0, 8) : '';
	}
	// Project of a row worth tagging: none when the list is already filtered to that project.
	function rowProjectId(chat) {
		const pid = chat.project_id;
		return usesProjects() && pid && pid !== pickedProject() ? String(pid) : '';
	}
	function projectTagSpan(pid) {
		const proj = findProject(pid);
		const tip = proj
			? ` title="${escapeHtml(window.t('sess.proj_tag_title', { ten: proj.name || '' }))}"`
			: '';
		return `<span class="ci-proj" data-pid="${escapeHtml(pid)}"${tip}>${projectTagHtml(pid)}</span>`;
	}
	const badgeHtml = (text) => (text ? `<span class="ci-badge">${escapeHtml(text)}</span>` : '');
	const joinParts = (parts) => parts.filter(Boolean).join('');

	// Markup of one history row. state: active, busy (spinner), showDot (unread), deco ({dau, meta} HTML from
	// the host page).
	function chatRowHtml(chat, state) {
		const classes = [
			'cside-item',
			state.active && 'active',
			state.busy && 'running',
			chat.pinned && 'ghim',
			state.showDot && 'has-unread',
			chat.archived && 'archived',
		];
		const unreadLabel = escapeHtml(window.t('sess.unread'));
		const spinner = ic('loader', { cls: 'ic-spin' });
		const title = [
			state.showDot &&
				`<span class="ci-unread" role="img" title="${unreadLabel}" aria-label="${unreadLabel}"></span>`,
			state.busy &&
				`<span class="ci-run" title="${escapeHtml(window.t('sess.running'))}">${spinner}</span> `,
			chat.pinned &&
				`<span class="ci-pin" title="${escapeHtml(window.t('sess.grp_pinned'))}">${ic('pin')}</span>`,
			state.deco.dau,
			escapeHtml(chat.title || chat.preview || window.t('sess.untitled')),
		];
		const pid = rowProjectId(chat);
		const meta = [
			`<span>${shortStamp(chat.updated_at)}</span>`,
			pid && projectTagSpan(pid),
			state.deco.meta,
			badgeHtml(channelBadge(chat)),
			badgeHtml(engineLabel(chat.engine)),
			`<span>${escapeHtml(window.t('sess.msgs', { count: chat.msg_count || 0 }))}</span>`,
			moreButtonHtml(),
		];
		return `<div class="${classes.filter(Boolean).join(' ')}"><div class="ci-title">${joinParts(title)}</div><div class="ci-meta">${joinParts(meta)}</div></div>`;
	}

	function drawHistory(rows, moreLeft) {
		paintArchivedFooter();
		if (!rows.length) {
			historyList.innerHTML = showingArchived
				? `<div class="cside-empty">${escapeHtml(window.t('sess.arch_empty'))}</div>`
				: [
						`<div class="cside-empty">${escapeHtml(window.t('sess.empty1'))}<br>`,
						`${escapeHtml(window.t('sess.empty2'))}</div>`,
					].join('');
			if (showingArchived) historyList.insertBefore(archivedHeader(), historyList.firstChild);
			return;
		}
		// keep the scroll position across the redraw
		const scrollPos = historyList.scrollTop;
		historyList.innerHTML = '';
		if (showingArchived) historyList.appendChild(archivedHeader());
		let current = openChatId(),
			prevGroup = null;
		const pinnedList = rows.filter((chat) => chat.pinned);
		// Unread chats get their own group under the pinned ones (except the open chat).
		function isUnreadRow(chat) {
			return (
				!!chat.unread &&
				!chatBusy(chat.id) &&
				!(chat.id === current && chatVisible() && !isKeptUnread(chat.id))
			);
		}
		rows = pinnedList.concat(
			rows.filter((chat) => !chat.pinned && isUnreadRow(chat)),
			rows.filter((chat) => !chat.pinned && !isUnreadRow(chat)),
		);
		rows.forEach((chat) => {
			const groupName = chat.pinned
				? window.t('sess.grp_pinned')
				: isUnreadRow(chat)
					? window.t('sess.unread')
					: dayBucket(chat.updated_at || 0);
			if (groupName !== prevGroup) {
				const headEl = htmlToNode(`<div class="cside-group">${groupName}</div>`);
				if (chat.pinned && pinnedList.length > 1 && window.NaotaReorder) {
					const sortBtn = htmlToNode(
						[
							`<button type="button" class="cside-reorder" title="`,
							`${escapeHtml(window.t('reorder.title_pins'))}" aria-label="`,
							`${escapeHtml(window.t('reorder.title_pins'))}">${ic('arrow-up-down')}</button>`,
						].join(''),
					);
					sortBtn.onclick = (ev) => {
						ev.stopPropagation();
						sortPinnedChats(pinnedList);
					};
					headEl.appendChild(sortBtn);
				}
				historyList.appendChild(headEl);
				prevGroup = groupName;
			}
			const busy = chatBusy(chat.id);
			// A failing host decorator only loses the decoration.
			const deco = (rowDecorator && attempt(() => rowDecorator(chat), null)) || {};
			let showDot = !!chat.unread && !busy; // running chats show the spinner, not the dot
			if (showDot && chat.id === current && chatVisible() && !isKeptUnread(chat.id)) {
				showDot = false;
				chat.unread = false;
				reportRead(chat.id);
			}
			const rowEl = htmlToNode(
				chatRowHtml(chat, { active: chat.id === current, busy, showDot, deco }),
			);
			// "..." (matched via closest, since the target may be the svg) opens the menu; anything else opens the
			// chat, unless a long press just opened the menu.
			mountRow(rowEl, chat, () => openChat(chat.id));
		});
		// GitHub status icons (github-connect.js).
		const repos = window.NaotaGithubRepos;
		if (repos && repos.decorate) attempt(() => repos.decorate(historyList));
		// Endless list: a loading line that pulls the next rows when seen.
		if (moreLeft) {
			const tail = htmlToNode(
				`<div class="cside-more pg-loading" data-boot-skip>${escapeHtml(window.t('sess.loading_more'))}</div>`,
			);
			historyList.appendChild(tail);
			watchListEnd(tail);
		}
		historyList.scrollTop = scrollPos;
		if (rowMenu && rowMenu.list) markMenuRow();
		// Prefetch the first chats for touch devices.
		const api = sessionsApi();
		if (api && api.prefetchMany)
			attempt(() => api.prefetchMany(rows.slice(0, 8).map((chat) => chat.id)));
	}

	// A search result row: title, the snippet with the match in bold (the server marks it with >>> and <<<),
	// time and the archived tag.
	function searchRowHtml(hit) {
		const snippet = escapeHtml(hit.snippet || '')
			.replace(/&gt;&gt;&gt;/g, '<b>')
			.replace(/&lt;&lt;&lt;/g, '</b>');
		const classes = ['cside-item', hit.pinned && 'ghim', hit.archived && 'archived'];
		const title = [
			hit.pinned &&
				`<span class="ci-pin" title="${escapeHtml(window.t('sess.grp_pinned'))}">${ic('pin')}</span>`,
			escapeHtml(hit.title || window.t('sess.untitled')),
		];
		const meta = [
			`<span>${shortStamp(hit.ts)}</span>`,
			hit.archived &&
				`<span class="ci-arch-tag">${ic('archive')}${escapeHtml(window.t('sess.arch_title'))}</span>`,
			moreButtonHtml(),
		];
		return `<div class="${classes.filter(Boolean).join(' ')}"><div class="ci-title">${joinParts(title)}</div><div class="ci-snip">${snippet}</div><div class="ci-meta">${joinParts(meta)}</div></div>`;
	}
	// Opens a search hit at the matching message (chat-search-jump.js, loaded on demand). A hit without a time,
	// or a page without the loader, just opens the chat.
	function openSearchHit(chat, hit, query) {
		const lazy = window.NaotaNapCham;
		if (!lazy || !hit.ts) return openChat(chat.id);
		lazy.goi('chatjump', () =>
			window.NaotaChatJump ? window.NaotaChatJump.openAt(chat.id, hit, query) : openChat(chat.id),
		);
		hideDrawerOnPhone();
	}
	// Click on a row. The "..." button is found with closest(), because the target is often its svg, and
	// toggles the row menu; the touch that ends a long press is swallowed; anything else runs open().
	function onRowClick(evt, rowEl, chat, open) {
		const menuHit = evt.target && evt.target.closest ? evt.target.closest('.ci-more') : null;
		if (menuHit) {
			evt.stopPropagation();
			toggleRowMenu(rowEl, chat, false);
		} else if (rowEl._nhanGiu) rowEl._nhanGiu = false;
		else open();
	}
	// Wires a drawn row (click, right click and long press) and appends it to the list.
	function mountRow(rowEl, chat, open) {
		rowEl.onclick = (evt) => onRowClick(evt, rowEl, chat, open);
		bindRowMenu(rowEl, chat);
		rowEl.setAttribute('data-sid', chat.id);
		historyList.appendChild(rowEl);
	}

	// A search hit shaped like a listed chat, so the row menu works the same; `timKiem` remembers the query so
	// an action from the menu can search again instead of reloading the plain list.
	function hitAsChat(hit, query) {
		return {
			id: hit.session_id,
			title: hit.title,
			pinned: !!hit.pinned,
			archived: !!hit.archived,
			project_id: hit.project_id || '',
			channel: hit.channel || '',
			unread: false,
			timKiem: query,
		};
	}
	function listNotice(key) {
		historyList.innerHTML = `<div class="cside-empty">${escapeHtml(window.t(key))}</div>`;
	}
	async function searchChats(query) {
		if (!historyList) return;
		listNotice('sess.searching');
		const brainArg = encodeURIComponent(activeBrain());
		const url = `/sessions/search?q=${encodeURIComponent(query)}&brain=${brainArg}${channelParams()}&limit=40`;
		let results;
		try {
			results = (await getJson(url)).results || [];
		} catch (failure) {
			listNotice('sess.search_err');
			return;
		}
		if (!results.length) {
			listNotice('sess.no_result');
			return;
		}
		historyList.innerHTML = '';
		for (const hit of results) {
			const chat = hitAsChat(hit, query);
			mountRow(htmlToNode(searchRowHtml(hit)), chat, () => openSearchHit(chat, hit, query));
		}
	}

	// Permanent delete; the menu has already asked.
	async function deleteChat(chat) {
		const res = await fetch(`/sessions/${encodeURIComponent(chat.id)}/delete`, { method: 'POST' })
			.then((reply) => reply.json())
			.catch((failure) => ({ error: String(failure) }));
		if (res && res.error) return res;
		if (chat.id === openChatId() && window.NaotaSessions) window.NaotaSessions.new();
		listCache = null;
		reloadAfter(chat);
		return DONE;
	}

	// Result of a row action that worked (an error result carries `error`).
	const DONE = Object.freeze({ ok: true });

	// Stores a new chat title (a failure leaves the old one) and refreshes the title bar, which reads the
	// cached /meta answer.
	async function saveChatTitle(chat, title) {
		await postForm(`/sessions/${encodeURIComponent(chat.id)}/rename`, { title });
		forgetChatMeta();
		drawChatChips();
	}
	async function promptRename(chat) {
		const title = prompt(window.t('sess.rename_q'), chat.title || chat.preview || '');
		if (title == null) return;
		await saveChatTitle(chat, title);
		scheduleRefresh();
	}

	// Searching again keeps the search results in view.
	async function flipChatPin(chat, query) {
		await postForm(pinUrl('sessions', chat.id), { pinned: flag(!chat.pinned) });
		listCache = null; // order changed
		if (query) searchChats(query);
		else reloadHistory();
	}
	function reloadAfter(chat) {
		const query = (chat && chat.timKiem) || (searchBox && searchBox.value.trim());
		if (query) searchChats(query);
		else reloadHistory();
	}

	// Archive or restore; the open chat stays open.
	async function setArchived(chat, on) {
		const archiveUrl = `/sessions/${encodeURIComponent(chat.id)}/archive`;
		const res = await postForm(archiveUrl, { archived: flag(on) });
		if (res && res.error) return res;
		listCache = null;
		if (chat.id === openChatId()) {
			forgetChatMeta();
			drawChatChips();
		}
		reloadAfter(chat);
		return DONE;
	}

	// Row "..." menu, styled like the inbox row menu (conversations.js). Views: main, proj (move), del (confirm
	// delete).
	let rowMenu = null;
	const PHONE_QUERY = '(max-width: 640px)';
	const isPhoneLayout = () => attempt(() => window.matchMedia(PHONE_QUERY).matches, false);
	function rowMenuNode() {
		return document.getElementById('csRowMenu');
	}
	function moreButtonHtml() {
		return [
			`<button class="ci-more" type="button" aria-haspopup="menu" aria-expanded="false" title="`,
			`${escapeHtml(window.t('sess.more_acts'))}" aria-label="`,
			`${escapeHtml(window.t('sess.more_acts'))}">${ic('ellipsis')}</button>`,
		].join('');
	}
	function rowOfMenu() {
		const sid = rowMenu && rowMenu.s.id;
		return (sid && chatRows().find((rowEl) => rowEl.getAttribute('data-sid') === sid)) || null;
	}
	function markMenuRow() {
		if (!historyList) return;
		for (const entryEl of historyList.querySelectorAll('.cside-item')) {
			let on = !!(rowMenu && entryEl.getAttribute('data-sid') === rowMenu.s.id);
			entryEl.classList.toggle('menu-on', on);
			let btn = entryEl.querySelector('.ci-more');
			if (btn) btn.setAttribute('aria-expanded', String(on));
		}
	}
	function toggleRowMenu(rowEl, chat, viaKeyboard) {
		if (rowMenu && rowMenu.s.id === chat.id) return closeRowMenu(true);
		showRowMenu(rowEl, chat, viaKeyboard);
	}
	function showRowMenu(rowEl, chat, viaKeyboard) {
		closeRowMenu(false);
		dismissPopover();
		rowMenu = { s: chat, view: 'main', err: '', kb: !!viaKeyboard, list: true };
		markMenuRow();
		paintRowMenu(true);
		watchOutsideRowMenu();
	}
	function closeRowMenu(restoreFocus) {
		const menu = rowMenuNode(),
			bg = document.getElementById('csRowMenuBg');
		for (const node of [menu, bg]) if (node) node.remove();
		if (!rowMenu) return;
		const rowEl = restoreFocus ? rowOfMenu() : null;
		rowMenu = null;
		markMenuRow();
		const btn = rowEl && rowEl.querySelector('.ci-more');
		if (btn && btn.focus) btn.focus();
	}
	function bindRowMenu(rowEl, chat) {
		// Right click or Android long press.
		rowEl.oncontextmenu = (evt) => {
			evt.preventDefault();
			showRowMenu(rowEl, chat, false);
		};
		// iOS long press timer; moving cancels it.
		let pending = null;
		rowEl.addEventListener(
			'touchstart',
			() => {
				clearTimeout(pending);
				// reset on every new touch
				rowEl._nhanGiu = false;
				pending = setTimeout(() => {
					rowEl._nhanGiu = true;
					showRowMenu(rowEl, chat, false);
				}, 550);
			},
			{ passive: true },
		);
		for (const type of ['touchmove', 'touchend', 'touchcancel']) {
			rowEl.addEventListener(type, () => clearTimeout(pending), { passive: true });
		}
		const btn = rowEl.querySelector('.ci-more');
		if (btn)
			btn.onkeydown = (evt) => {
				if (evt.key === 'Enter' || evt.key === ' ' || evt.key === 'ArrowDown') {
					evt.preventDefault();
					evt.stopPropagation();
					toggleRowMenu(rowEl, chat, true);
				}
			};
	}
	function rowMenuItem(action, iconName, key, extra) {
		extra = extra || {};
		return [
			`<button type="button" class="ht-rm-it${extra.on ? ' on' : ''}`,
			`${extra.danger ? ' danger' : ''}" role="menuitem" data-act="${escapeHtml(action)}"`,
			`${extra.more ? ' aria-haspopup="menu"' : ''}><span class="ht-rm-ic">${ic(iconName)}`,
			`</span><span class="ht-rm-t"><span>${escapeHtml(extra.label || window.t(key))}`,
			`</span></span>`,
			`${extra.more ? `<span class="ht-rm-end">${ic('chevron-right')}</span>` : extra.on ? `<span class="ht-rm-end">${ic('check')}</span>` : ''}</button>`,
		].join('');
	}
	function rowMenuDivider() {
		return '<div class="ht-rm-sep" role="separator"></div>';
	}
	function rowMenuBody(chat) {
		const screen = rowMenu.view;
		if (screen === 'proj') {
			let html = rowMenuItem('back', 'chevron-left', 'sess.move_to');
			if (chat.project_id) html += rowMenuItem('move:', 'x', 'sess.move_none');
			html += rowMenuDivider();
			for (const proj of projectList) {
				html += rowMenuItem(
					`move:${proj.id}`,
					proj.icon && window.Icons && window.Icons.has && window.Icons.has(proj.icon)
						? proj.icon
						: 'folder',
					'',
					{ label: proj.name || '', on: chat.project_id === proj.id },
				);
			}
			if (!projectList.length) html += rowMenuItem('newproj', 'plus', 'sess.proj_new');
			return html;
		}
		if (screen === 'del') {
			return [
				`<div class="cs-rm-del"><p>`,
				`${escapeHtml(window.t('sess.del_ask', { ten: chat.title || chat.preview || window.t('sess.untitled') }))}`,
				`</p><div class="cs-rm-btns">`,
				`<button type="button" class="ht-rm-it cs-rm-b" data-act="del_no">`,
				`${escapeHtml(window.t('common.cancel'))}</button>`,
				`${chat.archived ? '' : `<button type="button" class="ht-rm-it cs-rm-b" data-act="archive">${escapeHtml(window.t('sess.archive'))}</button>`}`,
				`<button type="button" class="ht-rm-it cs-rm-b cs-rm-red" data-act="del_yes">`,
				`${escapeHtml(window.t('sess.del_forever'))}</button></div></div>`,
			].join('');
		}
		if (chat.archived) {
			return (
				rowMenuItem('restore', 'archive-restore', 'sess.arch_back') +
				rowMenuItem('export', 'download', 'sess.export_md') +
				rowMenuDivider() +
				rowMenuItem('delete', 'trash-2', 'sess.del_forever', { danger: true })
			);
		}
		let markup = rowMenuItem(
			'pin',
			chat.pinned ? 'pin-off' : 'pin',
			chat.pinned ? 'proj.pin_off' : 'sess.pin_top',
		);
		if (usesProjects()) markup += rowMenuItem('proj', 'folder', 'sess.move_to', { more: true });
		markup +=
			rowMenuItem('rename', 'pencil', 'sess.rename') +
			rowMenuDivider() +
			rowMenuItem('share', 'share-2', 'sess.share_link') +
			rowMenuItem('export', 'download', 'sess.export_md');
		if (chat.unread) markup += rowMenuItem('read', 'mail-open', 'sess.mark_read');
		else if (!chatBusy(chat.id)) markup += rowMenuItem('unread', 'mail', 'sess.mark_unread');
		markup +=
			rowMenuDivider() +
			rowMenuItem('archive', 'archive', 'sess.archive') +
			rowMenuItem('delete', 'trash-2', 'common.delete', { danger: true });
		return markup;
	}
	function paintRowMenu(focusTop) {
		if (!rowMenu) return;
		let narrow = isPhoneLayout(),
			menu = rowMenuNode(),
			chat = rowMenu.s;
		if (!menu) {
			menu = document.createElement('div');
			menu.id = 'csRowMenu';
			menu.addEventListener('click', handleRowMenuClick);
			menu.addEventListener('keydown', handleRowMenuKeys);
			document.body.appendChild(menu);
		}
		if (narrow && !document.getElementById('csRowMenuBg')) {
			const bg = document.createElement('div');
			bg.id = 'csRowMenuBg';
			bg.className = 'ht-rsheet-bg';
			bg.onclick = () => {
				closeRowMenu(false);
			};
			document.body.insertBefore(bg, menu);
		}
		const heading = chat.title || chat.preview || window.t('sess.untitled');
		menu.className = `ht-rmenu cs-rmenu${narrow ? ' ht-rsheet' : ''}`;
		menu.setAttribute('role', 'menu');
		menu.setAttribute('aria-label', heading);
		menu.innerHTML =
			(narrow
				? [
						`<div class="ht-rsheet-h"><span class="ht-rsheet-grip" aria-hidden="true"></span><b>`,
						`${escapeHtml(heading)}</b></div>`,
					].join('')
				: '') +
			rowMenuBody(chat) +
			(rowMenu.err
				? [
						`<div class="ht-rm-err" role="alert">${ic('triangle-alert')} <span>`,
						`${escapeHtml(rowMenu.err)}</span></div>`,
					].join('')
				: '');
		positionRowMenu();
		if (focusTop) {
			const firstItem = menu.querySelector('.ht-rm-it');
			if (firstItem && (rowMenu.kb || narrow)) firstItem.focus();
			else {
				menu.tabIndex = -1;
				menu.focus();
			}
		}
	}
	// Under the "..." button, flipped above when there is no room, kept inside the window.
	function positionRowMenu() {
		const menu = rowMenuNode();
		if (!menu || !rowMenu) return;
		if (menu.classList.contains('ht-rsheet')) {
			menu.style.left = menu.style.top = '';
			return;
		}
		const menuRowEl = rowOfMenu();
		const anchorEl = menuRowEl ? menuRowEl.querySelector('.ci-more') || menuRowEl : null;
		if (!anchorEl) return;
		const rect = anchorEl.getBoundingClientRect(),
			viewW = window.innerWidth,
			viewH = window.innerHeight;
		const width = menu.offsetWidth,
			height = menu.offsetHeight;
		const x = Math.max(8, Math.min(rect.right - width, viewW - width - 8));
		let y = rect.bottom + 4;
		if (y + height > viewH - 8 && rect.top - height - 4 >= 8) y = rect.top - height - 4;
		y = Math.max(8, Math.min(y, viewH - height - 8));
		menu.style.left = `${x}px`;
		menu.style.top = `${y}px`;
	}
	let rowMenuWatching = false;
	function watchOutsideRowMenu() {
		if (rowMenuWatching) return;
		rowMenuWatching = true;
		document.addEventListener(
			'mousedown',
			(ev) => {
				if (!rowMenu) return;
				const menu = rowMenuNode();
				if (menu && menu.contains(ev.target)) return;
				const moreBtn = ev.target.closest && ev.target.closest('.ci-more');
				const rowEl = moreBtn && moreBtn.closest('.cside-item');
				if (rowEl && rowEl.getAttribute('data-sid') === rowMenu.s.id) return; // its own button toggles it
				if (ev.target.id === 'csRowMenuBg') return;
				closeRowMenu(false);
			},
			true,
		);
		document.addEventListener(
			'scroll',
			() => {
				if (rowMenu) positionRowMenu();
			},
			true,
		);
		window.addEventListener('resize', () => {
			if (rowMenu) paintRowMenu(false);
		});
	}
	function handleRowMenuKeys(evt) {
		const menu = rowMenuNode();
		if (!menu) return;
		if (evt.key === 'Escape') {
			evt.preventDefault();
			evt.stopPropagation();
			return closeRowMenu(true);
		}
		if (evt.key === 'Tab') {
			closeRowMenu(false);
			return;
		}
		const entries = [].slice.call(menu.querySelectorAll('.ht-rm-it'));
		if (!entries.length) return;
		const idx = entries.indexOf(document.activeElement);
		if (evt.key === 'ArrowDown') {
			evt.preventDefault();
			entries[(idx + 1) % entries.length].focus();
		} else if (evt.key === 'ArrowUp') {
			evt.preventDefault();
			entries[(idx - 1 + entries.length) % entries.length].focus();
		} else if (evt.key === 'Home') {
			evt.preventDefault();
			entries[0].focus();
		} else if (evt.key === 'End') {
			evt.preventDefault();
			entries[entries.length - 1].focus();
		} else if (
			evt.key === 'ArrowRight' &&
			document.activeElement &&
			document.activeElement.dataset.act === 'proj'
		) {
			evt.preventDefault();
			document.activeElement.click();
		} else if (evt.key === 'ArrowLeft' && rowMenu && rowMenu.view !== 'main') {
			evt.preventDefault();
			rowMenu.view = 'main';
			rowMenu.kb = true;
			paintRowMenu(true);
		}
	}
	async function handleRowMenuClick(evt) {
		const btn = evt.target.closest && evt.target.closest('.ht-rm-it');
		if (!btn || !rowMenu) return;
		evt.stopPropagation();
		const action = btn.dataset.act,
			chat = rowMenu.s,
			snapshot = rowMenu;
		rowMenu.err = '';
		const settle = (res) => {
			if (res && res.error) {
				if (rowMenu === snapshot) {
					rowMenu.err = window.t('sess.act_err', { err: res.error });
					paintRowMenu(false);
				}
				return;
			}
			if (rowMenu === snapshot) closeRowMenu(false);
		};
		const view = ROW_MENU_VIEWS[action];
		if (view) {
			// Stays in the menu: the project list, the delete question (asked here, not with confirm()), or back.
			rowMenu.view = view[0];
			if (view[1]) rowMenu.kb = true;
			return paintRowMenu(true);
		}
		const lasting = ROW_MENU_REQUESTS[action];
		if (lasting) return settle(await lasting(chat));
		// The rest close the menu first; the share popup still needs the row's button as its anchor.
		const menuRowEl = rowOfMenu();
		const trigger = (menuRowEl && menuRowEl.querySelector('.ci-more')) || document.body;
		const quick = action.indexOf('move:') === 0 ? () => assignProject(chat, action.slice(5)) : null;
		const run = quick || ROW_MENU_QUICK[action];
		if (!run) return;
		closeRowMenu(false);
		return run(chat, trigger);
	}
	// Menu actions that switch the menu's view: [view, move keyboard focus].
	const ROW_MENU_VIEWS = {
		proj: ['proj', true],
		back: ['main', true],
		del_no: ['main', true],
		delete: ['del', false],
	};
	// Actions that wait for the server; an error stays in the menu, success closes it.
	const ROW_MENU_REQUESTS = {
		archive: (chat) => setArchived(chat, true),
		restore: (chat) => setArchived(chat, false),
		del_yes: (chat) => deleteChat(chat),
		unread: (chat) => markChatUnread(chat),
	};
	// Actions run after the menu closes.
	const ROW_MENU_QUICK = {
		newproj: () => createProject(),
		rename: (chat) => renameInline(chat),
		share: (chat, trigger) => openSharePopup(trigger, chat.id),
		export: (chat) => {
			if (window.NaotaLenh && window.NaotaLenh.xuatHoiThoai) window.NaotaLenh.xuatHoiThoai(chat.id);
		},
		// Pinning a search hit searches again for the same words.
		pin: (chat) => flipChatPin(chat, chat.timKiem),
		read: (chat) => {
			if (keptUnreadId === chat.id) keptUnreadId = null;
			reportRead(chat.id);
			dropUnreadDot(chat.id);
		},
	};
	// Mark as unread. On the open chat it is held unread until the owner leaves it.
	async function markChatUnread(chat) {
		if (chat.id === openChatId()) keptUnreadId = chat.id;
		// a pending read would undo this
		if (readDebounce[chat.id]) {
			clearTimeout(readDebounce[chat.id]);
			delete readDebounce[chat.id];
		}
		const res = await postForm(`/sessions/${encodeURIComponent(chat.id)}/unread`, {});
		listCache = null;
		reloadAfter(chat);
		queueProjectsReload();
		if (window.NaotaRailUnread) attempt(() => window.NaotaRailUnread.refresh());
		return res;
	}

	// Inline rename: Enter saves, Escape cancels.
	function renameInline(chat) {
		let rowEl = null;
		if (historyList)
			for (const candidate of historyList.querySelectorAll('.cside-item[data-sid]')) {
				if (candidate.getAttribute('data-sid') === chat.id) rowEl = candidate;
			}
		if (!rowEl) return promptRename(chat);
		const oldTitle = chat.title || chat.preview || '';
		rowEl.classList.add('renaming');
		rowEl.innerHTML = [
			`<div class="ci-ren"><input class="ci-ren-in" maxlength="120" value="`,
			`${escapeHtml(oldTitle)}" aria-label="${escapeHtml(window.t('sess.rename'))}">`,
			`<button type="button" class="ci-ren-b" data-ren="x">`,
			`${escapeHtml(window.t('common.cancel'))}</button>`,
			`<button type="button" class="ci-ren-b ci-ren-ok" data-ren="ok">`,
			`${escapeHtml(window.t('sess.save'))}</button></div>`,
		].join('');
		rowEl.onclick = (evt) => evt.stopPropagation();
		rowEl.oncontextmenu = null;
		const input = rowEl.querySelector('.ci-ren-in');
		let done = false;
		const cancel = () => {
			if (done) return;
			done = true;
			reloadAfter(chat);
		};
		const save = async () => {
			if (done) return;
			const title = input.value.trim();
			if (!title || title === oldTitle) return cancel();
			done = true;
			await saveChatTitle(chat, title);
			listCache = null;
			reloadAfter(chat);
		};
		rowEl.querySelector('[data-ren="ok"]').onclick = save;
		rowEl.querySelector('[data-ren="x"]').onclick = cancel;
		input.onkeydown = (evt) => {
			if (evt.key === 'Enter') {
				evt.preventDefault();
				save();
			} else if (evt.key === 'Escape') {
				evt.preventDefault();
				cancel();
			}
		};
		input.focus();
		input.select();
	}

	// Archived chats footer and header.
	let archivedFooter = null;
	function attachArchivedFooter() {
		const paneEl = historyList && historyList.parentNode;
		if (!paneEl) return;
		archivedFooter = htmlToNode(
			[
				`<button class="cside-arch" type="button" hidden>${ic('archive')}<span class="t">`,
				`${escapeHtml(window.t('sess.arch_title'))}</span><span class="n"></span>`,
				`${ic('chevron-right')}</button>`,
			].join(''),
		);
		archivedFooter.onclick = () => {
			toggleArchivedView(true);
		};
		paneEl.insertBefore(archivedFooter, historyList.nextSibling);
	}
	function paintArchivedFooter() {
		if (!archivedFooter) return;
		archivedFooter.hidden = showingArchived || !archivedTotal;
		archivedFooter.querySelector('.t').textContent = window.t('sess.arch_title');
		archivedFooter.querySelector('.n').textContent = archivedTotal ? String(archivedTotal) : '';
	}
	function archivedHeader() {
		const header = htmlToNode(
			[
				`<div class="cside-arch-top"><button class="cside-arch-back" type="button" title="`,
				`${escapeHtml(window.t('sess.arch_leave'))}" aria-label="`,
				`${escapeHtml(window.t('sess.arch_leave'))}">${ic('chevron-left')}</button><b>`,
				`${escapeHtml(window.t('sess.arch_title'))}</b><span class="n">${archivedTotal || ''}</span></div>`,
			].join(''),
		);
		header.querySelector('.cside-arch-back').onclick = () => {
			toggleArchivedView(false);
		};
		return header;
	}
	function toggleArchivedView(on) {
		showingArchived = !!on;
		shownCount = HISTORY_STEP;
		listCache = null;
		if (searchBox && searchBox.value) searchBox.value = '';
		if (historyList) {
			historyList.innerHTML = '';
			historyList.scrollTop = 0;
		}
		reloadHistory();
	}

	// Infinite scroll sentinel.
	let tailObserver = null,
		loadingMore = false;
	function watchListEnd(node) {
		if (!('IntersectionObserver' in window)) {
			node.onclick = () => {
				shownCount += HISTORY_STEP;
				reloadHistory();
			};
			return;
		}
		if (tailObserver && tailObserver.root !== historyList) {
			tailObserver.disconnect();
			tailObserver = null;
		} // remounted column
		if (!tailObserver) {
			tailObserver = new IntersectionObserver(
				(entries) => {
					if (loadingMore || !entries.some((entry) => entry.isIntersecting)) return;
					loadingMore = true;
					shownCount += HISTORY_STEP;
					Promise.resolve(reloadHistory()).then(
						() => {
							loadingMore = false;
						},
						() => {
							loadingMore = false;
						},
					);
				},
				{ root: historyList, rootMargin: '120px' },
			);
		}
		tailObserver.disconnect();
		tailObserver.observe(node);
	}

	function projectMoveMenu(anchorEl, chat) {
		const entries = [
			{
				label: window.t('sess.move_none'),
				on: !chat.project_id,
				run: () => assignProject(chat, ''),
			},
		];
		if (projectList.length) entries.push(SEPARATOR);
		for (const proj of projectList) {
			entries.push({
				label: proj.name,
				icon: proj.icon || 'folder',
				on: chat.project_id === proj.id,
				run: () => assignProject(chat, proj.id),
			});
		}
		if (!projectList.length) {
			entries.push(SEPARATOR);
			entries.push({ label: window.t('sess.proj_new'), run: () => createProject() });
		}
		showPopover(anchorEl, entries);
	}

	// Files one chat under a project ('' takes it out); the server answers when the move is stored.
	const setChatProject = (sid, pid) =>
		postForm(`/sessions/${encodeURIComponent(sid)}/project`, {
			project_id: pid,
			brain: activeBrain(),
		});

	async function assignProject(chat, pid) {
		await setChatProject(chat.id, pid);
		await fetchProjects(); // project counts changed
		forgetChatMeta();
		drawChatChips();
		listCache = null;
		reloadHistory();
	}

	window.NaotaChatSide = {
		mount: attachColumn,
		refresh: scheduleRefresh,
		tab: switchSideTab,
		unreadSkipQuery: skipParam,
		chip: drawChatChips,
		moKhung: showProjectDrawer,
		moKhungCuoc: showChatDrawer,
		// Assistant documents (Partners page settings).
		moKhungAgent: showAssistantDrawer,
		// Partners page documents with the scope switch.
		moTaiLieu: showPartnerDocuments,
		// The popover, reused by the Partners page group picker.
		menu: showPopover,
		dongMenu: dismissPopover,
	};
	// Used by app.js to put a freshly minted chat into the picked project when its first message is sent.
	window.NaotaProjects = {
		current: pickedProject,
		// Project for a new chat of `channel`, sent with POST /sessions/new by the Partners page.
		forChannel: (channel) => {
			if (!channelUsesProjects(channel)) return '';
			const picked = storedPick(pickKeyFor(String(channel || '')));
			return picked === 'none' ? '' : picked;
		},
		// Returns the request so the first turn waits for the project (the server seeds its repos).
		claim: (sid) => {
			const proj = chatPageProject();
			if (!sid || !proj || proj === 'none') return;
			return setChatProject(sid, proj);
		},
	};

	// The list changed somewhere: the chat on screen counts as read, the title chip is re-read, and the list
	// reloads unless the change only opened a chat that is already listed (then the highlight just moves).
	function onSessionsChanged(evt) {
		readOpenChat();
		const justOpened = !!(evt && evt.detail && evt.detail.reason === 'open');
		if (!justOpened || !highlightOpenRow()) scheduleRefresh();
		forgetChatMeta();
		drawChatChips();
	}
	// Read in another tab or view: drop the dot here too.
	function onSessionRead(evt) {
		const sid = evt && evt.detail && evt.detail.session_id;
		if (sid) dropUnreadDot(sid);
		queueProjectsReload();
	}
	const drawerOpen = () => !!(drawerEl && drawerEl.classList.contains('on'));
	// Language change: redraw the column, then rebuild the drawer and reopen it in the same mode.
	function onLanguageChange() {
		if (columnEl) {
			drawProjectBar();
			const query = searchBox && searchBox.value.trim();
			if (query) searchChats(query);
			else reloadHistory();
		}
		const reopen = drawerOpen() ? drawerReopener() : null;
		if (drawerEl) drawerEl.remove();
		drawerEl = null;
		document.body.classList.remove('pd-open');
		if (reopen) reopen();
		drawChatChips();
	}
	// How to reopen the drawer as it is now, or null when there is nothing to reopen.
	function drawerReopener() {
		if (inChatMode()) return () => showChatDrawer();
		const docs = assistantDocs || {};
		if (inAssistantMode() && docs.slug) return () => showAssistantDrawer(docs.slug, docs.name);
		const id = projectDetail && projectDetail.id;
		return id ? () => showProjectDrawer(id) : null;
	}
	window.addEventListener('naota:sessions-changed', onSessionsChanged);
	window.addEventListener('naota:session-read', onSessionRead);
	window.addEventListener('naota:i18n', onLanguageChange);
	document.addEventListener('visibilitychange', readOpenChat);
	document.addEventListener(
		'keydown',
		(evt) => evt.key === 'Escape' && drawerOpen() && closeDrawer(),
	);

	function installHistoryButton() {
		const sourceSelect = document.getElementById('graphSource');
		if (sourceSelect) sourceSelect.addEventListener('change', scheduleRefresh);
		// History button in the header actions (or body).
		const historyBtn = htmlToNode(
			`<div id="nt-sess-btn">${ic('history')} <span class="nt-sess-lbl"></span></div>`,
		);
		// The label may be drawn before the dictionary loads, so repaint on i18n.
		function paintLabel() {
			historyBtn.title = window.t('sess.hist_title');
			const labelEl = historyBtn.querySelector('.nt-sess-lbl');
			if (labelEl) labelEl.textContent = window.t('sess.hist');
		}
		paintLabel();
		window.addEventListener('naota:i18n', paintLabel);
		historyBtn.onclick = () => {
			if (window.NaotaChatStage) window.NaotaChatStage.showSide();
		};
		const hostEl = document.querySelector('.hud-actions');
		(hostEl || document.body).appendChild(historyBtn);
		// Warm the list and projects once the page settles.
		const warmUp = () => {
			requestHistory().catch(() => {});
			fetchProjects();
		};
		setTimeout(warmUp, 1500);
	}
	if (document.readyState === 'loading')
		document.addEventListener('DOMContentLoaded', installHistoryButton);
	else installHistoryButton();
})();
