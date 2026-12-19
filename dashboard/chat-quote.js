// chat-quote.js: trích một câu trả lời cũ để hỏi tiếp về nó.
//
// Câu trả lời ở phía trên đã trôi đi, muốn hỏi lại chuyện đó thì phải gõ lại từ đầu. Nút Trích dẫn
// dưới mỗi tin đưa đoạn đó lên trên ô nhập; lúc gửi, câu hỏi mang theo đoạn trích ở đầu tin dưới
// dạng markdown `> ...`.
//
// Đoạn trích nằm NGAY TRONG CHỮ của tin chứ không ở trường riêng, vì: bộ não nào (CLI hay API) cũng
// đọc được markdown; kho phiên giữ nguyên chữ nên F5 hay mở lại hội thoại vẫn còn; link chia sẻ hội
// thoại tự vẽ nó thành khối trích mà không phải biết thêm gì.
//
// Ở đây chỉ có phần THUẦN, test bằng node (tests/js/test_chat_quote.js). Phần gắn sự kiện ở app.js
// vì cần ô nhập và sendMessage.
(() => {
	'use strict';

	// Cỡ này đủ để model biết đang nói chỗ nào; dài hơn thì tin phình to và bong bóng chiếm cả
	// màn hình. Muốn trích đúng một đoạn thì bôi đen đoạn đó rồi mới bấm nút.
	const TOI_DA = 1200;
	const PREVIEW_CHARS = 90;

	const asText = (value) => String(value == null ? '' : value);

	// Đổi xuống dòng về \n, gộp nhiều dòng trống liền nhau thành một, bỏ khoảng trắng hai đầu.
	const tidy = (text) =>
		asText(text)
			.replace(/\r\n?/g, '\n')
			.replace(/\n{3,}/g, '\n\n')
			.trim();

	// Chữ được trích thành các dòng markdown "> ...". Dài quá trần thì cắt ở ranh giới từ và thêm
	// "…" để model hiểu đó là đoạn cắt chứ không phải nguyên văn.
	function dinhDang(text, toiDa) {
		let body = tidy(text);
		if (!body) return '';
		const limit = toiDa || TOI_DA;
		if (body.length > limit) body = `${body.slice(0, limit).replace(/\s+\S*$/, '')} …`;
		const quoted = [];
		for (const line of body.split('\n')) quoted.push(line.trim() ? `> ${line}` : '>');
		return quoted.join('\n');
	}

	// Tin gửi đi: đoạn trích, một dòng trống, rồi tới câu hỏi.
	function ghep(trich, cauHoi) {
		const block = dinhDang(trich);
		const question = asText(cauHoi).trim();
		if (!block) return question;
		if (!question) return block;
		return `${block}\n\n${question}`;
	}

	// Tách khối trích ở ĐẦU một tin người dùng: các dòng liền nhau mở đầu bằng ">".
	function tach(text) {
		const whole = asText(text);
		const lines = whole.split('\n');
		let count = 0;
		while (count < lines.length && lines[count].startsWith('>')) count += 1;
		if (count === 0) return { quote: '', rest: whole };
		const quote = lines
			.slice(0, count)
			.map((line) => line.replace(/^> ?/, ''))
			.join('\n')
			.trim();
		const rest = lines
			.slice(count)
			.join('\n')
			.replace(/^\s*\n/, '');
		return { quote, rest };
	}

	function translate(key) {
		if (typeof window !== 'undefined' && window.t) return window.t(key);
		try {
			return require('./i18n/vi.json')[key] || key;
		} catch (_noCatalog) {
			return key;
		}
	}

	// HTML phần chữ trong bong bóng người dùng: khối trích (nếu có) rồi câu hỏi, cả hai đều qua
	// `esc` vì đây là chữ người dùng gõ, không bao giờ được coi là HTML.
	// Khối trích bấm được (từ 14/11/2026): chạm vào thì cuộn về chỗ chữ được trích (quote-jump.js,
	// nối trong app.js). Dùng span role="button" chứ không dùng <button>, vì <button> căn nội dung
	// vào giữa theo chiều dọc nên đoạn trích dài bị cắt ở chiều cao tối đa sẽ mất mấy dòng ĐẦU thay
	// cho mấy dòng cuối. data-i18n-title giúp tin vẽ trước khi có từ điển vẫn nhận đúng chú thích.
	function utextHtml(text, esc) {
		const parts = tach(text);
		if (!parts.quote) return esc(text);
		const tip = esc(translate('cact.quote_jump'));
		const open = `<span class="uquote" role="button" tabindex="0" data-i18n-title="cact.quote_jump" title="${tip}">`;
		return `${open}${esc(parts.quote)}</span>${esc(parts.rest)}`;
	}

	// Dòng xem trước trên chip phía trên ô nhập: một dòng ngắn, bỏ ký hiệu markdown (**, `, #, gạch
	// đầu dòng, số thứ tự) để chip đọc như chữ thường chứ không như mã.
	function xemTruoc(text, n) {
		const plain = tidy(text)
			.replace(/^\s*(#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s?)/gm, '')
			.replace(/\*\*|__|`/g, '')
			.replace(/\s+/g, ' ')
			.trim();
		const width = n || PREVIEW_CHARS;
		return plain.length > width ? `${plain.slice(0, width - 1)}…` : plain;
	}

	const api = { TOI_DA, dinhDang, ghep, tach, utextHtml, xemTruoc };
	if (typeof window !== 'undefined') window.NaotaQuote = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
