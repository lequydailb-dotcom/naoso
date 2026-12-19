// word-count.js: đếm số từ và số ký tự cho trình sửa file.
//
// Thanh công cụ của trình sửa file hiện thêm số từ và số ký tự. Toàn hàm thuần, không đụng DOM, nên
// test bằng node được (tests/js/test_dem_tu.js).
//
// Cách đếm được chọn để khớp với thứ người viết nhìn thấy:
// - Ghi chú .md đếm CHỮ HIỆN RA, không đếm cú pháp: bỏ frontmatter, dấu #, *, _, ~, `, dấu đầu dòng
//   danh sách và trích dẫn, ô [ ] của checklist, gạch | của bảng, đường dẫn trong [chữ](link) và
//   ![ảnh](link) (giữ phần chữ), [[link|tên]] thì giữ tên, và thẻ HTML.
// - File chữ khác (.txt, code) đếm nguyên văn.
// - Từ: một cụm liền nhau có ít nhất một chữ cái hay chữ số. Tiếng Việt mỗi tiếng là một từ, như Word
//   và Google Docs đếm. Dấu câu đứng một mình ("-", "|") không phải là từ.
// - Ký tự: tính cả khoảng trắng, không tính dấu xuống dòng (giống Word). Chuẩn hoá NFC trước, để chữ
//   có dấu gõ kiểu tổ hợp (e cộng dấu) vẫn là một ký tự.
(() => {
	'use strict';

	// Các bước gỡ cú pháp markdown, chạy lần lượt từ trên xuống: [mẫu, thay bằng].
	const MARKDOWN_STEPS = [
		// frontmatter ở đầu file
		[/^---\n[\s\S]*?\n---(\n|$)/, ''],
		// dòng rào khối code ``` hay ~~~ (giữ nội dung bên trong)
		[/^\s*(```|~~~).*$/gm, ''],
		// dòng kẻ của bảng |---|:---:|
		[/^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$/gm, ''],
		// đường kẻ ngang ---, ***, ___
		[/^\s*([-*_])(\s*\1){2,}\s*$/gm, ''],
		// ảnh rồi link: giữ chữ, bỏ đường dẫn
		[/!\[([^\]]*)\]\([^)]*\)/g, '$1'],
		[/\[([^\]]*)\]\([^)]*\)/g, '$1'],
		// ![[ảnh.png]] bỏ hẳn; [[ghi chú|tên hiện]] thành tên hiện; [[ghi chú]] thành ghi chú
		[/!\[\[[^\]]*\]\]/g, ''],
		[/\[\[([^\]|]*)\|([^\]]*)\]\]/g, '$2'],
		[/\[\[([^\]]*)\]\]/g, '$1'],
		// thẻ HTML
		[/<[^>\n]+>/g, ''],
		// đầu dòng: tiêu đề, trích dẫn, danh sách, checklist
		[/^\s{0,3}#{1,6}\s+/gm, ''],
		[/^\s*(>\s*)+/gm, ''],
		[/^\s*([-*+]|\d+[.)])\s+(\[[ xX]\]\s+)?/gm, ''],
		// nhấn mạnh và code trong dòng, rồi gạch | của bảng
		[/[*_~`]+/g, ''],
		[/\|/g, ' '],
	];

	function boCuPhapMd(src) {
		const unified = String(src == null ? '' : src).replace(/\r\n?/g, '\n');
		return MARKDOWN_STEPS.reduce((text, [pattern, swap]) => text.replace(pattern, swap), unified);
	}

	const HAS_LETTER_OR_DIGIT = /[\p{L}\p{N}]/u;
	const countCodePoints = (text) => [...text].length;

	function dem(text, opts) {
		let body = String(text == null ? '' : text);
		if (opts && opts.md) body = boCuPhapMd(body);
		if (body.normalize) body = body.normalize('NFC');
		const tokens = body.match(/[^\s]+/g) || [];
		const words = tokens.filter((token) => HAS_LETTER_OR_DIGIT.test(token)).length;
		const oneLine = body.replace(/[\r\n]+/g, '');
		return {
			words,
			chars: countCodePoints(oneLine),
			charsNoSpace: countCodePoints(oneLine.replace(/\s+/g, '')),
		};
	}

	const api = { dem, boCuPhapMd };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof window !== 'undefined') window.NaotaWordCount = api;
})();
