// tag-picker.js: phần thẻ (tag) dùng chung cho trang Đối tác và trang Teams.
//
// Dùng lại cái đã có thay vì viết tính năng mới cho cùng một việc trong cùng một app. Đây là các mảnh
// của trang Đối tác chuyển sang nguyên vẹn, để hai trang vẽ và cư xử giống nhau:
// - barHtml: nút lọc trên đầu danh sách ("Tất cả đối tác" hay một thẻ, kèm mũi tên) cộng nút xoá lọc;
//   danh sách thả xuống nó mở là NaotaChatSide.menu dùng chung.
// - pickerHtml + bind: bộ chọn "Thẻ" trong menu của một dòng: dòng quay lại, ô thêm thẻ mới, rồi mỗi
//   thẻ là một dòng tick (chạm để thêm hay bỏ). Bộ chọn mở nguyên để đặt nhiều thẻ một lượt.
// Chữ do nơi gọi đưa (mỗi trang có nhãn "Tất cả ..." riêng); chữ của chính bộ chọn là các khoá ws.tag_*.
(() => {
	'use strict';

	const hasWindow = typeof window !== 'undefined';
	const t = (key, vars) => (hasWindow && window.t ? window.t(key, vars) : key);
	const ic = (name, opts) => (hasWindow && window.ic ? window.ic(name, opts) : '');
	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);

	// Thanh lọc. `o`: {label, icon, canClear, pickTitle, clearTitle}.
	function barHtml(o) {
		const pick =
			`<button type="button" class="cs-proj-cur" title="${esc(o.pickTitle)}">` +
			`<span class="cs-proj-name">${ic(o.icon || 'layers')} ${esc(o.label)}</span>` +
			`<span class="cs-proj-caret">${ic('chevron-down')}</span></button>`;
		const clear = o.canClear
			? `<button type="button" class="cs-proj-x" title="${esc(o.clearTitle)}">${ic('x')}</button>`
			: '';
		return pick + clear;
	}

	function tagRowHtml(row) {
		const titleKey = row.on ? 'ws.tag_remove_title' : 'ws.tag_add_title';
		const cls = row.on ? 'ws-menu-it on' : 'ws-menu-it';
		return (
			`<button type="button" role="menuitemcheckbox" aria-checked="${row.on}" class="${cls}"` +
			` data-tag="${esc(row.ten)}" data-key="${esc(row.key)}" title="${esc(t(titleKey, { ten: row.ten }))}">` +
			`${ic(row.on ? 'check' : 'tag')}<span>${esc(row.ten)}</span></button>`
		);
	}

	// Các dòng của bộ chọn: `rows` = [{ten, key, on}], đã đúng thứ tự hiện.
	function pickerHtml(rows) {
		const placeholder = esc(t('ws.tag_new_ph'));
		const back =
			`<button type="button" class="ws-menu-it quay" data-act="quay">${ic('chevron-left')}` +
			`<span>${esc(t('ws.tag_menu'))}</span></button>`;
		const addForm =
			'<form class="ws-tag-new" data-act="moi"><input type="text" maxlength="40" class="ws-tag-in" ' +
			`placeholder="${placeholder}" aria-label="${placeholder}">` +
			`<button type="submit" class="ws-btn">${esc(t('ws.tag_add'))}</button></form>`;
		return back + addForm + (rows || []).map(tagRowHtml).join('');
	}

	// Nối sự kiện cho bộ chọn đã vẽ. `h`: {back(), add(ten), toggle(ten, on, key)}. `focusKey`: FOCUS_INPUT
	// sau khi thêm thẻ mới, khoá của thẻ vừa bấm, hay null (ô nhập) sau khi vẽ lại, để bàn phím giữ chỗ.
	const FOCUS_INPUT = '\u0001in';

	function bind(m, h, focusKey) {
		const back = m.querySelector('[data-act="quay"]');
		if (back) back.onclick = () => h.back();
		const form = m.querySelector('[data-act="moi"]');
		const input = m.querySelector('.ws-tag-in');
		if (form) {
			form.onsubmit = (event) => {
				event.preventDefault();
				const name = String(input.value || '').trim();
				if (name) h.add(name);
			};
		}
		const tagButtons = Array.from(m.querySelectorAll('[data-tag]'));
		for (const button of tagButtons) {
			button.onclick = () =>
				h.toggle(
					button.dataset.tag,
					button.getAttribute('aria-checked') === 'true',
					button.dataset.key,
				);
		}
		const wantsInput = focusKey === FOCUS_INPUT || focusKey == null;
		const target = wantsInput
			? input
			: tagButtons.find((button) => button.dataset.key === focusKey);
		if (!target) return;
		try {
			target.focus();
		} catch (_cannotFocus) {
			// phần tử đã rời trang thì thôi
		}
	}

	const API = { barHtml, pickerHtml, bind, FOCUS_INPUT };
	if (hasWindow) window.NaotaTagPicker = API;
	if (typeof module !== 'undefined' && module.exports) module.exports = API;
})();
