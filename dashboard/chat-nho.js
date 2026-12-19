// chat-nho.js: dòng "Đã nhớ · Hoàn tác" hiện dưới một câu trả lời.
//
// Danh sách ký ức đã rời cột cài đặt, việc nhớ giờ làm ngay trong chat. Lượt nào lưu, sửa hay quên
// một ký ức thì server đẩy một dòng nhỏ vào chat (server/memory_receipt.py), kèm một khối ẩn:
//     <!-- NAOTA_NHO: {"brain": "<khoá bộ não>", "items": [{"slug", "title", "act": "new|updated|forgot"}]} -->
// File này gỡ khối đó ra rồi vẽ dòng: đã giữ gì, và với ký ức MỚI thì có nút Hoàn tác để quên nó
// (POST /memory/forget, để nó không được học lại). Khối nằm trong tin đã lưu, nên tải lại trang vẫn
// vẽ ra đúng dòng đó. `tach` và `lineHtml` là hàm thuần cho test node.
(() => {
	'use strict';

	const BLOCK = /<!--\s*NAOTA_NHO:\s*([\s\S]*?)\s*-->\s*/;
	const LABEL_KEYS = { 'new': 'nho.saved', updated: 'nho.updated', forgot: 'nho.forgot' };
	const MAX_ITEMS = 5;

	// Dịch qua window.t trên trang; chạy trong node (test) thì đọc thẳng vi.json.
	const translate = (key, vars) => {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			const template = String(require('./i18n/vi.json')[key] || key);
			return template.replace(/\{(\w+)\}/g, (whole, name) =>
				vars && vars[name] != null ? String(vars[name]) : whole,
			);
		} catch (_noCatalog) {
			return key;
		}
	};

	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const escapeHtml = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);

	const knownAct = (act) => Object.prototype.hasOwnProperty.call(LABEL_KEYS, act);

	// Một mục trong khối thành { slug, title, act }; hành động lạ coi là "updated", không bao giờ là "new".
	function toItem(raw) {
		const item = raw || {};
		return {
			slug: String(item.slug || ''),
			title: String(item.title || item.slug || ''),
			act: knownAct(raw && raw.act) ? raw.act : 'updated',
		};
	}

	function parsePayload(json) {
		let payload = null;
		try {
			payload = JSON.parse(json);
		} catch (_broken) {
			return null;
		}
		const usable =
			payload &&
			typeof payload === 'object' &&
			Array.isArray(payload.items) &&
			payload.items.length;
		if (!usable) return null;
		return {
			brain: String(payload.brain || ''),
			items: payload.items.slice(0, MAX_ITEMS).map(toItem),
		};
	}

	// Gỡ khối ra. LUÔN trả `clean` đã bỏ khối, kể cả khi JSON trong khối hỏng.
	function tach(text) {
		const whole = String(text == null ? '' : text);
		const found = whole.match(BLOCK);
		if (!found) return { clean: whole, nho: null };
		const before = whole.slice(0, found.index);
		const after = whole.slice(found.index + found[0].length);
		return { clean: (before + after).trim(), nho: parsePayload(found[1]) };
	}

	function rowHtml(item) {
		const slugAttr = escapeHtml(item.slug);
		const icon = typeof ic === 'function' ? ic(item.act === 'forgot' ? 'eraser' : 'brain') : '';
		const undoButton =
			item.act === 'new' && item.slug
				? `<button type="button" class="nho-undo" data-slug="${slugAttr}">${escapeHtml(translate('nho.undo'))}</button>`
				: '';
		return (
			`<div class="nho-row" data-slug="${slugAttr}">` +
			`<span class="nho-ic" aria-hidden="true">${icon}</span>` +
			`<span class="nho-txt">${escapeHtml(translate(LABEL_KEYS[item.act]))}: <strong>${escapeHtml(item.title)}</strong></span>` +
			undoButton +
			'</div>'
		);
	}

	function lineHtml(nho) {
		const rows = (nho.items || []).map(rowHtml).join('');
		return `<div class="nho-line" role="status">${rows}</div>`;
	}

	function forgetNew(button, brain) {
		const row = button.closest('.nho-row');
		const slug = button.getAttribute('data-slug');
		button.disabled = true;
		const request = {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ brain: brain || 'brain', slug }),
		};
		fetch('/memory/forget', request)
			.then((reply) => {
				// 404: ký ức đã mất sẵn (quên trong chat hay ở tab khác), đúng điều người dùng muốn,
				// nên báo giống như thành công.
				if (reply.status !== 200 && reply.status !== 404) throw new Error(String(reply.status));
				const label = row && row.querySelector('.nho-txt');
				if (label) label.textContent = translate('nho.undone');
				button.remove();
			})
			.catch(() => {
				button.disabled = false;
				button.textContent = translate('nho.undo_err');
			});
	}

	// Vẽ một tin được đẩy (.msg-naota) thành dòng biên nhận thay cho bong bóng chat.
	function ve(msgEl, nho) {
		if (!msgEl || !nho) return msgEl;
		msgEl.classList.add('msg-nho');
		const bubble = msgEl.querySelector('.bubble');
		if (bubble) bubble.innerHTML = lineHtml(nho);
		const actions = msgEl.querySelector('.msg-acts');
		if (actions) actions.remove();
		for (const button of msgEl.querySelectorAll('.nho-undo')) {
			button.addEventListener('click', () => forgetNew(button, nho.brain));
		}
		return msgEl;
	}

	const api = { tach, ve, lineHtml };
	if (typeof window !== 'undefined') window.NaotaNho = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
