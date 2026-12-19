// chat-search-jump.js: bấm một kết quả tìm trong lịch sử chat thì mở chat ngay tại tin khớp.
//
// Trước đây bấm kết quả là mở chat ở tin mới nhất; chat dài thì tin khớp nằm tít phía trên, chủ
// phải tự cuộn đi tìm. /sessions/search vốn đã trả cho mỗi kết quả thời điểm của tin khớp (`ts`,
// giây epoch) và một đoạn trích có chữ khớp kẹp giữa >>> và <<<. Nên ở đây:
//   - mở chat theo cách thường (window.NaotaSessions.open, trang Lập trình có bọc lại), rồi tắt việc
//     ghim xuống đáy của lần mở đó (NaotaSessions.hold), kẻo một khung hình đến muộn kéo về đáy;
//   - nạp thêm các trang cũ hơn (NaotaSessions.older) tới khi thấy thời điểm của kết quả: app.js
//     đóng dấu data-ts lên mỗi tin đã lưu mà nó vẽ;
//   - chọn tin đã vẽ đúng thời điểm đó, không có thì tin gần nhất trước nó (kết quả rơi vào một
//     bước công cụ, thứ chat không vẽ, sẽ dừng ở tin ngay trước);
//   - tô chữ khớp trong tin như khi bấm vào một trích dẫn (quote-jump.js); không thấy chữ (tìm có
//     thể khớp một từ dài hơn, hoặc đoạn trích không có dấu) thì cuộn tới tin và cho nó nháy.
// Nạp khi cần (nhóm lười "chatjump" trong index.html): danh sách lịch sử (sessions-ui.js) gọi qua
// NaotaNapCham.goi. Mọi danh sách lịch sử đều dùng: trang Chat, lịch sử trợ lý ở trang Đối tác và
// trang Lập trình. Phần thuần (termOf, pick) có test node: tests/js/test_chat_search_jump.js.
(() => {
	'use strict';

	// Số trang cũ nạp thêm tối đa khi đi tìm kết quả (mỗi trang 30 tin).
	const MAX_PAGES = 40;
	// Dấu thời gian có thể đã làm tròn tới mili giây (chat vẽ lại từ bản lưu trong trình duyệt).
	const ROUNDING = 0.0005;
	const SAME_INSTANT = 1e-6;
	const NOT_TEXT =
		'button, script, style, svg, input, textarea, select, .code-head, [aria-hidden="true"]';
	const FLASH_CLASS = 'quote-flash';
	const FLASH_FOR_MS = 2600;
	const MARKED = />>>([\s\S]*?)<<</;

	// Chữ cần tô: cụm đầu tiên máy chủ đánh dấu trong đoạn trích, không có thì chữ gõ trong ô tìm.
	const termOf = (snippet, query) => {
		const marked = MARKED.exec(String(snippet || ''));
		const fromSnippet = marked ? marked[1].trim() : '';
		return (fromSnippet || String(query || '')).trim();
	};

	// Vị trí tin sẽ dừng trong `times` (dấu thời gian các tin, cũ trước): tin đúng thời điểm đó (hai
	// tin lưu cùng mili giây vẫn phân biệt được), không có thì tin cuối cùng trước nó, nếu kết quả cũ
	// hơn mọi tin đã vẽ thì tin đầu tiên. Danh sách rỗng trả -1.
	const pick = (times, want) => {
		if (times.length === 0) return -1;
		const stamps = Array.from(times, Number);
		const exact = stamps.findIndex((stamp) => Math.abs(stamp - want) < SAME_INSTANT);
		if (exact >= 0) return exact;
		const latest = want + ROUNDING;
		return stamps.reduce((landing, stamp, index) => (stamp <= latest ? index : landing), 0);
	};

	function flash(node) {
		try {
			node.scrollIntoView({ block: 'center' });
		} catch (_detached) {
			// tin đã bị gỡ khỏi trang
		}
		node.classList.remove(FLASH_CLASS);
		// Đọc offsetWidth để hiệu ứng chạy lại khi cùng một tin được nháy hai lần liền.
		void node.offsetWidth;
		node.classList.add(FLASH_CLASS);
		setTimeout(() => node.classList.remove(FLASH_CLASS), FLASH_FOR_MS);
	}

	const stampOf = (node) => Number(node.dataset.ts);

	// Nạp ngược từng trang cũ tới khi tin cũ nhất đã vẽ không mới hơn `want`, hoặc hết trang.
	async function loadBackTo(sessions, id, want, drawn) {
		for (let page = 0; page < MAX_PAGES && sessions.older; page += 1) {
			const shown = drawn();
			if (shown.length && stampOf(shown[0]) <= want + ROUNDING) return;
			const more = await sessions.older();
			if (!more || sessions.current() !== id) return;
		}
	}

	// Thử để quote-jump tô chữ trong tin dừng hoặc hai tin gần nó nhất về thời gian. Chỉ giao cho
	// quote-jump khi chắc chữ có ở đó, vì lời báo "không tìm thấy" của nó sẽ sai trong trường hợp này.
	async function markTerm(jumper, term, target, messages, want, area, sessions) {
		const byDistance = (a, b) => Math.abs(stampOf(a) - want) - Math.abs(stampOf(b) - want);
		const neighbours = messages.filter((node) => node !== target).sort(byDistance);
		const candidates = [target, ...neighbours.slice(0, 2)];
		const rootsOf = (node) => [node.querySelector('.bubble') || node];
		let located = null;
		try {
			located = jumper.locate(candidates, jumper.fold(jumper.visible(term)), rootsOf, NOT_TEXT);
		} catch (_err) {
			located = null;
		}
		if (!located) return false;
		return jumper.go({
			quote: term,
			candidates: () => candidates,
			roots: rootsOf,
			scroller: area,
			beforeScroll: () => sessions.hold && sessions.hold(),
			flashClass: FLASH_CLASS,
		});
	}

	// Mở chat `id` tại kết quả `hit` ({ts, snippet}); `query` là chữ đã gõ. Trả true khi đã tới nơi.
	const openAt = async (id, hit, query) => {
		const sessions = window.NaotaSessions;
		if (!sessions) return false;
		await sessions.open(id);
		const want = Number(hit && hit.ts) || 0;
		const area = document.getElementById('chatArea');
		if (!want || !area || sessions.current() !== id) return false;
		if (sessions.hold) sessions.hold();
		const drawn = () => Array.from(area.querySelectorAll('.msg[data-ts]'));
		await loadBackTo(sessions, id, want, drawn);
		// Trong lúc chờ, chủ có thể đã mở chat khác.
		if (sessions.current() !== id) return false;
		const messages = drawn();
		const landing = pick(
			messages.map((node) => node.dataset.ts),
			want,
		);
		if (landing < 0) return false;
		const target = messages[landing];
		const jumper = window.NaotaQuoteJump;
		const term = termOf(hit && hit.snippet, query);
		const marked =
			jumper && term && (await markTerm(jumper, term, target, messages, want, area, sessions));
		if (!marked) flash(target);
		return true;
	};

	const api = { termOf, pick, openAt, MAX_PAGES };
	if (typeof window !== 'undefined') window.NaotaChatJump = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
