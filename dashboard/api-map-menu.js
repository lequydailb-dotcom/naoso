/* api-map-menu.js: the API map block inside a custom API connection's account menu (window.NaotaApiMap).

   A connection created from the "Custom API (API key)" card keeps an API map (server/api_map.py): every
   endpoint read from the API's own description, so the model can search them and call the right one.
   This block shows how many endpoints the map holds, which host receives the key and which key format the
   docs suggest, plus a button that reads the description again.

     NaotaApiMap.html(con)            -> the block's HTML; "" for any card that is not a custom API card
     NaotaApiMap.wire(modal, c, deps) -> fills in the status line and wires the refresh button

   console.js hands over `deps = { postJson, esc, ic, WARN_ICON }`, so the file needs no other globals and
   loads on its own in a Node test (tests/js/test_api_map_menu.js). wire() runs after console.js has wired
   the menu's buttons, so its onclick replaces the generic one. Every value from the server is passed
   through esc(): a stranger wrote the description. */
(() => {
	const SOURCE_KINDS = { openapi3: 'OpenAPI 3', swagger2: 'Swagger 2', postman: 'Postman' };
	// Why no key format could be worked out -> the sentence that says so.
	const AUTH_REASONS = {
		several: 'cs.api_map_auth_several',
		pack: 'cs.api_map_auth_pack',
		unsupported: 'cs.api_map_auth_unsupported',
	};
	const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	const translate = (key, vars) => (typeof window.t === 'function' ? window.t(key, vars) : key);
	const escapeHtml = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);

	const html = (con) => {
		if (!con || !con.api_gateway) return '';
		const tips = window.NaotaInfo;
		const refreshIcon = typeof window.ic === 'function' ? window.ic('refresh-cw') : '';
		const explanation = escapeHtml(translate('cs.api_map_info'));
		// Without info-tip.js (in a Node test) the explanation is printed rather than dropped.
		const infoButton = tips ? tips.btn(translate('info.more')) : '';
		const infoBody = tips
			? tips.body(explanation)
			: '<div class="info-body">' + explanation + '</div>';
		const statusRow =
			'<div class="conn-apimap"><div class="mp-note" id="cmMap">…</div>' + infoButton + '</div>';
		const refreshLabel = escapeHtml(translate('cs.api_map_refresh'));
		const refreshButton = `<button class="conn-menu-btn" data-m="apimap">${refreshIcon} ${refreshLabel}</button>`;
		return statusRow + infoBody + refreshButton;
	};

	const countLine = (status) => {
		if (!status.exists || !status.operations) return translate('cs.api_map_none');
		const kind = SOURCE_KINDS[status.kind] || status.kind || '?';
		return translate('cs.api_map_count', { n: status.operations, kind, v: status.verified || 0 });
	};

	// What to say about the key format. One the owner set themselves beats any suggestion, and the line
	// then only says so: the server never sends that value, since a format can hold a fixed header value.
	const authLine = (status) => {
		if (status.auth_owner) return translate('cs.api_map_auth_owner');
		if (status.auth_style) {
			const key = status.auth_applied ? 'cs.api_map_auth' : 'cs.api_map_auth_hint';
			return translate(key, { style: status.auth_style });
		}
		// With no format inferred, say why, or every call meets a 401 with no hint (auth_note is for the model).
		const reason = AUTH_REASONS[status.auth_reason];
		return reason ? translate(reason) : null;
	};

	// The status line: the endpoint count (or "no map yet"), then the key's host and the key format.
	const lines = (status, esc) => {
		const details = [];
		if (status.host) details.push(esc(translate('cs.api_map_key_to', { host: status.host })));
		const auth = authLine(status);
		if (auth !== null) details.push(esc(auth));
		const rows = [esc(countLine(status))];
		if (details.length) rows.push(details.join(' · '));
		return rows.join('<br>');
	};

	const wire = (modal, c, deps) => {
		const box = modal && modal.querySelector('#cmMap');
		if (!box || !c) return;
		const note = modal.querySelector('#cmNote');
		const refresh = modal.querySelector('[data-m="apimap"]');
		const esc = (deps && deps.esc) || escapeHtml;
		const warnIcon = (deps && deps.WARN_ICON) || '';
		const failure = (reply) =>
			warnIcon + ' ' + esc((reply && reply.error) || translate('app.err_cap'));

		const loadStatus = async () => {
			try {
				const response = await fetch('/connect/api-map?id=' + encodeURIComponent(c.id));
				const status = await response.json();
				box.innerHTML = status && status.ok !== false ? lines(status, esc) : failure(status);
			} catch (err) {
				box.innerHTML = '';
			}
		};
		Promise.resolve().then(loadStatus);
		if (!refresh) return;

		const showReply = (reply) => {
			if (reply && reply.ok) {
				box.innerHTML = lines(reply, esc);
				if (note) note.textContent = '';
				return;
			}
			if (note) note.innerHTML = failure(reply);
		};
		refresh.onclick = async () => {
			refresh.disabled = true;
			if (note) note.textContent = translate('cs.api_map_refreshing');
			try {
				showReply(await deps.postJson('/connect/api-map/refresh', { id: c.id }));
			} catch (err) {
				if (note) note.innerHTML = failure(null);
			} finally {
				refresh.disabled = false;
			}
		};
	};

	window.NaotaApiMap = { html, wire };
})();
