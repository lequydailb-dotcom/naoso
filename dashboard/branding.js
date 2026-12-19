/* branding.js: swap the logo/avatar and set up a custom domain with HTTPS, from Settings.
   Lives outside app.js on purpose (that file mixes encodings and breaks easily when edited).
   Plain DOM calls, no Alpine. */
(function () {
	'use strict';

	var LOGO_NOTE = 'brandLogoStatus';
	var DOMAIN_NOTE = 'domainStatus';

	// Both the domain card (three step wizard plus the DNS/SSL badges) and the logo status line
	// are drawn ONCE from JS, so switching the interface language would leave them in the old
	// language. What was drawn is remembered so the "naota:i18n" pass can rebuild it from the
	// new dictionary instead of calling /domain/status again (a real DNS lookup, slow and pointless).
	var lastDomain = null; // the /domain/status JSON drawn last; null = never drawn
	var customLogo = null; // true = owner's own picture, false = default; null = not known yet

	var byId = (id) => document.getElementById(id);

	function showNote(id, text, isError) {
		var target = byId(id);
		if (!target) return;
		target.textContent = text || '';
		target.style.color = isError ? 'var(--red)' : '';
	}

	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	var esc = (value) => (value || '').toString().replace(/[&<>"']/g, (ch) => ENTITIES[ch]);

	/* Styles for the domain card, injected once.
	   - The field grows from basis auto, NOT flex:1 (basis 0): with basis 0 the field wants zero
	     width, so a cramped row shrinks it to nothing while the button keeps its size.
	   - The buttons still say width:auto. .gcard-btn is auto already, but stating it here keeps
	     this row safe from any full-width rule the host page might add later.
	   - No align-items:center: on a narrow screen this row turns into a column, and center would
	     shrink the children to their content width instead of stretching, making the field small.
	   - margin-top:0 on the buttons: .gcard-btn carries a 14px top margin for stacked cards, which
	     here dropped the Save button 14px below the field it belongs to.
	   - The SSL row splits in two, so BOTH buttons need the flex rule (the ghost one was once
	     missed and swallowed the row). One selector covers both since they share .gcard-btn. */
	var DOMAIN_CSS = [
		'.dom-field{display:flex;gap:6px}',
		'.dom-field input{flex:1 1 auto;min-width:0;width:auto;background:var(--field-bg);',
		'border:1px solid var(--border);color:var(--text);border-radius:7px;padding:8px 10px;font-size:14px}',
		'.dom-field input:focus{outline:none;border-color:var(--accent)}',
		'.dom-field .gcard-btn{flex:0 0 auto;width:auto;white-space:nowrap;margin-top:0}',
		'.dom-status{display:flex;gap:8px;flex-wrap:wrap;margin-top:9px}',
		'.dom-badge{font-size:12.5px;padding:3px 10px;border-radius:20px;border:1px solid var(--hairline);background:var(--surface-2);color:var(--text2);white-space:nowrap}',
		'.dom-badge.ok{background:var(--ok-wash);border-color:var(--green);color:var(--green)}',
		'.dom-badge.warn{background:var(--warn-wash);border-color:var(--warn-line);color:var(--warn-ink)}',
		'.dom-badge.bad{background:var(--danger-wash);border-color:var(--danger-line);color:var(--red)}',
		'.dom-ssl{display:flex;gap:6px;margin-top:9px}',
		'.dom-ssl .gcard-btn{flex:1 1 0;width:auto;white-space:nowrap;margin-top:0}',
		'.dom-guide{margin-top:10px;font-size:13px;line-height:1.55;color:var(--text);display:flex;flex-direction:column;gap:8px}',
		'.dom-step{display:grid;grid-template-columns:25px minmax(0,1fr);gap:8px;padding:9px 10px;background:var(--surface-1);border:1px solid var(--hairline);border-radius:9px}',
		'.dom-step.done{border-color:var(--ok-line);background:var(--ok-wash)}',
		'.dom-step.warn{border-color:var(--warn-line);background:var(--warn-wash)}',
		'.dom-step-num{width:24px;height:24px;display:inline-flex;align-items:center;justify-content:center;border-radius:50%;background:var(--hairline);font-weight:700}',
		'.dom-step.done .dom-step-num{background:var(--ok-wash);color:var(--green)}',
		'.dom-step p{margin:3px 0 0;color:var(--text3)}.dom-step code{display:inline-block;margin-top:5px;background:var(--info-wash);padding:3px 7px;border-radius:5px;font-size:12px;overflow-wrap:anywhere}',
		'.dom-copy{margin:7px 0 0;padding:5px 9px;border:1px solid var(--hairline);border-radius:7px;background:var(--surface-2);color:var(--text);cursor:pointer}',
		'.dom-copy:hover{border-color:var(--info-line);color:var(--info-ink)}',
		'.dom-open{display:inline-block;margin-top:6px;color:var(--green);text-decoration:none}.dom-open:hover{text-decoration:underline}',
		'.dom-docs{display:flex;gap:12px;flex-wrap:wrap;margin-top:10px;padding-top:9px;border-top:1px solid var(--surface-3)}',
		'.dom-docs a{font-size:12.5px;color:var(--link-ink);text-decoration:none}.dom-docs a:hover{text-decoration:underline}',
		'@media(max-width:600px){.dom-field,.dom-ssl{flex-direction:column}.dom-field .gcard-btn,.dom-ssl .gcard-btn{width:100%}}',
	];

	function injectDomainCss() {
		if (byId('domCss')) return;
		var styleEl = document.createElement('style');
		styleEl.id = 'domCss';
		styleEl.textContent = DOMAIN_CSS.join('');
		document.head.appendChild(styleEl);
	}

	// Point every logo picture (header, sidebar, sign-in screen, preview) at a fresh URL so the new
	// picture shows at once. `custom` says whether the owner's OWN upload is now in use: the mascot
	// may only take the sidebar logo's place while there is no custom logo, so it must be told.
	function refreshLogos(custom) {
		var freshUrl = '/brand-logo?v=' + Date.now();
		document.querySelectorAll('img[src^="/brand-logo"]').forEach((img) => {
			img.src = freshUrl;
		});
		// The mascot's own picture, when the owner made it the tab icon, outranks the logo there
		// (pet.js faviconHref).
		var mascotIcon = '';
		try {
			if (window.NaotaPet && window.NaotaPet.faviconHref)
				mascotIcon = window.NaotaPet.faviconHref();
		} catch (err) {}
		swapFavicon(mascotIcon || freshUrl);
		try {
			if (window.NaotaPet) window.NaotaPet.setLogoRieng(custom);
		} catch (err) {}
	}

	/* The TAB ICON has to follow the logo too. Pictures inside the page only need a new `src`, but
	   the favicon is a <link rel="icon"> in <head> and gets stuck in two ways:
	     1. index.html points at `/brand-logo?v=<app version>`. That `v` only changes with a new app
	        release, so after another upload the URL is the same and the browser has no reason to
	        fetch it again.
	     2. Browsers cache favicons far more stubbornly than pictures, and several Safari/Firefox
	        versions ignore a changed `href` on the old tag. The reliable way is to REMOVE the old
	        tags and add new ones.
	   apple-touch-icon is replaced as well: index.html declares both, and that one is the icon used
	   when Naota is added to an iPhone home screen. */
	function swapFavicon(href) {
		try {
			var docHead = document.head;
			if (!docHead) return;
			var stale = docHead.querySelectorAll(
				'link[rel="icon"], link[rel="shortcut icon"], link[rel="apple-touch-icon"]',
			);
			for (var i = 0; i < stale.length; i++) {
				if (stale[i].parentNode) stale[i].parentNode.removeChild(stale[i]);
			}
			for (var rel of ['icon', 'apple-touch-icon']) {
				var tag = document.createElement('link');
				tag.setAttribute('rel', rel);
				tag.setAttribute('href', href);
				docHead.appendChild(tag);
			}
		} catch (err) {
			// The favicon is decoration: if it fails, leave it, never break the logo upload.
		}
	}

	// One request; a body that is not JSON reads as {}. `ok` means both HTTP and the server said ok.
	async function request(url, options) {
		var res = await fetch(url, options);
		var data = await res.json().catch(() => ({}));
		return { ok: res.ok && !!data.ok, data: data };
	}

	function formOf(name, value) {
		var form = new FormData();
		form.append(name, value);
		return form;
	}

	// Logo / avatar

	function logoChanged(custom, message) {
		refreshLogos(custom);
		customLogo = custom;
		showNote(LOGO_NOTE, message, false);
	}

	function showLogoSource() {
		var text = customLogo
			? window.t('brand.using_custom_image')
			: window.t('brand.using_default_image');
		showNote(LOGO_NOTE, text, false);
	}

	async function sendLogo(file) {
		if (!file) return;
		showNote(LOGO_NOTE, window.t('brand.uploading'), false);
		try {
			var sent = await request('/branding/logo', { method: 'POST', body: formOf('file', file) });
			if (sent.ok) logoChanged(true, window.t('brand.image_updated'));
			else showNote(LOGO_NOTE, sent.data.error || window.t('brand.upload_failed'), true);
		} catch (err) {
			showNote(LOGO_NOTE, window.t('brand.net_err_upload'), true);
		}
	}

	async function restoreDefaultLogo() {
		showNote(LOGO_NOTE, window.t('brand.restoring'), false);
		try {
			var sent = await request('/branding/logo/reset', { method: 'POST' });
			var reason = sent.data && sent.data.error;
			if (sent.ok) logoChanged(false, window.t('brand.image_reset'));
			else showNote(LOGO_NOTE, reason || window.t('brand.restore_failed'), true);
		} catch (err) {
			showNote(LOGO_NOTE, window.t('app.err_net'), true);
		}
	}

	// Domain and SSL

	// What answered on https://<domain> (routes/domain.py PROBE_CODES), so the badge names the step
	// that is broken instead of one "via Hostinger" label for every failure.
	var SSL_PROBLEMS = {
		no_route: ['brand.ssl_no_route', 'bad'],
		cert_pending: ['brand.ssl_cert_pending', 'warn'],
		bad_gateway: ['brand.ssl_bad_gateway', 'bad'],
		other_naota: ['brand.ssl_elsewhere', 'bad'],
		other_site: ['brand.ssl_elsewhere', 'bad'],
		cert_invalid: ['brand.ssl_elsewhere', 'bad'],
		unreachable: ['brand.ssl_unreachable', 'bad'],
	};
	var HTTPS_COMPOSE = 'docker compose -f docker-compose.yml -f docker-compose.https.yml up -d';

	function paintBadge(id, text, tone) {
		var badge = byId(id);
		if (!badge) return;
		badge.textContent = text;
		badge.className = 'dom-badge ' + (tone || '');
	}

	function setDisplay(el, value) {
		if (el) el.style.display = value;
	}

	function fillGuide(guide, html) {
		guide.innerHTML = html;
		guide.style.display = 'block';
	}

	// One wizard card: a tone class (done / warn / none), the round marker, then its body.
	function stepCard(tone, marker, body) {
		return (
			'<div class="dom-step ' +
			tone +
			'"><span class="dom-step-num">' +
			marker +
			'</span><div>' +
			body +
			'</div></div>'
		);
	}

	// A line to paste somewhere, shown as code with a copy button under it.
	function copyLine(text, buttonLabel) {
		var safe = esc(text);
		return (
			'<code>' +
			safe +
			'</code><br><button class="dom-copy" type="button" data-copy="' +
			safe +
			'">' +
			buttonLabel +
			'</button>'
		);
	}

	function openLink(url) {
		var safe = esc(url);
		var label = window.t('brand.open') + ' ' + safe + ' ↗';
		return (
			'<a class="dom-open" href="' + safe + '" target="_blank" rel="noopener">' + label + '</a>'
		);
	}

	function titled(title, text) {
		return '<b>' + title + '</b><p>' + text + '</p>';
	}

	// No domain saved yet. On a Hostinger VPS the server reads the free srv<id>.hstgr.cloud name
	// from reverse DNS and offers the exact DOMAIN_NAME line; without it, hPanel's Open button only
	// reaches http://<ip>:7777. On Ubuntu 26 the gateway serves the VPS link itself, so the card
	// says which step it is at: the link works (open it), or the certificate is still coming.
	function drawWithoutDomain(info, parts) {
		setDisplay(parts.row, 'none');
		setDisplay(parts.sslRow, 'none');
		setDisplay(parts.guide, 'none');
		showNote(DOMAIN_NOTE, window.t('brand.no_domain'), false);
		var guide = parts.guide;
		var suggested = info && info.suggested_domain;
		var gateway = (info && info.gateway) || {};
		var gatewayNames = (gateway.names || []).join(', ');
		if (info && info.auto_url && guide) showWorkingLink(info.auto_url, guide);
		else if (gateway.state === 'serving' && gatewayNames && guide)
			showGatewayWait(gatewayNames, guide);
		else if (suggested && guide) offerFreeName(suggested, guide);
	}

	// The VPS link already answers over HTTPS: say so and link it.
	function showWorkingLink(url, guide) {
		var working = titled(window.t('brand.auto_ok_title'), window.t('brand.auto_ok_desc'));
		fillGuide(guide, stepCard('done', ic('check'), working) + openLink(url));
		var bare = url.replace(/^https:\/\//, '');
		showNote(DOMAIN_NOTE, window.t('brand.https_running', { domain: bare }), false);
	}

	// The gateway serves these names but the certificate is not there yet.
	function showGatewayWait(names, guide) {
		var waiting =
			titled(window.t('brand.gw_wait_title'), window.t('brand.gw_wait_desc')) +
			'<code>' +
			esc(names) +
			'</code>';
		fillGuide(guide, stepCard('warn', ic('lightbulb'), waiting));
	}

	// Offer the free Hostinger name as the DOMAIN_NAME line to paste.
	function offerFreeName(suggested, guide) {
		var envLine = 'DOMAIN_NAME=' + suggested;
		var field = byId('setDomain');
		if (field && !field.value) field.placeholder = suggested;
		var offer =
			titled(window.t('brand.suggest_title'), window.t('brand.suggest_desc')) +
			copyLine(envLine, window.t('brand.copy_env'));
		fillGuide(guide, stepCard('warn', ic('lightbulb'), offer));
	}

	function paintDnsBadge(info) {
		if (info.dns_ok) paintBadge('dnsBadge', window.t('brand.dns_ok'), 'ok');
		else if (info.dns_ip)
			paintBadge('dnsBadge', window.t('brand.dns_wrong_ip', { ip: info.dns_ip }), 'bad');
		else paintBadge('dnsBadge', window.t('brand.dns_none'), 'warn');
	}

	function paintSslBadge(info, onHostinger, problem) {
		if (info.ssl_active) paintBadge('sslBadge', window.t('brand.ssl_on'), 'ok');
		else if (problem && info.dns_ok) paintBadge('sslBadge', window.t(problem[0]), problem[1]);
		else if (onHostinger) paintBadge('sslBadge', window.t('brand.ssl_hostinger'), 'warn');
		else if (info.ssl_enabled) paintBadge('sslBadge', window.t('brand.ssl_pending'), 'warn');
		else paintBadge('sslBadge', window.t('brand.ssl_off'), '');
	}

	function labelButtons(info, onHostinger) {
		var sslButton = byId('sslToggle');
		if (sslButton) {
			sslButton.style.display = onHostinger ? 'none' : '';
			sslButton.textContent = info.ssl_active
				? window.t('brand.reactivate')
				: window.t('qs.ssl_on');
		}
		var recheck = byId('checkDomain');
		if (recheck) recheck.textContent = window.t('qs.recheck');
	}

	// Step 3 on Hostinger: the HTTPS route is switched on from hPanel by a Redeploy.
	function hostingerStep(info) {
		var finished = info.ssl_active && !info.requires_redeploy;
		var routed = info.route_domain && info.route_domain !== 'localhost';
		var route = routed ? info.route_domain : window.t('brand.route_unset');
		var body =
			'<b>3. ' +
			window.t('brand.step3_hostinger_title') +
			'</b><p>' +
			window.t('brand.step3_hostinger_a') +
			' <b>Redeploy</b>. ' +
			window.t('brand.step3_hostinger_b') +
			' <b>' +
			esc(route) +
			'</b>. ' +
			window.t('brand.step3_hostinger_c') +
			'</p>' +
			copyLine('DOMAIN_NAME=' + info.domain, window.t('brand.copy_env'));
		return stepCard(finished ? 'done' : 'warn', finished ? ic('check') : '3', body);
	}

	// Step 3 elsewhere: turn HTTPS on here (Docker installs get the compose line to run).
	function httpsStep(info) {
		var on = !!info.ssl_active;
		var tone = on ? 'done' : info.dns_ok ? 'warn' : '';
		var hint = on ? window.t('brand.ssl_active_desc') : window.t('brand.ssl_hint');
		var compose = info.deploy_mode === 'docker' && !on ? '<code>' + HTTPS_COMPOSE + '</code>' : '';
		return stepCard(
			tone,
			on ? ic('check') : '3',
			'<b>3. ' + window.t('brand.step3_title') + '</b><p>' + hint + '</p>' + compose,
		);
	}

	function wizardHtml(info, onHostinger) {
		var serverIp = info.server_ip || window.t('brand.vps_ip_placeholder');
		var record = 'A · ' + info.domain + ' · ' + serverIp;
		var saved =
			'<b>1. ' +
			window.t('brand.step1_title') +
			'</b><p>' +
			window.t('brand.step1_desc') +
			' <code>' +
			esc(info.domain) +
			'</code>.</p>';
		var pointed =
			'<b>2. ' +
			window.t('brand.step2_title') +
			'</b><p>' +
			(info.dns_ok ? window.t('brand.step2_ok') : window.t('brand.step2_todo')) +
			'</p>' +
			copyLine(record, window.t('brand.copy_record'));
		var html = stepCard('done', ic('check'), saved);
		html += stepCard(info.dns_ok ? 'done' : 'warn', info.dns_ok ? ic('check') : '2', pointed);
		html += onHostinger ? hostingerStep(info) : httpsStep(info);
		if (info.ssl_active) html += openLink('https://' + info.domain);
		return html;
	}

	// Draw the domain and SSL state from a /domain/status reply.
	function renderDomainStatus(info) {
		lastDomain = info || { domain: '' };
		var parts = {
			row: byId('domStatusRow'),
			sslRow: byId('domSslRow'),
			guide: byId('domainGuide'),
		};
		if (!info || !info.domain) return drawWithoutDomain(info, parts);
		setDisplay(parts.row, 'flex');
		setDisplay(parts.sslRow, 'flex');
		var onHostinger = info.deployment_target === 'hostinger';
		var problem = SSL_PROBLEMS[info.ssl_code];
		paintDnsBadge(info);
		paintSslBadge(info, onHostinger, problem);
		labelButtons(info, onHostinger);
		if (parts.guide) fillGuide(parts.guide, wizardHtml(info, onHostinger));
		if (info.ssl_active) {
			showNote(DOMAIN_NOTE, window.t('brand.https_running', { domain: info.domain }), false);
		} else if (onHostinger && info.requires_redeploy) {
			showNote(DOMAIN_NOTE, window.t('brand.saved_needs_redeploy'), false);
		} else {
			var wrongIp = !!(info.dns_ip && !info.dns_ok);
			showNote(DOMAIN_NOTE, info.ssl_reason || '', wrongIp || !!problem);
		}
	}

	async function storeDomain() {
		var field = byId('setDomain');
		var domain = ((field && field.value) || '').trim();
		var saveButton = byId('saveDomain');
		if (saveButton) saveButton.disabled = true;
		showNote(DOMAIN_NOTE, window.t('brand.saving_checking'), false);
		try {
			var sent = await request('/domain', { method: 'POST', body: formOf('domain', domain) });
			if (!sent.ok) {
				showNote(DOMAIN_NOTE, sent.data.error || window.t('brand.save_failed'), true);
			} else if (sent.data.domain) {
				showNote(DOMAIN_NOTE, window.t('brand.saved_checking_dns'), false);
				refreshDomain();
			} else {
				renderDomainStatus({ domain: '' });
				showNote(DOMAIN_NOTE, window.t('brand.domain_removed'), false);
			}
		} catch (err) {
			showNote(DOMAIN_NOTE, window.t('brand.net_err_save'), true);
		} finally {
			if (saveButton) saveButton.disabled = false;
		}
	}

	async function refreshDomain() {
		showNote(DOMAIN_NOTE, window.t('settings.checking'), false);
		try {
			var res = await fetch('/domain/status');
			renderDomainStatus(await res.json().catch(() => ({})));
		} catch (err) {
			showNote(DOMAIN_NOTE, window.t('brand.check_failed'), true);
		}
	}

	// Turn SSL on: store the intent and ask for a certificate right away (the server probes
	// HTTPS), then refresh the card.
	async function requestSsl() {
		var domain = ((byId('setDomain') || {}).value || '').trim();
		if (!domain) return showNote(DOMAIN_NOTE, window.t('brand.enter_domain_first'), true);
		var sslButton = byId('sslToggle');
		if (sslButton) sslButton.disabled = true;
		showNote(DOMAIN_NOTE, window.t('brand.enabling_ssl'), false);
		try {
			var sent = await request('/domain/ssl', { method: 'POST', body: formOf('enabled', '1') });
			var reply = sent.data;
			if (!sent.ok) return showNote(DOMAIN_NOTE, reply.error || window.t('brand.ssl_failed'), true);
			await refreshDomain();
			if (!reply.ssl_active) {
				var runHint = reply.hint_cmd
					? ' ' + window.t('brand.run_on_vps') + ' ' + reply.hint_cmd
					: '';
				var why = reply.ssl_reason || window.t('brand.ssl_not_on');
				showNote(DOMAIN_NOTE, why + '.' + runHint, true);
			}
		} catch (err) {
			showNote(DOMAIN_NOTE, window.t('brand.net_err_ssl'), true);
		} finally {
			if (sslButton) sslButton.disabled = false;
		}
	}

	// Load the current values when Settings opens.
	async function loadSettingsValues() {
		try {
			var res = await fetch('/settings');
			var settings = await res.json();
			var savedDomain = (settings.domain || {}).custom || '';
			var field = byId('setDomain');
			if (field) field.value = savedDomain;
			customLogo = !!(settings.branding || {}).logo_ext;
			showLogoSource();
			// No domain: still ask the server once, it may offer this VPS's free Hostinger name.
			if (!savedDomain) renderDomainStatus({ domain: '' });
			refreshDomain();
		} catch (err) {
			// Settings just keeps what it already shows.
		}
	}

	async function copyFromGuide(event) {
		var button = event.target.closest('[data-copy]');
		if (!button) return;
		try {
			await navigator.clipboard.writeText(button.getAttribute('data-copy') || '');
			var label = button.textContent;
			button.innerHTML = window.t('brand.copied') + ' ' + ic('check', { cls: 'ic-ok' });
			setTimeout(() => {
				button.textContent = label;
			}, 1300);
		} catch (err) {
			showNote(DOMAIN_NOTE, window.t('brand.copy_manual'), true);
		}
	}

	function listen(id, type, handler) {
		var target = byId(id);
		if (target) target.addEventListener(type, handler);
	}

	function wireUp() {
		injectDomainCss();
		listen('settingsBtn', 'click', () => setTimeout(loadSettingsValues, 50));
		listen('brandLogoInput', 'change', (event) => {
			var picked = event.target.files && event.target.files[0];
			if (picked) sendLogo(picked);
			event.target.value = ''; // lets the same file be picked again
		});
		listen('brandLogoReset', 'click', restoreDefaultLogo);
		listen('saveDomain', 'click', storeDomain);
		listen('setDomain', 'keydown', (event) => {
			if (event.key !== 'Enter') return;
			event.preventDefault();
			storeDomain();
		});
		listen('checkDomain', 'click', refreshDomain);
		listen('sslToggle', 'click', requestSsl);
		listen('domainGuide', 'click', copyFromGuide);
		// The controls now sit in the always visible sidebar, so load the current values at once.
		loadSettingsValues();
	}

	// Interface language changed (or the dictionary just arrived): rebuild the text JS drew. Only
	// what was drawn before, so a page that never opened the domain card does not suddenly print
	// "no domain set" on it.
	window.addEventListener('naota:i18n', () => {
		if (customLogo !== null) showLogoSource();
		if (lastDomain) renderDomainStatus(lastDomain);
	});

	// Settings (console.js) calls this to reload the avatar/domain values when its page opens.
	window.__naotaRefreshExtras = loadSettingsValues;

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wireUp);
	else wireUp();
})();
