/* ui-actions.js - phía trình duyệt của tool naota_ui (Voice V1, spec mục 6).

   Khi model gọi naota_ui, server đẩy xuống /ws một frame
   {"type":"ui_action","id","action","target","session_id"}. Ở đây ta:
   1. kiểm lại target (trình duyệt là bên làm thật, nên không tin server mù quáng);
   2. làm việc đó bằng các hàm dashboard có sẵn (NaotaNav, NaotaOpenVaultPath, NaotaTasks...);
   3. trả {"action":"ui_result","id","ok","detail"} để tool trả lời model ngay trong lượt.

   Frame ghi session_id của phiên khác với phiên tab này đang xem thì trả skipped=true để
   server chờ tab đúng phiên. Frame không ghi session_id thì tab nào cũng làm.

   validate() là hàm thuần, test node nạp thẳng file này để gọi. */
(function () {
	'use strict';

	// Trùng danh sách RAIL_ITEMS (console.js) và PAGES (server/ui_targets.py).
	const PAGES = [
		'home',
		'chat',
		'settings',
		'workspace',
		'teams',
		'skills',
		'chatbots',
		'conversations',
		'files',
		'terminal',
		'coding',
		'browser',
		'tasks',
		'webhooks',
		'learn',
		'office',
		'models',
		'channels',
		'mcp',
		'plugins',
		'packs',
		'logs',
		'account',
		'usage',
		'logins',
		'pet',
		'share',
	];
	// Nhóm gập/mở trên thanh bên, trùng RAIL_GROUPS (console.js) và GROUPS (ui_targets.py).
	// Mở nhóm là để người dùng nhìn bên trong có gì, chưa phải chọn trang.
	const GROUPS = ['bo_nao', 'nang_luc', 'viec', 'ket_noi', 'nang_cao', 'he_thong'];
	const ACTIONS = ['open_page', 'open_file', 'open_task', 'scroll', 'open_group', 'sidebar'];
	// Trùng SCROLL_TARGETS (ui_targets.py). `top`/`bottom` để trình duyệt tự chọn khung: chỉ nó
	// biết lúc này đang mở trang nào và trang đó có cuộn được không.
	const SCROLLS = ['top', 'bottom', 'page_top', 'page_bottom', 'chat_top', 'chat_bottom'];

	// Tên cũ vẫn còn trong lệnh đã lưu hay trong trí nhớ model.
	const OLD_PAGE_IDS = { kanban: 'tasks', selfimprove: 'tasks' };
	const OLD_GROUP_IDS = { code: 'nang_cao' };

	// Hàm rào dịch. Dưới node không có biến `window` (đọc thẳng là ReferenceError) nên phải hỏi
	// bằng typeof; khi đó tra vi.json để câu lỗi gửi về model vẫn là chữ thật, không phải mã khoá.
	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		let text = key;
		// Trình duyệt cũ không có window.t lẫn require: giữ nguyên mã khoá.
		try {
			text = require('./i18n/vi.json')[key] || key;
		} catch {}
		return String(text).replace(/\{(\w+)\}/g, (hole, name) =>
			vars && vars[name] != null ? String(vars[name]) : hole,
		);
	}

	const reject = (error) => ({ ok: false, error: error });

	// Đường dẫn phải nằm trong bộ não: không gốc tuyệt đối, không ổ đĩa, không scheme, không "..".
	const isRelativeVaultPath = (path) =>
		!/^[/~]/.test(path) &&
		!/^[a-zA-Z]:/.test(path) &&
		!/^[a-z]+:\/\//i.test(path) &&
		!path.split('/').includes('..');

	// Trả lỗi (đối tượng) hoặc target đã chuẩn hoá (chuỗi).
	const CHECKERS = {
		open_page(target) {
			const page = OLD_PAGE_IDS[target] || target;
			return PAGES.includes(page) ? page : reject(tw('ui.err_page', { page: page }));
		},
		open_file(target) {
			const path = target.replace(/\\/g, '/');
			if (!path) return reject(tw('ui.err_no_path'));
			if (!isRelativeVaultPath(path)) return reject(tw('ui.err_path_relative'));
			return path.replace(/^\.\//, '');
		},
		open_task(target) {
			return /^[\w.\-:]+$/.test(target) ? target : reject(tw('ui.err_task_id'));
		},
		scroll(target) {
			return SCROLLS.includes(target)
				? target
				: reject(tw('ui.err_scroll', { list: SCROLLS.join(', ') }));
		},
		open_group(target) {
			const group = OLD_GROUP_IDS[target] || target;
			return GROUPS.includes(group) ? group : reject(tw('ui.err_group', { group: group }));
		},
		sidebar(target) {
			return target === 'open' || target === 'close' ? target : reject(tw('ui.err_sidebar'));
		},
	};

	function validate(frame) {
		const input = frame || {};
		const action = String(input.action || '');
		if (!ACTIONS.includes(action)) return reject(tw('ui.err_action', { action: action }));
		const checked = CHECKERS[action](String(input.target || '').trim());
		if (typeof checked !== 'string') return checked;
		return { ok: true, action: action, target: checked };
	}

	if (typeof module !== 'undefined' && module.exports) {
		module.exports = { validate: validate, PAGES: PAGES, GROUPS: GROUPS, SCROLLS: SCROLLS };
	}
	// Dưới node chỉ cần phần kiểm ở trên.
	if (typeof document === 'undefined') return;

	const wait = (ms) => new Promise((resume) => setTimeout(resume, ms));
	const done = (detail) => ({ ok: true, detail: detail || '' });
	const failed = (detail) => ({ ok: false, detail: detail });

	// Một hàm của NaotaNav đã gắn đúng `this`, hoặc null khi trang chưa dựng xong thanh điều hướng.
	const navFn = (name) => {
		const nav = window.NaotaNav;
		return nav && typeof nav[name] === 'function' ? nav[name].bind(nav) : null;
	};

	function canScroll(node) {
		if (!node || node.scrollHeight - node.clientHeight <= 4) return false;
		let overflow;
		try {
			overflow = window.getComputedStyle(node).overflowY;
		} catch (e) {
			overflow = 'auto';
		}
		return ['auto', 'scroll', 'overlay'].includes(overflow);
	}

	/* Khung cuộn của trang nội dung đang mở, null khi đang ở cockpit hay trang không cuộn được.
	   (BUG-001: trước kia "cuộn xuống" luôn nhắm #chatArea, nên ở trang Tự học hay Việc định kỳ
	   danh sách đứng im.) Mặc định là #cviewBody. Trang dán sát mép (.cview-flush: Terminal,
	   trình sửa file) tắt cuộn ở đó và cuộn bên trong, nên ta lấy khung con cuộn được cao nhất,
	   tức khung chính, không phải một danh sách nhỏ. */
	function pageScroller() {
		const view = document.getElementById('cview');
		if (!view || view.getClientRects().length === 0) return null;
		const body = document.getElementById('cviewBody');
		if (canScroll(body)) return body;
		let tallest = null;
		for (const node of (body || view).querySelectorAll('*')) {
			if (!canScroll(node) || node.getClientRects().length === 0) continue;
			if (tallest === null || node.clientHeight > tallest.clientHeight) tallest = node;
		}
		return tallest;
	}

	// Chọn khung cần cuộn theo phạm vi: trả [khung, tên hiện cho model] hoặc [null, ''].
	function pickScroller(scope) {
		const chatArea = document.getElementById('chatArea');
		if (scope !== 'chat') {
			const page = pageScroller();
			// Trang "Trò chuyện" đặt chính #chatArea vào khung nội dung (chat-zoom.js), nên khung
			// vừa tìm có thể chính là khung chat: gọi đúng tên của nó.
			if (page) return [page, tw(page === chatArea ? 'ui.scroll_chat' : 'ui.scroll_page')];
		}
		if (scope !== 'page' && canScroll(chatArea)) return [chatArea, tw('ui.scroll_chat')];
		return [null, ''];
	}

	function scrollTo(target) {
		const toTop = target.includes('top');
		let scope = 'auto';
		if (target.startsWith('page')) scope = 'page';
		else if (target.startsWith('chat')) scope = 'chat';
		const [box, label] = pickScroller(scope);
		if (!box) {
			if (scope === 'page') return failed(tw('ui.scroll_no_page'));
			// Không khung nào cuộn được (màn hẹp, cả trang một dải dọc): cuộn chính tài liệu.
			const y = toTop ? 0 : document.body.scrollHeight;
			window.scrollTo({ top: y, behavior: 'smooth' });
			return done(tw('ui.scroll_window'));
		}
		const y = toTop ? 0 : box.scrollHeight;
		try {
			box.scrollTo({ top: y, behavior: 'smooth' });
		} catch (e) {
			box.scrollTop = y;
		}
		return done(label);
	}

	async function openTask(id) {
		const go = navFn('go');
		if (go) go('tasks');
		// Việc Kanban nằm ở trang Nhiệm vụ (tasks.js nạp lười): chờ nó có dữ liệu, tối đa ~3 giây.
		for (let tries = 0; tries < 30; tries++) {
			const board = window.NaotaTasks;
			if (board && typeof board.ready === 'function' && board.ready()) {
				// show() ném lỗi thì coi như không thấy việc đó.
				let found = false;
				try {
					found = await board.show(id);
				} catch {}
				return found ? done() : failed(tw('ui.err_task_missing'));
			}
			await wait(100);
		}
		return failed(tw('ui.err_kanban_slow'));
	}

	const RUNNERS = {
		open_page(target) {
			const go = navFn('go');
			if (!go) return failed(tw('ui.err_nav_not_ready'));
			go(target);
			return done();
		},
		open_file(target) {
			const opener = [window.NaotaOpenVaultPath, window.NaotaEditFile].find(
				(fn) => typeof fn === 'function',
			);
			if (!opener) return failed(tw('ui.err_opener_not_ready'));
			opener.call(window, target);
			return done();
		},
		open_task: openTask,
		open_group(target) {
			const openGroup = navFn('openGroup');
			if (!openGroup) return failed(tw('ui.err_nav_not_ready'));
			return openGroup(target) ? done() : failed(tw('ui.err_group_missing'));
		},
		sidebar(target) {
			const setCollapsed = navFn('setCollapsed');
			if (!setCollapsed) return failed(tw('ui.err_nav_not_ready'));
			setCollapsed(target === 'close');
			return done();
		},
		scroll: scrollTo,
	};

	const execute = async (command) =>
		Object.hasOwn(RUNNERS, command.action)
			? RUNNERS[command.action](command.target)
			: failed(tw('ui.err_unsupported'));

	// Socket đang đóng thì bỏ qua: server sẽ hết giờ chờ và tự báo.
	function reply(payload) {
		try {
			if (typeof window.NaotaWsSend === 'function') window.NaotaWsSend(payload);
		} catch {}
	}

	function viewingSession() {
		try {
			return (window.NaotaSessions && window.NaotaSessions.current()) || '';
		} catch (e) {
			return '';
		}
	}

	async function handle(frame) {
		const input = frame || {};
		const id = String(input.id || '');
		if (!id) return;
		const forSession = String(input.session_id || '');
		if (forSession && forSession !== viewingSession())
			return reply({ action: 'ui_result', id: id, ok: false, skipped: true, detail: '' });
		const command = validate(input);
		if (!command.ok)
			return reply({ action: 'ui_result', id: id, ok: false, detail: command.error });
		let outcome;
		try {
			outcome = await execute(command);
		} catch (e) {
			outcome = { ok: false, detail: String((e && e.message) || e) };
		}
		reply({ action: 'ui_result', id: id, ok: Boolean(outcome.ok), detail: outcome.detail || '' });
		// Lỗi của người nghe onDone không được làm hỏng kết quả đã gửi.
		try {
			const hooks = window.NaotaUiActions;
			if (hooks && typeof hooks.onDone === 'function') hooks.onDone(command, outcome);
		} catch {}
	}

	window.NaotaUiActions = {
		validate: validate,
		handle: handle,
		PAGES: PAGES,
		GROUPS: GROUPS,
		onDone: null,
	};
})();
