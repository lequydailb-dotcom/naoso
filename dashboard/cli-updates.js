/* New versions of Claude Code and Codex, shown on the Models page.

   Every time the Models page opens it asks GET /cli/updates. When a CLI's switch is on and npm has
   a newer version, the server starts the update by itself and answers `running`; this file then
   asks again every few seconds and has the cloud tab redrawn once it finishes, so the new models
   appear without a reload. With the switch off the card says a version is out and its update button
   becomes the main one. The Codex box of the ChatGPT card (version, switch, update button) is drawn
   here; the Claude Code card keeps its own box in console.js and passes it to `claude`.

   It is a separate, later file (nap-cham.js group "models") because the code loaded at app start may
   only shrink (tests/js/test_startup_bundle_single_page.js) and only the Models page needs this.

   The last check result lives on the tab element (`el._cliUpd`), where console.js reads it for the
   Claude card. */
(function () {
	'use strict';

	// How long the result of an automatic update stays on the card, in seconds.
	const NEWS_S = 10 * 60;
	const POLL_MS = 4000;
	const REDRAW_AFTER_MS = 2500;

	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const t = (key, vars) => (window.t ? window.t(key, vars) : key);
	const ic = (name, opts) => (window.ic ? window.ic(name, opts) : '');
	const warn = (text) => (window.Icons ? window.Icons.warn(text) : esc(text));
	const tick = () => ic('check', { cls: 'ic-ok' });
	const infoBtn = () => (window.NaotaInfo ? window.NaotaInfo.btn(t('info.more')) : '');
	const infoBody = (html) =>
		window.NaotaInfo
			? window.NaotaInfo.body(html)
			: '<div class="info-body" hidden>' + html + '</div>';
	const isRunning = (cli) => !!(cli && cli.running);
	const isRecent = (ts) => ts && Date.now() / 1000 - ts < NEWS_S;
	const line = (html) => '<div>' + html + '</div>';

	const fetchJson = async (url, init) => (await fetch(url, init)).json();

	/* Ask the server, then either redraw the whole cloud tab (an update just finished) or refresh
	   the boxes and keep polling while something runs. `redraw` is console.js's tab painter; the
	   Claude card repaints itself through el._ccDraw. */
	const paintBoxes = (el, redraw) => {
		drawCodex(el, redraw);
		if (el._ccDraw) el._ccDraw();
	};

	const load = async (el, auto, redraw) => {
		clearTimeout(el._cliUpdTimer);
		// A failed request leaves everything as it was.
		const state = await fetchJson('/cli/updates' + (auto ? '?auto=1' : '')).catch(() => null);
		if (!state || typeof state !== 'object' || !el.isConnected) return;
		const before = el._cliUpd || {};
		el._cliUpd = state;
		const finished = ['claude', 'codex'].some(
			(cli) => isRunning(before[cli]) && !isRunning(state[cli]),
		);
		if (finished) {
			// The model lists may have changed: draw the whole tab again (counts, pickers, result line).
			redraw();
		} else {
			paintBoxes(el, redraw);
			const anyRunning = isRunning(state.claude) || isRunning(state.codex);
			if (anyRunning) el._cliUpdTimer = setTimeout(() => load(el, false, redraw), POLL_MS);
		}
	};

	/* The line under a CLI's version: an update running on its own, a newer version available, or,
	   for a few minutes afterwards, what the last automatic update did. */
	const news = (up, last) => {
		if (up.running) return line(esc(t('models.cli_upd_auto_running', { v: up.latest || '' })));
		if (last && isRecent(last.ts) && last.changed) {
			const done = t('models.cli_upd_auto_done', { truoc: last.from || '?', sau: last.to || '' });
			return line(tick() + ' ' + esc(done));
		}
		if (!up.newer) return '';
		const label = esc(t('models.cli_upd_newer', { v: up.latest }));
		return '<div class="cli-upd-new">' + ic('arrow-up') + ' <b>' + label + '</b></div>';
	};

	/* The update button: the card's main button while a newer version is out, a quiet one otherwise. */
	const button = (id, up, labelKey) => {
		const label = up.newer ? t('models.cli_upd_to', { v: up.latest }) : t(labelKey);
		const kind = up.newer ? 'gcard-btn' : 'gcard-btn ghost';
		const off = up.running ? ' disabled' : '';
		return '<button class="' + kind + '" id="' + id + '"' + off + '>' + esc(label) + '</button>';
	};

	const manual = (cmd) => {
		if (!cmd) return '';
		const intro = line(esc(t('models.cx_upd_manual')));
		return intro + '<div class="prov-cmd"><code>' + esc(cmd) + '</code></div>';
	};

	const saveSwitch = async (on) => {
		const form = new FormData();
		form.append('section', 'model');
		form.append('data', JSON.stringify({ codex_auto_update: on }));
		const failed = { ok: false };
		return fetchJson('/settings', { method: 'POST', body: form }).catch(() => failed);
	};

	const codexBoxHtml = (codex, autoOn, envOff, failed, last, wasAuto) => {
		const version = codex.installed
			? line(esc(t('models.cx_upd_ver', { v: codex.installed })))
			: '';
		const rowStyle = 'display:flex;align-items:center;gap:10px;margin-top:8px;font-size:16px';
		const toggle =
			'<input type="checkbox" id="codexAutoUpd"' +
			(autoOn ? ' checked' : '') +
			(envOff ? ' disabled' : '') +
			'>';
		return [
			version,
			news(codex, wasAuto ? last : null),
			failed,
			'<div class="cc-auto-row" style="' + rowStyle + '">',
			'<label for="codexAutoUpd" style="flex:1;cursor:pointer">',
			esc(t('models.cx_auto_label')) + infoBtn() + '</label>',
			'<label class="toggle">' + toggle + '<span></span></label></div>',
			infoBody(esc(t('models.cx_auto_info'))),
			envOff ? line(esc(t('models.cx_auto_env_off'))) : '',
			'<div class="prov-action">' + button('codexUpdBtn', codex, 'models.cx_upd_btn') + '</div>',
			'<div id="codexUpdMsg" class="prov-msg"></div>',
		].join('');
	};

	/* The reply line after the owner pressed Update. */
	const updateResultHtml = (reply) => {
		const fresh = (reply.new_models || []).join(', ');
		const same = t('models.cc_upd_same', { v: reply.to || '' });
		const head = reply.changed
			? t('models.cc_upd_done', { truoc: reply.from || '?', sau: reply.to })
			: same;
		const extra = fresh ? ' ' + t('models.cc_upd_new', { ds: fresh }) : '';
		return tick() + ' ' + esc(head + extra);
	};

	const hideBox = (box) => {
		box.style.display = 'none';
		box.innerHTML = '';
	};

	const drawCodex = (el, redraw) => {
		const box = el.querySelector('#codexUpd');
		if (box) fillCodexBox(el, box, redraw);
	};

	const fillCodexBox = (el, box, redraw) => {
		const codex = (el._cliUpd && el._cliUpd.codex) || {};
		if (!codex.found) return hideBox(box);
		box.style.display = '';
		const envOff = !!codex.auto_env_off;
		const autoOn = codex.auto !== false && !envOff;
		const last = codex.last || {};
		const wasAuto = last.reason === 'page_open' || last.reason === 'auto';
		// A failed automatic try says so, with the single command to type, so nobody waits for it.
		const showFailure = isRecent(last.ts) && wasAuto && last.ok === false && !codex.running;
		const failed = showFailure
			? line(warn(t('models.cc_upd_fail') + ' ' + (last.error || ''))) + manual(last.manual)
			: '';
		box.innerHTML = codexBoxHtml(codex, autoOn, envOff, failed, last, wasAuto);

		const updateButton = box.querySelector('#codexUpdBtn');
		const note = box.querySelector('#codexUpdMsg');
		const autoSwitch = box.querySelector('#codexAutoUpd');
		if (autoSwitch) {
			autoSwitch.onchange = async () => {
				const wanted = !!autoSwitch.checked;
				autoSwitch.disabled = true;
				const saved = await saveSwitch(wanted);
				autoSwitch.disabled = false;
				if (saved && saved.ok !== false) {
					codex.auto = wanted;
					note.textContent = t(wanted ? 'models.cc_auto_on_done' : 'models.cc_auto_off_done');
				} else {
					// Not saved: flip the switch back so it shows what is really stored.
					autoSwitch.checked = !wanted;
					note.innerHTML = warn(t('models.cc_auto_save_fail'));
				}
			};
		}
		updateButton.onclick = async () => {
			updateButton.disabled = true;
			note.textContent = t('models.cc_upd_running');
			const offline = Symbol('offline');
			const reply = await fetchJson('/codex/update', { method: 'POST' }).catch(() => offline);
			updateButton.disabled = false;
			if (reply === offline) {
				note.textContent = t('common.net_err');
				return;
			}
			if (!reply.ok) {
				note.innerHTML =
					warn(t('models.cc_upd_fail') + ' ' + (reply.error || '')) + manual(reply.manual);
				return;
			}
			if (!reply.changed && !reply.models) {
				note.textContent = t('models.cc_upd_same', { v: reply.to || '' });
				return;
			}
			note.innerHTML = updateResultHtml(reply);
			codex.installed = reply.to;
			codex.newer = false;
			// The server re-read the model list: repaint the tab so "0 model" turns into the real count.
			setTimeout(() => {
				if (el.isConnected) redraw();
			}, REDRAW_AFTER_MS);
		};
	};

	/* The Claude Code card (console.js, veCapNhatClaude) draws its own box and hands it over: the
	   new-version line goes above its switch and the update button turns main, before console.js
	   wires that button. */
	const claude = (el, box, cn) => {
		const up = (el._cliUpd && el._cliUpd.claude) || {};
		const switchRow = box.querySelector('.cc-auto-row');
		const updateButton = box.querySelector('#cliUpdBtn');
		if (!up.found || !switchRow || !updateButton) return;
		const wasAuto = cn.ly_do === 'page_open' || cn.ly_do === 'tu_dong';
		const last = wasAuto ? { from: cn.truoc, to: cn.sau, changed: cn.doi, ts: cn.ts } : null;
		switchRow.insertAdjacentHTML('beforebegin', news(up, last));
		if (up.newer) {
			updateButton.className = 'gcard-btn';
			updateButton.textContent = t('models.cli_upd_to', { v: up.latest });
		}
		updateButton.disabled = !!up.running;
	};

	window.NaotaCliUpdates = { load, news, button, drawCodex, claude };
})();
