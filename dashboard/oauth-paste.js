// oauth-paste.js: hoàn tất một lần đăng nhập mà nhà cung cấp chỉ trả về địa chỉ của chính máy này,
// mở khi cần.
//
// Máy chủ đăng nhập nào từ chối địa chỉ công khai của Naota (đăng nhập web của Webcake Landing) vẫn
// nhận địa chỉ loopback, nên /connect/oauth/start trả `paste: true` và nhà cung cấp đưa trình duyệt
// về http://127.0.0.1/... Ở máy khác máy chạy Naota thì trang đó không mở được, mà địa chỉ của nó là
// đường về duy nhất: chủ dán nó vào đây và POST /connect/oauth/paste hoàn tất việc đăng nhập.
// `openOauthPaste` trong console.js chỉ nạp file này (nhóm nạp chậm "oauthpaste") vào lúc đó, nên code
// lúc khởi động không phải mang một hộp thoại hầu như không ai mở.
//
//   window.NaotaOauthPaste.open(done)   done(): gọi khi kết nối đã lưu, để vẽ lại trang Kết nối.
(() => {
	const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ESCAPES[ch]);
	const label = (key) => (window.t ? window.t(key) : key);
	const icon = (name, opts) => (typeof window.ic === 'function' ? window.ic(name, opts) : '');

	async function postJson(url, payload) {
		try {
			const reply = await fetch(url, {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify(payload || {}),
			});
			return await reply.json();
		} catch (error) {
			return { ok: false, error: String(error) };
		}
	}

	function dialogHtml(modal) {
		const info = window.NaotaInfo
			? window.NaotaInfo.pair(esc(label('cs.cn_paste_why')), label('info.more'))
			: '';
		return (
			modal.head(esc(label('cs.cn_paste_head'))) +
			`<div class="conn-form"><div class="mp-note">${esc(label('cs.cn_paste_note'))}${info}</div>` +
			`<label class="mcp-lb">${esc(label('cs.cn_paste_lbl'))}` +
			`<input class="js-input" id="opUrl" autocomplete="off" spellcheck="false" placeholder="${esc(label('cs.cn_paste_ph'))}"></label>` +
			`<button class="mp-btn primary" id="opGo">${esc(label('cs.cn_paste_go'))}</button></div>` +
			`<div class="mp-foot"><span class="mp-note" id="opErr"></span>` +
			`<button class="mp-btn" data-act="close">${esc(label('common.close'))}</button></div>`
		);
	}

	function showError(target, message) {
		target.innerHTML = window.Icons ? window.Icons.warn(message) : esc(message);
	}

	function open(done) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const sheet = modal.open(dialogHtml(modal));
		const goButton = sheet.querySelector('#opGo');
		const status = sheet.querySelector('#opErr');
		const field = sheet.querySelector('#opUrl');
		goButton.onclick = async () => {
			const url = field.value.trim();
			if (!url) {
				status.textContent = label('cs.cn_paste_empty');
				return;
			}
			goButton.disabled = true;
			status.textContent = label('settings.checking');
			const result = await postJson('/connect/oauth/paste', { url });
			goButton.disabled = false;
			if (result && result.retry_url) {
				// Nhà cung cấp từ chối một quyền và Naota hỏi lại mà không có quyền đó: một lần đăng nhập
				// mới, dán theo đúng cách cũ.
				window.open(result.retry_url, '_blank');
				field.value = '';
				status.textContent = label('cs.cn_paste_again');
				return;
			}
			if (!result || !result.ok) {
				showError(status, (result && result.error) || label('app.err_cap'));
				return;
			}
			status.innerHTML = `${icon('check', { cls: 'ic-ok' })} ${esc(label('cs.cn_paste_done'))}`;
			setTimeout(() => {
				modal.close();
				if (done) done();
			}, 1200);
		};
	}

	window.NaotaOauthPaste = { open };
})();
