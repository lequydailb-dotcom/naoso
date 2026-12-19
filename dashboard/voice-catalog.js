// voice-catalog.js: mỗi giọng Naota nói được là nam hay nữ.
//
// Lỗi từng gặp: cài là giọng nữ mà lúc nói lại ra giọng nam, lưu kiểu gì cũng không đổi. Có hai
// nguyên nhân, đều nằm ở cách thẻ Giọng nói trình bày:
//   1. Gọi qua ChatGPT Live hay Live qua API thì cuộc gọi dùng giọng RIÊNG của nhà cung cấp (juniper,
//      spruce, Puck, cedar...). Danh sách đó chỉ hiện tên trơn, không ai biết giọng nào nam giọng nào
//      nữ; còn dòng có chữ "Nữ" (Hoài My, Emma) lại là giọng ĐỌC câu trả lời, ở một ô khác. Chọn Hoài
//      My xong bấm gọi vẫn nghe giọng nam của cuộc gọi.
//   2. Giọng Edge chỉ lưu trong trình duyệt đang mở; máy khác (điện thoại) vẫn giữ giọng cũ.
// File này lo phần 1: gắn nhãn nam/nữ cho từng giọng để danh sách tự nói rõ, và một hàm so hai ô để
// thẻ cảnh báo khi giọng gọi và giọng đọc khác giới. Thuần, chạy được trong node
// (tests/js/test_giong_va_nut_luu.js).
//
// Nam/nữ lấy theo mô tả công khai của nhà cung cấp. Giọng không rõ (ElevenLabs, giọng tự nhân bản)
// là "n": không gắn nhãn, không cảnh báo.
(() => {
	'use strict';

	const GENDER_OF = {
		// ChatGPT Live (realtime v3 trên gói ChatGPT)
		juniper: 'f',
		maple: 'f',
		sol: 'f',
		vale: 'f',
		arbor: 'm',
		breeze: 'm',
		cove: 'm',
		ember: 'm',
		spruce: 'm',
		// Gemini Live
		aoede: 'f',
		kore: 'f',
		leda: 'f',
		zephyr: 'f',
		puck: 'm',
		charon: 'm',
		fenrir: 'm',
		orus: 'm',
		// OpenAI (Realtime và đọc chữ)
		marin: 'f',
		coral: 'f',
		sage: 'f',
		shimmer: 'f',
		nova: 'f',
		cedar: 'm',
		ash: 'm',
		ballad: 'm',
		echo: 'm',
		verse: 'm',
		fable: 'm',
		onyx: 'm',
		alloy: 'n',
		// Edge (giọng đọc mặc định, miễn phí)
		'en-us-emmamultilingualneural': 'f',
		'vi-vn-hoaimyneural': 'f',
		'en-us-avamultilingualneural': 'f',
		'vi-vn-namminhneural': 'm',
		'en-us-andrewmultilingualneural': 'm',
		'en-us-brianmultilingualneural': 'm',
		'en-au-williammultilingualneural': 'm',
		// "Tự động theo thứ tiếng" chọn Hoài My, Emma hay giọng bản xứ, mà giọng bản xứ nào trong
		// voice-lang.js cũng là nữ.
		auto: 'f',
	};

	// Giá trị trong ô chọn có tiền tố nhà cung cấp ("edge:...", "openai:..."); bỏ tiền tố rồi mới tra.
	function lookupKey(voice) {
		const text = String(voice == null ? '' : voice)
			.trim()
			.toLowerCase();
		const colon = text.indexOf(':');
		return colon < 0 ? text : text.slice(colon + 1);
	}

	// Trả "f", "m" hoặc "n".
	const gioiCua = (voice) => GENDER_OF[lookupKey(voice)] || 'n';

	// Tên để hiện: "juniper" thành "Juniper". Giọng Edge có nhãn riêng trong từ điển nên không qua đây.
	function tenDep(voice) {
		const text = String(voice == null ? '' : voice);
		return text && text[0].toUpperCase() + text.slice(1);
	}

	// Chia danh sách giọng thành nhóm nữ, nam, còn lại; trong mỗi nhóm giữ nguyên thứ tự gốc.
	function nhomTheoGioi(voices) {
		const groups = { f: [], m: [], n: [] };
		for (const voice of voices || []) groups[gioiCua(voice)].push(voice);
		return groups;
	}

	// Giọng gọi và giọng đọc khác giới (cả hai đều biết rõ là nam hay nữ): {goi, doc}, không thì null.
	function lechGioi(giongGoi, giongDoc) {
		const call = gioiCua(giongGoi);
		const read = gioiCua(giongDoc);
		const known = call !== 'n' && read !== 'n';
		return known && call !== read ? { goi: call, doc: read } : null;
	}

	// Giọng đầu tiên trong danh sách đúng giới `gioi`, hoặc "" khi không có.
	const giongCungGioi = (voices, gioi) =>
		(voices || []).find((voice) => gioiCua(voice) === gioi) || '';

	const api = { gioiCua, tenDep, nhomTheoGioi, lechGioi, giongCungGioi };
	if (typeof window !== 'undefined') window.NaotaVoiceCatalog = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
