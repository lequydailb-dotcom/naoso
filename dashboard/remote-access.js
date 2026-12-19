/* remote-access.js - the "Remote access" card in Settings.
   Three ways to reach this NAOTA from outside:
   - quick: a throwaway trycloudflare.com address from the built-in Cloudflare Tunnel;
   - token: a fixed address on the owner's own domain, from a pasted Cloudflare tunnel token;
   - tailscale: a private ts.net address, served by `tailscale serve` from the owner's own Tailscale,
     reachable only from devices in their tailnet.
   The server installs and watches cloudflared (server/remote_tunnel.py). This script only paints
   /remote-access/status into #raBox and sends the enable/disable forms. Plain DOM, like branding.js. */
(function () {
	'use strict';

	// States the server is still moving through: keep asking until it settles.
	var BUSY_STATES = { installing: 1, starting: 1, waiting: 1 };
	var BADGE_TONE = {
		off: '',
		installing: 'warn',
		starting: 'warn',
		running: 'ok',
		waiting: 'warn',
		error: 'bad',
	};
	var POLL_MS = 2500;
	var COPIED_MS = 1300;
	var MODES = ['quick', 'token', 'tailscale'];
	var MODE_LABEL = {
		quick: 'ra.mode_quick',
		token: 'ra.mode_token',
		tailscale: 'ra.mode_tailscale',
	};
	var MODE_HINT = { quick: 'ra.quick_hint', token: 'ra.token_hint', tailscale: 'ra.ts_hint' };
	var TS_DOWNLOAD = 'https://tailscale.com/download';
	var OFFLINE_STATUS = { state: 'off', mode: 'quick', password_set: true, can_download: true };

	var view = {
		status: null, // last good answer from /remote-access/status
		pickedMode: null, // tab chosen on screen; null means "whatever the server runs"
		draftToken: '', // token being typed, survives a repaint
		note: '', // feedback line after a button press
		noteIsError: false,
		pending: false,
		pollTimer: null,
	};

	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function byId(id) {
		return document.getElementById(id);
	}
	function tr(key, vars) {
		if (typeof window.t !== 'function') return key;
		return window.t(key, vars);
	}
	function escapeHtml(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}
	function iconHtml(name) {
		if (typeof window.ic !== 'function') return '';
		return window.ic(name);
	}
	function textOf(key, vars) {
		return escapeHtml(tr(key, vars));
	}
	// (i) toggles from info-tip.js. In Node tests that file is absent, so the body is shown open.
	function tipButton() {
		var info = window.NaotaInfo;
		return info ? info.btn(tr('info.more')) : '';
	}
	function tipBody(inner) {
		var info = window.NaotaInfo;
		return info ? info.body(inner) : '<div>' + inner + '</div>';
	}

	var STYLE_RULES = [
		'.ra{display:flex;flex-direction:column;gap:10px;margin-top:8px;font-size:16px;line-height:1.5}',
		'.ra-row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}',
		'.ra-modes{display:flex;gap:6px}.ra-modes .gcard-btn{flex:1 1 0;width:auto;font-size:16px;white-space:normal;line-height:1.25;padding-left:6px;padding-right:6px}',
		'.ra-modes .gcard-btn[aria-pressed=false]{background:var(--surface-2);color:var(--text2);border:1px solid var(--border)}',
		'.ra-modes .gcard-btn[aria-pressed=true]{background:var(--accent);color:#fff;border:1px solid var(--accent);font-weight:600}',
		'.ra .info-body ol{margin:6px 0;padding-left:22px}.ra .info-body li{margin:3px 0}',
		'.ra-hint{color:var(--text3);font-size:16px}',
		'.ra-warn{color:var(--warn-ink);background:var(--warn-wash);border:1px solid var(--warn-line);border-radius:8px;padding:8px 10px}',
		'.ra-err{color:var(--red)}',
		'.ra input{width:100%;box-sizing:border-box;background:var(--field-bg);border:1px solid var(--border);color:var(--text);',
		'border-radius:7px;padding:9px 10px;font-size:16px}.ra input:focus{outline:none;border-color:var(--accent)}',
		'.ra-lbl{display:flex;align-items:center;gap:6px;font-weight:600}',
		'.ra code{background:var(--info-wash);padding:3px 7px;border-radius:5px;font-size:16px;overflow-wrap:anywhere}',
		'.ra-link{color:var(--green);text-decoration:none;overflow-wrap:anywhere}.ra-link:hover{text-decoration:underline}',
		'.ra-copy{padding:4px 10px;border:1px solid var(--hairline);border-radius:7px;background:var(--surface-2);color:var(--text);cursor:pointer;font-size:16px}',
		'.ra-actions{display:flex;gap:6px}.ra-actions .gcard-btn{flex:1 1 0;width:auto;font-size:16px}',
		'.ra .dom-badge{font-size:16px}',
		'@media(max-width:600px){.ra-actions{flex-direction:column}.ra-actions .gcard-btn{width:100%}}',
	];

	function addStyles() {
		if (byId('raCss')) return;
		var sheet = document.createElement('style');
		sheet.id = 'raCss';
		// Text and fields are 16px so they read well on a phone and iOS will not zoom into the input.
		sheet.textContent = STYLE_RULES.join('');
		document.head.appendChild(sheet);
	}

	// --- small HTML pieces -------------------------------------------------------------

	function hint(inner) {
		return '<div class="ra-hint">' + inner + '</div>';
	}
	function warning(inner) {
		return '<div class="ra-warn">' + inner + '</div>';
	}
	function newTabLink(href, label, cls) {
		var classAttr = cls ? ' class="' + cls + '"' : '';
		return (
			'<a' + classAttr + ' href="' + href + '" target="_blank" rel="noopener">' + label + '</a>'
		);
	}
	function copyButton(value) {
		return (
			'<button type="button" class="ra-copy" data-copy="' +
			escapeHtml(value) +
			'">' +
			textOf('ra.copy') +
			'</button>'
		);
	}
	function stepList(titleKey, stepKeys, href, linkText) {
		var items = stepKeys
			.map(function (key) {
				return '<li>' + textOf(key) + '</li>';
			})
			.join('');
		return (
			'<b>' + textOf(titleKey) + '</b><ol>' + items + '</ol>' + newTabLink(href, linkText + ' ↗')
		);
	}

	function stateText(status) {
		var known = BADGE_TONE.hasOwnProperty(status.state);
		return tr(known ? 'ra.state_' + status.state : 'ra.state_off');
	}

	// --- sections of the card ----------------------------------------------------------

	function statusRow(status) {
		var tone = BADGE_TONE[status.state] || '';
		var parts = ['<div class="ra-row"><span class="dom-badge ' + tone + '">'];
		parts.push(escapeHtml(stateText(status)) + '</span>');
		if (status.state === 'running' && status.url) {
			var url = escapeHtml(status.url);
			parts.push(newTabLink(url, url + ' ↗', 'ra-link'));
			parts.push(copyButton(status.url));
		}
		parts.push('</div>');
		return parts.join('');
	}

	function noticeLines(status, mode) {
		var out = '';
		if (status.state === 'running' && !status.url && status.mode === 'token') {
			out += hint(textOf('ra.no_hostname'));
		}
		var mismatched = status.service_mismatch || [];
		for (var i = 0; i < mismatched.length; i++) {
			out += warning(textOf('ra.mismatch', { svc: mismatched[i] }));
		}
		if (!status.password_set) out += warning(textOf('ra.need_password'));
		var cannotInstall = !status.binary && status.can_download === false;
		if (cannotInstall && mode !== 'tailscale') out += warning(textOf('ra.no_build'));
		return out;
	}

	function modeTabs(mode) {
		var buttons = MODES.map(function (name) {
			return (
				'<button type="button" class="gcard-btn" data-mode="' +
				name +
				'" aria-pressed="' +
				(mode === name) +
				'">' +
				textOf(MODE_LABEL[name]) +
				'</button>'
			);
		});
		var tabs = '<div class="ra-modes" role="group">' + buttons.join('') + '</div>';
		return tabs + hint(textOf(MODE_HINT[mode] || 'ra.quick_hint'));
	}

	function tokenPanel(status) {
		var guide = stepList(
			'ra.steps_title',
			['ra.step1', 'ra.step2', 'ra.step3', 'ra.step4'],
			'https://one.dash.cloudflare.com',
			'one.dash.cloudflare.com',
		);
		var out =
			'<div class="ra-lbl"><label for="raToken">' +
			textOf('ra.token_label') +
			'</label>' +
			tipButton() +
			'</div>' +
			tipBody(guide) +
			'<input id="raToken" type="text" data-secret autocomplete="off" autocapitalize="off"' +
			' spellcheck="false" placeholder="' +
			textOf('ra.token_ph') +
			'">';
		if (status.has_token) out += hint(textOf('ra.token_saved', { id: status.tunnel_id || '' }));
		if (status.target) {
			// The owner pastes this address into Cloudflare, so show it without the scheme.
			var origin = String(status.target).replace(/^https?:\/\//, '');
			out += hint(textOf('ra.target_label'));
			out +=
				'<div class="ra-row"><code>' +
				escapeHtml(origin) +
				'</code>' +
				copyButton(origin) +
				'</div>';
		}
		return out;
	}

	function tailscalePanel(status, tailnet) {
		var guide = stepList(
			'ra.ts_steps_title',
			['ra.ts_step1', 'ra.ts_step2', 'ra.ts_step3', 'ra.ts_step4'],
			TS_DOWNLOAD,
			'tailscale.com/download',
		);
		var out =
			'<div class="ra-lbl"><span>' + textOf('ra.ts_title') + '</span>' + tipButton() + '</div>';
		out += tipBody(guide);
		if (!tailnet.installed) {
			out += warning(
				textOf('ra.ts_missing') + ' ' + newTabLink(TS_DOWNLOAD, textOf('ra.ts_download') + ' ↗'),
			);
		} else if (tailnet.backend !== 'Running') {
			out += warning(textOf('ra.ts_login'));
		} else if (tailnet.dns_name) {
			out += hint(textOf('ra.ts_device', { name: tailnet.dns_name }));
		}
		var ownMode = status.mode === 'tailscale';
		if (ownMode && status.enable_url) {
			var openLink = newTabLink(escapeHtml(status.enable_url), textOf('ra.ts_open_enable') + ' ↗');
			out += warning(textOf('ra.ts_enable_https') + ' ' + openLink);
		}
		if (ownMode && status.state === 'running') out += hint(textOf('ra.ts_only_tailnet'));
		return out;
	}

	function feedbackLine(status) {
		var stuck = status.state === 'error' || status.state === 'waiting';
		var serverError = status.error && stuck ? status.error : '';
		var shown = view.note || serverError;
		if (!shown) return '';
		var isError = view.noteIsError || (!view.note && serverError);
		var cls = isError ? 'ra-err' : 'ra-hint';
		return '<div class="' + cls + '" role="status">' + escapeHtml(shown) + '</div>';
	}

	function actionButtons(status, mode, tailnet) {
		var tailnetNotReady = !tailnet.installed || tailnet.backend !== 'Running';
		var blockedByTailnet = mode === 'tailscale' && tailnetNotReady && !status.enabled;
		var onDisabled = view.pending || !status.password_set || blockedByTailnet;
		var onAttr = onDisabled ? ' disabled' : '';
		var onKey = status.enabled ? 'ra.reconnect' : 'ra.enable';
		var row =
			'<div class="ra-actions"><button type="button" class="gcard-btn" id="raOn"' +
			onAttr +
			'>' +
			textOf(onKey) +
			'</button>';
		if (status.enabled) {
			row +=
				'<button type="button" class="gcard-btn ghost" id="raOff"' +
				(view.pending ? ' disabled' : '') +
				'>' +
				textOf('ra.disable') +
				'</button>';
		}
		return row + '</div>';
	}

	function currentMode(status) {
		return view.pickedMode || status.mode || 'quick';
	}

	function paint() {
		var box = byId('raBox');
		if (!box) return;
		var typing = byId('raToken');
		if (typing) view.draftToken = typing.value;
		var status = view.status || OFFLINE_STATUS;
		var mode = currentMode(status);
		var tailnet = status.tailscale || {};

		var html = statusRow(status) + noticeLines(status, mode) + modeTabs(mode);
		if (mode === 'token') html += tokenPanel(status);
		if (mode === 'tailscale') html += tailscalePanel(status, tailnet);
		html += feedbackLine(status) + actionButtons(status, mode, tailnet);

		box.innerHTML = html;
		var fresh = byId('raToken');
		if (fresh) fresh.value = view.draftToken;
	}

	// --- talking to the server ---------------------------------------------------------

	function planNextPoll() {
		clearTimeout(view.pollTimer);
		var status = view.status;
		var settling = status && BUSY_STATES[status.state];
		if (settling && !document.hidden) view.pollTimer = setTimeout(refresh, POLL_MS);
	}

	function readJson(response, fallback) {
		return response.json().catch(function () {
			return fallback;
		});
	}

	async function refresh() {
		try {
			var response = await fetch('/remote-access/status');
			var body = await readJson(response, null);
			if (response.ok && body) view.status = body;
		} catch (_offline) {
			// No connection: leave the last picture on screen.
		}
		paint();
		planNextPoll();
	}

	function setNote(text, isError) {
		view.note = text;
		view.noteIsError = isError;
	}

	async function send(url, form) {
		view.pending = true;
		setNote(tr('ra.working'), false);
		paint();
		var succeeded = false;
		try {
			var response = await fetch(url, { method: 'POST', body: form || new FormData() });
			var body = await readJson(response, {});
			if (response.ok && body.ok) {
				view.status = body;
				setNote('', false);
				succeeded = true;
			} else {
				setNote(body.error || tr('ra.net_err'), true);
			}
		} catch (_network) {
			setNote(tr('ra.net_err'), true);
		} finally {
			view.pending = false;
			paint();
			planNextPoll();
		}
		return succeeded;
	}

	async function enable() {
		var mode = view.pickedMode || (view.status && view.status.mode) || 'quick';
		var form = new FormData();
		form.append('mode', mode);
		var field = byId('raToken');
		var typed = field ? field.value.trim() : '';
		if (mode === 'token' && typed) form.append('token', typed);
		var ok = await send('/remote-access/enable', form);
		if (!ok) return;
		view.draftToken = '';
		paint();
	}

	async function disable() {
		var ok = await send('/remote-access/disable');
		if (!ok) return;
		view.note = tr('ra.disabled_ok');
		paint();
	}

	async function copyFrom(button) {
		try {
			await navigator.clipboard.writeText(button.getAttribute('data-copy') || '');
			var label = button.textContent;
			button.innerHTML = textOf('ra.copied') + ' ' + iconHtml('check');
			setTimeout(function () {
				button.textContent = label;
			}, COPIED_MS);
		} catch (_blocked) {
			// Clipboard refused: the address is still on screen to copy by hand.
		}
	}

	function onBoxClick(event) {
		var target = event.target;
		var tab = target.closest('[data-mode]');
		if (tab) {
			view.pickedMode = tab.getAttribute('data-mode');
			view.note = '';
			paint();
		} else if (target.closest('#raOn')) {
			enable();
		} else if (target.closest('#raOff')) {
			disable();
		} else {
			var copy = target.closest('[data-copy]');
			if (copy) return copyFrom(copy);
		}
	}

	function onBoxKey(event) {
		var inToken = event.target && event.target.id === 'raToken';
		if (event.key !== 'Enter' || !inToken) return;
		event.preventDefault();
		enable();
	}

	// Settings fires __naotaRefreshExtras (defined by branding.js) when the General tab opens.
	// Chain onto it so this card refreshes at the same moment.
	function chainSettingsRefresh() {
		var earlier = window.__naotaRefreshExtras;
		window.__naotaRefreshExtras = function () {
			try {
				if (earlier) earlier.apply(this, arguments);
			} finally {
				refresh();
			}
		};
	}

	function start() {
		addStyles();
		var box = byId('raBox');
		if (!box) return;
		box.addEventListener('click', onBoxClick);
		box.addEventListener('keydown', onBoxKey);
		document.addEventListener('visibilitychange', function () {
			if (!document.hidden) planNextPoll();
		});
		chainSettingsRefresh();
		refresh();
	}

	window.addEventListener('naota:i18n', function () {
		if (view.status) paint();
	});

	if (document.readyState !== 'loading') start();
	else document.addEventListener('DOMContentLoaded', start);
})();
