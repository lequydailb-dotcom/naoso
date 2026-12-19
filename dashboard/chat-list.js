// chat-list.js: danh sách đánh số tự nối dòng trong mọi ô chat (anh Vương dặn 11/11/2026).
// Anh muốn giống Claude: dòng trên có số thì xuống dòng ở cuối dòng sẽ ra số kế tiếp. Gõ xuống
// dòng dưới "1. việc đầu" thì dòng mới mở sẵn "2. ":
//   - "xuống dòng" là phím tạo dòng mới của ô đó: Enter trên điện thoại, Shift+Enter trên máy
//     tính (Enter trơn ở máy tính vẫn là gửi, xem NaotaActs.enterSends trong chat-acts.js);
//   - xuống dòng ở một mục còn trống ("2. " không có gì) thì bỏ số đi, tức là kết thúc danh sách;
//   - xuống dòng ở giữa danh sách thì các số bên dưới tăng thêm một.
// Chạy SAU khi trình duyệt đã chèn dấu xuống dòng (sự kiện `input`), không bắt keydown: bàn phím
// điện thoại và bộ gõ báo Enter là phím không tên, còn dấu xuống dòng chúng chèn thì luôn tới
// qua sự kiện input. Một trình nghe chung cho mọi màn chat (luật 05/11/2026), danh sách ô ở BOXES.
// Phần tính toán thuần được xuất ra cho test node.
(function () {
	'use strict';

	// Các ô chat: chat chính, chat Team, ô trả lời khách và bản nháp A.I. của nó, ô trả lời câu hỏi
	// của việc chạy nền, ô thử chatbot. Màn chat mới thì thêm ô của nó vào đây.
	const BOXES = '#chatInput, .tm-input, .ib-cin textarea, .ib-draft-t, .viec-tl-o, #cbTryText';

	const LIST_ITEM = /^(?<indent>[ \t]*)(?<num>\d{1,9})(?<mark>[.)])(?<gap>[ \t]+)(?<text>.*)$/;

	// Một dòng thành { indent, num, mark, gap, text }, hoặc null nếu dòng đó không phải mục số.
	function parseItem(line) {
		const found = LIST_ITEM.exec(line);
		if (!found) return null;
		const parts = found.groups;
		return {
			indent: parts.indent,
			num: Number(parts.num),
			mark: parts.mark,
			gap: parts.gap,
			text: parts.text,
		};
	}

	function endOfLine(text, from) {
		const at = text.indexOf('\n', from);
		return at < 0 ? text.length : at;
	}

	// `other` là mục cùng danh sách với `item` (cùng thụt lề, cùng dấu) và mang đúng số `num`.
	function sameListAt(other, item, num) {
		return !!other && other.indent === item.indent && other.mark === item.mark && other.num === num;
	}

	// Mục trống ngay dưới mục số liền trước: bỏ số, danh sách dừng. Chỉ làm khi số này đúng là do
	// mình thêm (mục trên mang số trước nó) và sau con trỏ trên dòng đó không còn chữ.
	function endList(text, caret, lineStart, lineEnd, item) {
		if (lineStart === 0 || text.slice(caret, lineEnd).trim()) return null;
		const aboveStart = text.lastIndexOf('\n', lineStart - 2) + 1;
		const above = parseItem(text.slice(aboveStart, lineStart - 1));
		if (!sameListAt(above, item, item.num - 1)) return null;
		return { start: lineStart, end: caret, text: '', caret: lineStart };
	}

	// Mở mục số kế tiếp; các mục bên dưới đang đếm tiếp (num+1, num+2...) mỗi mục tăng một.
	function openNextItem(text, caret, lineEnd, item) {
		const head = item.indent + (item.num + 1) + item.mark + ' ';
		let shifted = '';
		let reach = lineEnd;
		let expected = item.num + 1;
		while (reach < text.length) {
			const stop = endOfLine(text, reach + 1);
			const below = parseItem(text.slice(reach + 1, stop));
			if (!sameListAt(below, item, expected)) break;
			expected += 1;
			shifted += '\n' + below.indent + expected + below.mark + below.gap + below.text;
			reach = stop;
		}
		const cursor = caret + head.length;
		if (shifted === '') return { start: caret, end: caret, text: head, caret: cursor };
		return {
			start: caret,
			end: reach,
			text: head + text.slice(caret, lineEnd) + shifted,
			caret: cursor,
		};
	}

	// `value`: chữ trong ô ngay sau khi gõ xuống dòng; `caret`: vị trí ngay sau dấu xuống dòng đó.
	// Trả về việc cần sửa { start, end, text, caret } (thay đoạn [start, end) bằng text rồi đặt con
	// trỏ ở caret), hoặc null khi dòng trên không phải mục số.
	function continueList(value, caret) {
		const text = String(value == null ? '' : value);
		const justBroke = caret > 0 && caret <= text.length && text.charAt(caret - 1) === '\n';
		if (!justBroke) return null;
		const lineStart = text.lastIndexOf('\n', caret - 2) + 1;
		const item = parseItem(text.slice(lineStart, caret - 1));
		if (!item) return null;
		const lineEnd = endOfLine(text, caret);
		if (item.text.trim()) return openNextItem(text, caret, lineEnd, item);
		return endList(text, caret, lineStart, lineEnd, item);
	}

	// Sự kiện input của một lần xuống dòng người dùng vừa gõ (không phải dán, không phải bộ gõ đang soạn).
	function isLineBreak(event) {
		if (!event || event.isComposing) return false;
		switch (event.inputType) {
			case 'insertLineBreak':
			case 'insertParagraph':
				return true;
			case 'insertText':
				return event.data === '\n';
			default:
				return false;
		}
	}

	const pure = { continueList, isLineBreak, BOXES };
	if (typeof module !== 'undefined' && module.exports) module.exports = pure;
	if (typeof document === 'undefined' || !document.addEventListener) return;

	// Sửa như đang gõ để Ctrl+Z hoàn tác được; trình duyệt nào không cho thì đặt chữ thẳng vào và
	// báo các trình nghe riêng của ô (tự giãn, nháp) bằng một sự kiện input. Cả hai đều không phải
	// xuống dòng nên không bao giờ lặp vòng.
	function applyEdit(box, edit) {
		const { start, end, text, caret } = edit;
		const original = box.value;
		box.setSelectionRange(start, end);
		try {
			document.execCommand(edit.text ? 'insertText' : 'delete', false, text);
		} catch (_refused) {
			// làm theo cách dưới
		}
		if (box.value === original) {
			box.setRangeText(text, start, end, 'end');
			box.dispatchEvent(new Event('input', { bubbles: true }));
		}
		box.setSelectionRange(caret, caret);
	}

	function isChatBox(node) {
		return !!node && node.tagName === 'TEXTAREA' && !!node.matches && node.matches(BOXES);
	}

	document.addEventListener('input', (event) => {
		const box = event.target;
		const plainCaret = isChatBox(box) && box.selectionStart === box.selectionEnd;
		if (!isLineBreak(event) || !plainCaret) return;
		const edit = continueList(box.value, box.selectionStart);
		if (edit) applyEdit(box, edit);
	});

	window.NaotaChatList = pure;
})();
