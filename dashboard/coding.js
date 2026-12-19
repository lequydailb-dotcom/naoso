/* coding.js - trang Code: một khung chat với engine, có thể gắn vào một thư mục trên máy.

   Những điều trang này giữ, mỗi điều là một lần dùng thử đã chỉ ra cách làm cũ sai:

   - Mở trang là chat được. Không có bước "khai báo repo" chắn trước: chưa gắn thư mục thì lượt
     chat chạy trong bộ não như mọi phiên khác.
   - Gắn THƯ MỤC bất kỳ, không bắt phải có `.git`. Git chỉ được đọc ra; ba chip cần git (nhánh,
     worktree, điểm hồi) chỉ hiện khi thư mục đó đúng là một repo.
   - Cột trái là danh sách PHIÊN, và đó chính là cột hội thoại của trang Trò chuyện, mượn qua
     `NaotaChatSide.mount` với bộ lọc kênh (tab, gom nhóm, tìm, ghim, đổi tên, xoá...). Không vẽ
     một bản rút gọn thứ hai.
   - Chip mức quyền là Plan / Tự động / Toàn quyền. Plan còn bảo engine lập kế hoạch rồi dừng
     (`coding_store.KHOI_PLAN`).
   - Chọn thư mục bằng hộp duyệt dùng chung (`NaotaFolderPicker`, chạy trên `GET /browse`),
     không bắt gõ tay đường dẫn tuyệt đối trên điện thoại.

   Bố cục: trái là phiên, giữa là khung chat mượn của app. Cây thư mục, trình sửa và terminal đã
   có chỗ riêng nên không dựng lại ở đây. Dải chip ngữ cảnh đứng đầu #modelBar đã mượn.

   chipHtml là hàm thuần, xuất ra ở cuối file cho test node. Chữ hiện ra lấy qua window.t.
   Không dùng dấu gạch dài. */
(function () {
	'use strict';

	// Node (test nạp file để gọi chipHtml) không có `window`, và chạm một biến toàn cục chưa khai
	// là ReferenceError. Mọi chỗ cần biến toàn cục đi qua W.
	const W = typeof window !== 'undefined' ? window : {};
	const t = (key, vars) => (W.t ? W.t(key, vars) : key);
	const ic = (name, opts) => (W.ic ? W.ic(name, opts) : '');
	const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);

	/** Run `work`, and give `fallback` if it throws: for calls into optional parts of the app that
	 *  must never break this page. */
	const quietly = (work, fallback) => {
		try {
			return work();
		} catch (err) {
			return fallback;
		}
	};

	const brain = () => quietly(() => (W.NaotaSessions ? W.NaotaSessions.brain() : 'brain'), 'brain');
	const sid = () => (W.NaotaSessions ? W.NaotaSessions.current() : '');
	const api = async (url, options) => (await fetch(url, options)).json();
	const sessionPath = (id, tail = '') => '/coding/session/' + encodeURIComponent(id) + tail;

	/** FormData of the fields that have a value; undefined and null are left out. */
	const formOf = (fields) => {
		const form = new FormData();
		for (const [name, value] of Object.entries(fields))
			if (value !== undefined && value !== null) form.append(name, value);
		return form;
	};

	const detach = (node) => node && node.parentNode && node.parentNode.removeChild(node);
	const refreshSide = () =>
		quietly(() => W.NaotaChatSide && W.NaotaChatSide.refresh && W.NaotaChatSide.refresh());

	// The three permission levels and their dictionary keys. The keys are written out whole (no
	// `'coding.mode_' + level`): the i18n scanner only finds literal keys, so a glued key could
	// lose its vi.json line without any test turning red.
	const LEVELS = ['suggest', 'auto', 'full'];
	const LEVEL_LABEL = {
		suggest: 'coding.mode_suggest',
		auto: 'coding.mode_auto',
		full: 'coding.mode_full',
	};
	const LEVEL_NOTE = {
		suggest: 'coding.mode_suggest_note',
		auto: 'coding.mode_auto_note',
		full: 'coding.mode_full_note',
	};
	const levelLabel = (level) => t(LEVEL_LABEL[level] || LEVEL_LABEL.auto);

	// The server owns the Coding channel name (coding_store.KENH) and sends it with
	// /coding/sessions; this value is only used when that call fails.
	const FALLBACK_CHANNEL = 'coding:phien';

	// binding: the session's settings (branch, worktree, level); folder: the pinned folder or null.
	const S = {
		el: null,
		kenh: FALLBACK_CHANNEL,
		binding: {},
		folder: null,
		folders: [],
		cwd: '',
		checkpoints: [],
		codingSids: {},
		previousSid: null,
	};
	let active = false;
	let openTicket = 0;
	let _mqChip = null;
	let _mqChipFn = null;
	let originalOpen = null;
	let outsideCloser = null;

	// ------------------------------------------------------------------ pure (node tests)

	/** The context chip row as HTML. `binding` holds the session settings, `folder` the pinned
	 *  folder (null when none).
	 *  - The permission chip is always there: the server applies the level to every turn of a
	 *    Coding session, folder or not (`_muc_quyen_luot_chat`), so hiding it would leave the user
	 *    running at a level they can neither see nor change.
	 *  - Branch, worktree and checkpoint need real git, so they only show for a git folder; a
	 *    branch chip on a plain folder is a button that can only answer with an error.
	 *  - The folder itself belongs to the composer chip (composer-folder.js), not to this row. */
	const chipHtml = (binding, folder) => {
		const settings = binding || {};
		const level = settings.muc_quyen || 'auto';
		const chip = (kind, inner, extraClass = '') =>
			`<button type="button" class="cd-chip${extraClass}" data-cd="${kind}">${inner}</button>`;
		const levelChip = chip(
			'quyen',
			ic('shield') + ' ' + esc(levelLabel(level)),
			' cd-mq-' + esc(level),
		);
		if (!folder) return levelChip;
		const parts = [];
		if (folder.la_git) {
			const onWorktree = Boolean((settings.worktree || '').trim());
			const branch = settings.nhanh || folder.nhanh || t('coding.branch_unknown');
			const worktreeIcon = onWorktree ? ic('check') : ic('folder-tree');
			parts.push(
				chip('nhanh', ic('git-branch') + ' ' + esc(branch)),
				chip('worktree', worktreeIcon + ' worktree', onWorktree ? ' on' : ''),
				chip('diemhoi', ic('history') + ' ' + esc(t('coding.chip_ckpt'))),
			);
		}
		// Undo to an automatic snapshot works in any pinned folder: Naota's shadow store keeps
		// the snapshots, the folder's own git is not involved.
		parts.push(chip('hoantac', ic('undo-2') + ' ' + esc(t('coding.chip_undo'))), levelChip);
		return parts.join('');
	};

	// ------------------------------------------------------------------ page frame

	/** The page reuses the `.chatpage*` classes of the Chat page as they are. Their layout rules
	 *  (column widths, min-heights, folding, the phone drawer) live in console.js
	 *  `_injectChatCss`, which renderCoding runs first; a second class set would drift away from
	 *  those rules at the first edit. */
	const pageFrame = (listLabel) =>
		[
			'<div class="chatpage" id="cdPage">',
			'<aside class="chatpage-side" id="cdSide"></aside>',
			'<div class="chatpage-main">',
			'<div class="chatpage-bar">',
			// Phone only, as on the Chat page: opens the conversation drawer. On a computer the
			// column folds with the button in its own corner.
			`<button class="cp-ico-btn cp-side-toggle" type="button" id="cdLeftBtn" title="${listLabel}"`,
			` aria-label="${listLabel}">${ic('panel-left')}</button>`,
			// Name of the open conversation (sessions-ui.js renderTitle).
			'<span class="cp-conv-host"></span>',
			// The Chat page's project chip lands here; without this host NaotaChatSide.chip()
			// has nowhere to draw.
			'<span class="proj-chip-host"></span>',
			// Errors have a slot of their own, so redrawing the chips cannot wipe them.
			'<small class="cd-err ws-err" id="cdErr" role="status"></small>',
			'</div>',
			// The chip row on a narrow screen. A phone hides #modelBar entirely
			// (`.model-bar{display:none}` in console.css), and a row left inside it is invisible,
			// taking the folder and level controls with it. Measured at 390px wide.
			'<div class="cd-chips-hep" id="cdChipsHep"></div>',
			'<div class="chatpage-slot" id="cdSlot"></div>',
			// Where the editor opens a file picked in the Folder tab or from the open-file chip.
			// `data-ne-host` is the marker console.js _borrowNoteEditor looks for: without it a
			// click on a file silently opens nothing.
			'<div class="chatpage-edit" id="cdEdit" data-ne-host></div>',
			'</div>',
			'</div>',
		].join('');

	const render = async (host, opts) => {
		S.el = host;
		active = true;
		rememberPreviousSession();
		host.innerHTML = pageFrame(esc(t('coding.toggle_list')));
		if (opts && opts.borrow) opts.borrow(host.querySelector('#cdSlot'));
		const page = host.querySelector('#cdPage');
		// Fold or open the left column through console.js's own helper. A home-made toggle only
		// knew the desktop class `side-thu`, so on a phone the history button did nothing (the
		// column stayed at x = -315 after the tap) and none of the closing paths existed.
		host.querySelector('#cdLeftBtn').onclick = W.NaotaNeoCotTrai
			? W.NaotaNeoCotTrai(page, host.querySelector('#cdSide'), host.querySelector('#cdSlot'))
			: function () {
					page.classList.toggle('side-thu');
				};
		await loadChannel();
		mountSideColumn(host);
		watchNarrowScreen();
		// The composer chip pins or unpins the working folder: reload the git chips.
		W.addEventListener('naota:pinned-folder-changed', onPinnedFolder);
		wrapSessionOpen();
		await moPhienDau();
	};

	/** The left column is the Chat page's own history column, filtered to the Coding channel.
	 *  `onNew` must be given: the default "new conversation" opens an ordinary chat, which runs in
	 *  no folder at all. The fold and unfold pair is added after mount, which rewrites the column. */
	const mountSideColumn = (host) => {
		if (!W.NaotaChatSide || !W.NaotaChatSide.mount) return;
		W.NaotaChatSide.mount(host.querySelector('#cdSide'), { kenh: S.kenh, onNew: moPhienMoi });
		if (W.NaotaSideFoldButtons)
			W.NaotaSideFoldButtons(host.querySelector('#cdPage'), host.querySelector('#cdSide'));
		quietly(() => W.NaotaChatSide.chip());
	};

	/** Turning the phone or dragging the window across 860px moves the chip row between
	 *  #modelBar and its own row. Without this, after a turn the row sits in a hidden node. */
	const watchNarrowScreen = () => {
		try {
			_mqChip = W.matchMedia('(max-width: 860px)');
			_mqChipFn = () => active && drawChips();
			_mqChip.addEventListener('change', _mqChipFn);
		} catch (err) {
			_mqChip = null;
		}
	};

	const onPinnedFolder = (event) => {
		const detail = (event && event.detail) || {};
		if (active && detail.sid && detail.sid === sid()) loadBinding(detail.sid);
	};

	/** While this page is open, wrap `NaotaSessions.open`. A click in the history column calls it
	 *  directly and nothing tells this file, so the chips would keep describing the previous
	 *  session (wrong folder, wrong level). The original is put back when the page is left. */
	const wrapSessionOpen = () => {
		if (!W.NaotaSessions || originalOpen) return;
		originalOpen = W.NaotaSessions.open;
		W.NaotaSessions.open = function (id) {
			const opening = originalOpen.apply(W.NaotaSessions, arguments);
			if (id) S.codingSids[id] = 1;
			if (id)
				Promise.resolve(opening).then(
					() => void loadBinding(id),
					() => {},
				);
			return opening;
		};
	};

	const unwrapSessionOpen = () => {
		if (originalOpen && W.NaotaSessions) W.NaotaSessions.open = originalOpen;
		originalOpen = null;
	};

	const leave = () => {
		closeUndoPanel();
		active = false;
		closeMenu();
		detach(document.getElementById('cdChips'));
		unwrapSessionOpen();
		handBackChat();
		// Stop listening for good: otherwise every turn of the phone redraws a page that is
		// gone, and each visit stacks one more listener.
		quietly(() => _mqChip && _mqChipFn && _mqChip.removeEventListener('change', _mqChipFn));
		_mqChip = _mqChipFn = null;
		W.removeEventListener('naota:pinned-folder-changed', onPinnedFolder);
	};

	// ------------------------------------------------------------------ sessions

	// One row of /coding/sessions carries the channel name, far lighter than the folder registry.
	const loadChannel = async () => {
		const r = await api('/coding/sessions?brain=' + encodeURIComponent(brain()) + '&limit=1');
		if (active && r && r.kenh) S.kenh = r.kenh;
	};

	/** Open the latest Coding session so the page can be typed in at once, or create one when
	 *  there is none. The history column loads its own list. */
	const moPhienDau = async () => {
		const query = new URLSearchParams({ brain: brain(), limit: '1' });
		const latest = await api('/coding/sessions?' + query);
		if (!active) return;
		const ds = (latest && latest.phien) || [];
		if (ds.length) await moPhien(ds[0].id);
		else await moPhienMoi();
	};

	const isCodingSession = (id) => Boolean(id && S.codingSids[id]);

	const rememberPreviousSession = () =>
		quietly(() => {
			const current = W.NaotaSessions && W.NaotaSessions.current();
			if (current && !isCodingSession(current)) S.previousSid = current;
		});

	/** Leaving the page hands the chat box back to the brain's own conversation. Otherwise the
	 *  next message typed on the Chat page lands in a Coding session and runs in a folder instead
	 *  of the brain (the Team page had this bug and fixed it the same way). */
	const handBackChat = () => {
		const sessions = W.NaotaSessions;
		if (!sessions) return;
		const current = sessions.current();
		const untouched = !isCodingSession(current) && current === S.previousSid;
		if (!current || untouched) return;
		sessions.new();
		const previous = S.previousSid;
		if (previous && previous !== current && !isCodingSession(previous))
			quietly(() => sessions.open(previous));
	};

	const moPhien = async (id) => {
		if (!id) return false;
		const ticket = ++openTicket;
		const still = () => active && ticket === openTicket;
		try {
			S.codingSids[id] = 1;
			if (W.NaotaSessions) await W.NaotaSessions.open(id, still);
			if (still()) await loadBinding(id);
			return still() ? true : false;
		} catch (err) {
			if (still()) veLoi(t('coding.err_session'));
			return false;
		}
	};

	const moPhienMoi = async () => {
		const ticket = ++openTicket;
		try {
			// A project picked in the history column hosts the new chat, as on the Chat page.
			const projects = W.NaotaProjects;
			const projectId = projects && projects.forChannel ? projects.forChannel(S.kenh) : '';
			const created = await api('/sessions/new', {
				method: 'POST',
				body: formOf({ brain: brain(), channel: S.kenh, project_id: projectId || '' }),
			});
			if (!active || ticket !== openTicket) return false;
			if (!created || !created.id) {
				// The server's wording is about internal data shapes and skips the dictionary:
				// it goes to the console for whoever debugs, the screen gets our own sentence.
				quietly(() => console.warn('POST /sessions/new:', created && created.error));
				throw new Error('session');
			}
			S.codingSids[created.id] = 1;
			if (W.NaotaSessions) await W.NaotaSessions.open(created.id);
			await loadBinding(created.id);
			// The history column draws itself; ask it to, never keep a second list here.
			refreshSide();
			return true;
		} catch (err) {
			veLoi(t('coding.err_session'));
			return false;
		}
	};

	// Errors land in #cdErr in the page bar; an empty message clears it.
	function veLoi(msg) {
		const slot = S.el && S.el.querySelector('#cdErr');
		if (slot) slot.textContent = msg || '';
	}

	const loadBinding = async (id) => {
		const reply = (await api(sessionPath(id))) || {};
		if (!active) return;
		S.binding = reply.rang_buoc || {};
		// The MAIN folder: the engine stands there and git runs there.
		S.folder = reply.thu_muc || null;
		S.folders = reply.thu_muc_ds || (S.folder ? [S.folder] : []);
		S.cwd = reply.cwd || '';
		S.checkpoints = reply.diem_hoi || [];
		veLoi('');
		drawChips();
	};

	// ------------------------------------------------------------------ context chips

	/** Where the chip row goes, decided again at every draw because the screen can turn.
	 *  Computer: first in #modelBar, so one line reads folder, branch, worktree, checkpoint,
	 *  level, model. Phone: this page's own row, since #modelBar is hidden there. */
	function hocChip() {
		const narrow = W.matchMedia && W.matchMedia('(max-width: 860px)').matches;
		if (narrow) return S.el && S.el.querySelector('#cdChipsHep');
		return document.getElementById('modelBar');
	}

	const newChipRow = (bar) => {
		const created = document.createElement('div');
		created.id = 'cdChips';
		created.className = 'cd-chips';
		bar.prepend(created);
		return created;
	};

	const drawChips = () => {
		const bar = hocChip();
		if (!bar) return;
		let row = document.getElementById('cdChips');
		// A row that sits on the other side (the screen turned) is moved, never doubled.
		if (row && row.parentElement !== bar) row.remove();
		if (!row || row.parentElement !== bar) row = newChipRow(bar);
		const settings = S.binding || {};
		row.innerHTML = chipHtml(
			{ nhanh: settings.nhanh, worktree: settings.worktree, muc_quyen: settings.muc_quyen },
			S.folder,
		);
		row.querySelectorAll('[data-cd]').forEach((button) => {
			button.onclick = () => onChip(button.dataset.cd, button);
		});
	};

	const saveBinding = async (fields) => {
		const id = sid();
		if (!id) return;
		const reply = await api(sessionPath(id), { method: 'POST', body: formOf(fields) });
		if (reply && reply.error) return void veLoi(reply.error);
		await loadBinding(id);
		refreshSide();
	};

	const branchMenu = (node) => {
		const branches = (S.folder && S.folder.nhanh_ds) || [];
		if (branches.length)
			menu(
				node,
				branches.map((name) => ({ label: name, run: () => saveBinding({ nhanh: name }) })),
			);
	};

	// Each level comes with a line saying what it allows: from the bare names one has to guess
	// whether "Tự động" pushes, and a wrong guess here costs real work.
	const levelMenu = (node) =>
		menu(
			node,
			LEVELS.map((level) => ({
				label: levelLabel(level),
				note: t(LEVEL_NOTE[level]),
				selected: (S.binding.muc_quyen || 'auto') === level,
				run: () => saveBinding({ muc_quyen: level }),
			})),
		);

	const toggleWorktree = () =>
		saveBinding({ worktree: (S.binding.worktree || '').trim() ? '0' : '1' });

	const CHIP_ACTIONS = {
		nhanh: branchMenu,
		worktree: toggleWorktree,
		quyen: levelMenu,
		diemhoi: (node) => checkpointMenu(node),
		hoantac: (node) => undoMenu(node),
	};
	const onChip = (kind, node) => {
		const action = Object.prototype.hasOwnProperty.call(CHIP_ACTIONS, kind) && CHIP_ACTIONS[kind];
		if (action) action(node);
	};

	// ------------------------------------------------------------------ undo (coding_checkpoint.py)

	const stampText = (seconds) =>
		quietly(() => new Date(Number(seconds) * 1000).toLocaleString(), String(seconds || ''));
	const undoEntry = (mark) => t('coding.undo_item', { gio: stampText(mark.luc) });

	const undoMenu = async (node) => {
		const reply = await api(sessionPath(sid(), '/undo'));
		const marks = (reply && reply.moc) || [];
		const items = marks.length
			? marks.map((mark) => ({
					label: undoEntry(mark),
					note: mark.ly_do || '',
					run: () => void openUndoPanel(mark),
				}))
			: [{ label: t('coding.undo_empty'), note: t('coding.undo_empty_note') }];
		menu(node, items);
	};

	const STATUS_LABEL = {
		A: 'coding.undo_st_added',
		M: 'coding.undo_st_modified',
		D: 'coding.undo_st_deleted',
	};

	const onUndoKey = (event) => event.key === 'Escape' && closeUndoPanel();
	const closeUndoPanel = () => {
		detach(document.getElementById('cdUndo'));
		document.removeEventListener('keydown', onUndoKey);
	};

	const undoFilesHtml = (files) =>
		`<p class="cd-undo-note">${esc(t('coding.undo_note'))}</p><ul class="cd-undo-list">` +
		files
			.map(
				(entry, index) =>
					'<li><div class="cd-undo-row">' +
					`<span class="cd-undo-st st-${esc(entry.trang_thai)}">` +
					esc(t(STATUS_LABEL[entry.trang_thai] || STATUS_LABEL.M)) +
					`</span><code>${esc(entry.file)}</code>` +
					`<button type="button" data-diff="${index}">${esc(t('coding.undo_diff'))}</button>` +
					'</div><pre class="cd-undo-diff" hidden></pre></li>',
			)
			.join('') +
		'</ul><div class="cd-undo-act"><button type="button" class="cd-undo-go">' +
		esc(t('coding.undo_restore')) +
		'</button></div><div class="cd-undo-kq"></div>';

	const restoredHtml = (outcome) => {
		const restored = ((outcome && outcome.da_tra) || []).length;
		const kept = (outcome && outcome.giu_nguyen) || [];
		const keptList = kept.map((path) => `<li><code>${esc(path)}</code></li>`).join('');
		const keptPart = kept.length ? `<p>${esc(t('coding.undo_kept'))}</p><ul>${keptList}</ul>` : '';
		return `<p>${esc(t('coding.undo_done', { n: restored }))}</p>` + keptPart;
	};

	const undoPanelHtml = (mark) =>
		'<div class="cd-undo-box" role="dialog" aria-modal="true"><div class="cd-undo-head"><b>' +
		esc(t('coding.undo_title', { gio: stampText(mark.luc) })) +
		`</b><button type="button" class="cd-undo-x" aria-label="${esc(t('coding.undo_close'))}">` +
		ic('x') +
		`</button></div><div class="cd-undo-body">${esc(t('coding.undo_loading'))}</div></div>`;

	// One file's diff, folded back on a second click.
	const toggleDiff = async (button, files, url) => {
		const entry = files[Number(button.dataset.diff)];
		const pre = button.closest('li').querySelector('pre');
		if (!pre.hidden) return void (pre.hidden = true);
		pre.hidden = false;
		pre.textContent = t('coding.undo_loading');
		const diff = await api(url + '?file=' + encodeURIComponent(entry.file));
		pre.textContent = (diff && (diff.diff || diff.error)) || t('coding.undo_no_diff');
	};

	const restoreSnapshot = async (body, url, restoreButton) => {
		if (!W.confirm(t('coding.undo_confirm'))) return;
		const status = body.querySelector('.cd-undo-kq');
		status.textContent = t('coding.undo_loading');
		const outcome = await api(url, { method: 'POST', body: formOf({}) });
		if (outcome && outcome.error) return void (status.textContent = outcome.error);
		status.innerHTML = restoredHtml(outcome);
		restoreButton.disabled = true;
	};

	const openUndoPanel = async (mark) => {
		closeUndoPanel();
		const url = sessionPath(sid(), '/undo/' + encodeURIComponent(mark.id));
		const overlay = document.createElement('div');
		overlay.className = 'cd-undo';
		overlay.id = 'cdUndo';
		overlay.innerHTML = undoPanelHtml(mark);
		document.body.appendChild(overlay);
		overlay.onclick = (event) => event.target === overlay && closeUndoPanel();
		overlay.querySelector('.cd-undo-x').onclick = closeUndoPanel;
		document.addEventListener('keydown', onUndoKey);
		const body = overlay.querySelector('.cd-undo-body');
		const listing = await api(url);
		const files = (listing && listing.file) || [];
		if (listing && listing.error) body.textContent = listing.error;
		else if (!files.length) body.textContent = t('coding.undo_nothing');
		else {
			body.innerHTML = undoFilesHtml(files);
			body.querySelectorAll('[data-diff]').forEach((button) => {
				button.onclick = () => toggleDiff(button, files, url);
			});
			const restoreButton = body.querySelector('.cd-undo-go');
			restoreButton.onclick = () => restoreSnapshot(body, url, restoreButton);
		}
	};

	// ------------------------------------------------------------------ git checkpoints

	const afterGitAction = async (reply) =>
		reply && reply.error ? veLoi(reply.error) : await loadBinding(sid());

	// `git reset --hard` neither asks nor can be undone, so the question is asked here.
	const rollbackItem = (point) => ({
		label: t('coding.ckpt_back', { tag: point.tag }),
		danger: true,
		run: async () => {
			if (!W.confirm(t('coding.ckpt_confirm', { tag: point.tag }))) return;
			const form = formOf({ tag: point.tag });
			await afterGitAction(
				await api(sessionPath(sid(), '/rollback'), { method: 'POST', body: form }),
			);
		},
	});

	const checkpointMenu = (node) => {
		const makeItem = {
			label: t('coding.ckpt_make'),
			run: async () =>
				afterGitAction(await api(sessionPath(sid(), '/checkpoint'), { method: 'POST' })),
		};
		menu(node, [makeItem, ...[...S.checkpoints].reverse().map(rollbackItem)]);
	};

	// ------------------------------------------------------------------ chip pop-up menu

	const menuItemHtml = (item, index) => {
		const state = (item.selected ? 'on ' : '') + (item.danger ? 'nguy' : '');
		const note = item.note ? `<small>${esc(item.note)}</small>` : '';
		return `<button type="button" data-i="${index}" class="${state}"><span>${esc(item.label)}${note}</span></button>`;
	};

	/** Put the menu in the space that is really free around the chip: above by preference, below
	 *  when above is too tight, with its height cut to the space so it scrolls instead of
	 *  spilling. The ceiling is the bottom of the header, not the screen edge: on a phone the chip
	 *  row sits right under the header, and a menu opening into it covered the model chip. */
	const placeMenu = (box, chipRect) => {
		const viewport = W.visualViewport;
		// With the keyboard open the real bottom is the bottom of the visible area.
		const floor = viewport ? viewport.offsetTop + viewport.height : W.innerHeight || 800;
		const header = document.querySelector('.hud-top');
		const headerRect = header && header.getBoundingClientRect();
		const clearsHeader = headerRect && headerRect.height && headerRect.bottom < chipRect.top;
		const ceiling = clearsHeader ? Math.max(8, headerRect.bottom + 6) : 8;
		const above = Math.max(0, chipRect.top - ceiling - 6);
		const below = Math.max(0, floor - chipRect.bottom - 14);
		const upward = box.offsetHeight <= above || above >= below;
		box.style.maxHeight = Math.max(160, upward ? above : below) + 'px';
		const height = box.offsetHeight;
		const widest = (W.innerWidth || 1200) - box.offsetWidth - 8;
		box.style.left = Math.max(8, Math.min(chipRect.left, widest)) + 'px';
		const top = upward
			? Math.max(ceiling, chipRect.top - height - 6)
			: Math.min(chipRect.bottom + 6, Math.max(ceiling, floor - height - 8));
		box.style.top = top + 'px';
	};

	const menu = (anchor, items) => {
		closeMenu();
		const box = document.createElement('div');
		box.className = 'cd-menu';
		box.id = 'cdMenu';
		box.innerHTML = items.map(menuItemHtml).join('');
		document.body.appendChild(box);
		placeMenu(box, anchor.getBoundingClientRect());
		box.querySelectorAll('[data-i]').forEach((button) => {
			button.onclick = () => {
				const picked = items[Number(button.dataset.i)];
				closeMenu();
				if (picked && picked.run) picked.run();
			};
		});
		// A click outside closes it. The listener is remembered so it can be removed: clicks in
		// the menu do not reach document, so a stale one would close the next menu by mistake.
		dropOutsideCloser();
		outsideCloser = () => closeMenu();
		setTimeout(() => {
			if (outsideCloser) document.addEventListener('click', outsideCloser, { once: true });
		}, 0);
	};

	const dropOutsideCloser = () => {
		if (!outsideCloser) return;
		document.removeEventListener('click', outsideCloser, { once: true });
		outsideCloser = null;
	};

	const closeMenu = () => {
		dropOutsideCloser();
		detach(document.getElementById('cdMenu'));
	};

	// ------------------------------------------------------------------ undo in every chat box

	/** Every owner chat box has a terminal and restore points, not only the Code page. There the
	 *  Undo chip opens the panel; the other chat boxes get an entry in the composer "+" menu that
	 *  opens the same panel for the session in front. */
	const undoSubmenu = () => {
		const id = sid();
		const asEntries = (reply) =>
			((reply && reply.moc) || []).map((mark) => ({
				label: undoEntry(mark),
				hint: mark.ly_do || '',
				run: () => void openUndoPanel(mark),
			}));
		return id ? api(sessionPath(id, '/undo')).then(asEntries, () => []) : Promise.resolve([]);
	};

	const registerComposerUndo = () => {
		const composerMenu = W.NaotaComposerMenu;
		if (!composerMenu || !composerMenu.register) return;
		composerMenu.register({
			id: 'undo',
			order: 25,
			icon: ic('undo-2'),
			label: 'cp.undo',
			emptyKey: 'coding.undo_empty',
			submenu: undoSubmenu,
		});
	};

	if (typeof document !== 'undefined' && document.readyState === 'loading')
		document.addEventListener('DOMContentLoaded', registerComposerUndo);
	else if (typeof document !== 'undefined') registerComposerUndo();

	W.NaotaCoding = { render, roi: leave, chipHtml };
	if (typeof module !== 'undefined' && module.exports) module.exports = { chipHtml };
})();
