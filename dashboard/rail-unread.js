// rail-unread.js: chấm đỏ trên thanh menu bên (chủ, 19/11/2026): "trả lời của đối tác, chat và team
// không cần thông báo, một chấm đỏ trên menu là đủ, giống chấm đã có ở thư mục chat". Chat, Đối tác
// và Team mỗi mục có một chấm khi ở đó còn thứ chưa đọc; cái chuông chỉ giữ những gì cần đến chủ.
//
// Số đếm lấy từ máy chủ, nơi đã biết cái gì chưa đọc: GET /sessions/unread-summary (chat của trang
// Chat, chat đối tác và workflow) và GET /teams/unread (team có tin từ lần chủ đọc gần nhất). Làm mới
// lúc trang tải, khi một chat hay team đổi (các sự kiện app.js phát), khi quay lại tab, và mỗi phút
// một lần cho chắc.
(() => {
	const CHANGE_EVENTS = [
		'naota:session-read',
		'naota:agent-read',
		'naota:team-event',
		'naota:chat-activity',
	];
	// Trang mà đang xem thì chính mục đó không cần chấm; riêng hai mục này vẫn giữ chấm.
	const KEEP_DOT_WHILE_OPEN = new Set(['workspace', 'teams']);

	let pendingTimer = null;
	let inFlight = false;
	let lastRunning = '';

	const safely = (read, fallback) => {
		try {
			return read() || fallback;
		} catch (_unavailable) {
			return fallback;
		}
	};
	const currentBrain = () =>
		safely(() => window.NaotaSessions && window.NaotaSessions.brain(), 'brain');
	const navStore = () =>
		safely(() => window.Alpine && window.Alpine.store && window.Alpine.store('nav'), null);
	// Chat còn đang chạy hay đang mở trên màn hình thì chưa tính là chưa đọc (unreadSkipQuery của
	// sessions-ui.js, chủ 20/11/2026).
	const skipQuery = () =>
		safely(() => {
			const side = window.NaotaChatSide;
			return side && side.unreadSkipQuery && side.unreadSkipQuery();
		}, '');
	const isVisible = () => document.visibilityState === 'visible';

	const fetchJson = (url) =>
		fetch(url, { cache: 'no-store' })
			.then((reply) => (reply.ok ? reply.json() : null))
			.catch(() => null);

	function applyCounts(nav, summary, teams) {
		const next = {
			chat: Number(summary.chat) > 0,
			workspace: Number(summary.workspace) > 0,
			teams: Number(teams.teams) > 0,
		};
		// Chủ đang đọc chính trang trên màn hình: không chấm ở đúng mục đó.
		const page = nav.active;
		if (isVisible() && page && next[page] && !KEEP_DOT_WHILE_OPEN.has(page)) next[page] = false;
		const shown = nav.unread || {};
		const changed = ['chat', 'workspace', 'teams'].some((key) => shown[key] !== next[key]);
		if (changed) nav.unread = next;
	}

	function refresh() {
		if (inFlight) return;
		const nav = navStore();
		if (!nav) return;
		inFlight = true;
		const brain = encodeURIComponent(currentBrain());
		const requests = [
			fetchJson(`/sessions/unread-summary?brain=${brain}${skipQuery()}`),
			fetchJson(`/teams/unread?brain=${brain}`),
		];
		Promise.all(requests).then(([summary, teams]) => {
			inFlight = false;
			applyCounts(nav, summary || {}, teams || {});
		});
	}

	// Một câu trả lời có thể bắn nhiều sự kiện: gộp lại thành một lần hỏi.
	function soon(ms) {
		clearTimeout(pendingTimer);
		pendingTimer = setTimeout(refresh, ms == null ? 600 : ms);
	}

	for (const name of CHANGE_EVENTS) window.addEventListener(name, () => soon());
	// Lượt chat vừa xong có thể để lại câu trả lời chưa đọc mà lúc nó chạy bị bỏ qua: đếm lại khi tập
	// các chat đang chạy đổi (naota:chat-turn bắn ở mọi bước, nên so tập chứ không so sự kiện).
	window.addEventListener('naota:chat-turn', () => {
		const running = safely(
			() => (window.NaotaRunning ? Array.from(window.NaotaRunning).sort().join(',') : ''),
			'',
		);
		if (running === lastRunning) return;
		lastRunning = running;
		soon();
	});
	document.addEventListener('visibilitychange', () => {
		if (isVisible()) soon(200);
	});
	document.addEventListener('change', (event) => {
		if (event.target && event.target.id === 'graphSource') soon(800);
	});
	document.addEventListener('alpine:initialized', () => soon(300));
	setInterval(() => {
		if (isVisible()) refresh();
	}, 60000);
	soon(1500);

	window.NaotaRailUnread = { refresh };
})();
