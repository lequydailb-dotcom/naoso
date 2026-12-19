/* The Cookies page (once called "Kho đăng nhập", the login vault).

   The owner signs in with their own browser, exports the cookies of that site and pastes them here.
   server/login_vault.py encrypts them, after which Naota can open pages behind that sign-in (tool
   naota_login) and page watches can rely on it. Since 2026-11-21 Naota may also click and fill in
   forms with a sign-in, inside the Playwright browser; every card has a separate switch for that and
   the add form spells out the risk before anything is saved.

   Here the owner adds, checks, refreshes, switches off and deletes sign-ins. The server never sends a
   cookie back: the list holds names, domains and status only. A cookie file (Cookie-Editor JSON or
   cookies.txt) is read in the browser and submitted as the same text a paste would produce.

   The HTML builders are pure so node can test them; `mount` connects them to the API.
   No long dashes in this file. */
(function () {
	'use strict';

	var hasWindow = typeof window !== 'undefined';

	function translate(key, vars) {
		var text = hasWindow && window.t ? window.t(key, vars) : key;
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, (whole, name) =>
			Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : whole,
		);
	}

	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function escapeHtml(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ESCAPES[ch]);
	}
	// Translated, then escaped: the shape almost every label here needs.
	function label(key, vars) {
		return escapeHtml(translate(key, vars));
	}

	function icon(name) {
		return hasWindow && window.ic ? window.ic(name) : '';
	}

	// An (i) button with its own caption, for places without a heading next to them (the page header
	// already reads Cookies).
	function infoPair(html, caption) {
		var info = hasWindow && window.NaotaInfo;
		if (info) return info.pair(html, caption);
		return '<div class="info-body">' + html + '</div>';
	}

	// Status code -> dictionary key and the colour class of the badge.
	var STATUS_STYLES = {};
	[
		['ok', 'lv.st_ok', 'ok'],
		['signed_out', 'lv.st_out', 'bad'],
		['error', 'lv.st_err', 'warn'],
		['unknown', 'lv.st_unknown', 'idle'],
	].forEach(([code, key, cls]) => (STATUS_STYLES[code] = { key: key, cls: cls }));
	var DAY_SECONDS = 86400;
	var SOON_DAYS = 7;

	function twoDigits(number) {
		return String(number).padStart(2, '0');
	}
	function shortDate(when) {
		return twoDigits(when.getDate()) + '/' + twoDigits(when.getMonth() + 1);
	}
	function formatDay(seconds) {
		if (!seconds) return '';
		var when = new Date(seconds * 1000);
		return shortDate(when) + '/' + when.getFullYear();
	}
	function formatClock(seconds) {
		if (!seconds) return '';
		var when = new Date(seconds * 1000);
		return twoDigits(when.getHours()) + ':' + twoDigits(when.getMinutes()) + ' ' + shortDate(when);
	}
	function nowSeconds(given) {
		return given || Date.now() / 1000;
	}

	/* The expiry line: already past, soon (under a week) or a plain date. `now` is in seconds, for tests. */
	function expiryText(login, now) {
		var current = nowSeconds(now);
		var expiresAt = login.expires_at;
		if (!expiresAt) return translate('lv.exp_session');
		if (login.expired || expiresAt <= current) return translate('lv.exp_past');
		var daysLeft = Math.floor((expiresAt - current) / DAY_SECONDS);
		if (daysLeft < SOON_DAYS) return translate('lv.exp_soon', { n: Math.max(daysLeft, 0) });
		return translate('lv.exp_date', { d: formatDay(expiresAt) });
	}

	/* browser-panel.js reads this once when it connects: it opens the page there and, with `fresh`,
	   first clears that sign-in's own cookies so the owner logs in from scratch. sessionStorage keeps
	   the hand-over inside this tab. */
	var OPEN_KEY = 'naota.browser.open';
	function openInBrowser(url, loginId, fresh) {
		var request = { url: url || '', login_id: loginId || '', fresh: !!fresh };
		try {
			sessionStorage.setItem(OPEN_KEY, JSON.stringify(request));
		} catch (err) {}
		var nav = hasWindow && window.NaotaNav;
		if (nav && nav.go) nav.go('browser');
	}

	/* The page "Sign in again" opens: the test page when there is one, else the sign-in's first site. */
	function reloginUrl(login) {
		if (login && login.test_url) return login.test_url;
		var domains = (login && login.domains) || [];
		var host = String(domains[0] || '').replace(/^\./, '');
		return host ? 'https://' + host + '/' : '';
	}

	var DOMAINS_SHOWN = 6;

	function domainChips(domains) {
		var chips = domains
			.slice(0, DOMAINS_SHOWN)
			.map((domain) => '<span>' + escapeHtml(domain) + '</span>');
		if (domains.length > DOMAINS_SHOWN)
			chips.push('<span>+' + (domains.length - DOMAINS_SHOWN) + '</span>');
		return chips.join('');
	}

	function switchHtml(extraClass, act, checked, disabled, textKey) {
		return (
			'<label class="lv-allow' +
			extraClass +
			'"><input type="checkbox" data-act="' +
			act +
			'"' +
			(checked ? ' checked' : '') +
			(disabled ? ' disabled' : '') +
			'>' +
			'<span class="lv-sw"></span>' +
			label(textKey) +
			'</label>'
		);
	}

	// A ghost button: `extraClass` starts with a space when given, `data` is the data-* attribute.
	function ghostButton(extraClass, data, iconName, textKey) {
		var caption = textKey ? ' ' + label(textKey) : '';
		var open = '<button class="s-btn-ghost' + extraClass + '" ' + data + '>';
		return open + icon(iconName) + caption + '</button>';
	}

	/* One sign-in card, as escaped HTML. */
	function cardHtml(login, now) {
		var style = STATUS_STYLES[login.status] || STATUS_STYLES.unknown;
		var statusText = translate(style.key);
		var expiresSoon =
			!login.expired &&
			login.expires_at &&
			login.expires_at - nowSeconds(now) < SOON_DAYS * DAY_SECONDS;
		var expiryClass = login.expired ? 'lv-bad' : expiresSoon ? 'lv-warnt' : '';
		var metaParts = [
			label('lv.count', { n: login.count || 0 }),
			'<span class="' + expiryClass + '">' + escapeHtml(expiryText(login, now)) + '</span>',
		];
		if (login.uses)
			metaParts.push(label('lv.used', { n: login.uses, t: formatClock(login.used_at) }));
		if (login.in_browser) metaParts.push(label('lv.in_browser'));
		// Acting for real requires the sign-in itself to be on, so that switch dims with the first one.
		var mayAct = !!login.allow_ai;
		var note =
			login.status !== 'ok' && login.status_note
				? '<div class="lv-note">' + escapeHtml(login.status_note) + '</div>'
				: '';
		var parts = [
			'<div class="lv-card' +
				(login.allow_ai ? '' : ' off') +
				'" data-id="' +
				escapeHtml(login.id) +
				'">',
			'<div class="lv-top">',
			'<div class="lv-name"><span class="lv-ic">' +
				icon('cookie') +
				'</span><b>' +
				escapeHtml(login.name) +
				'</b></div>',
			'<span class="lv-st ' +
				style.cls +
				'" title="' +
				escapeHtml(login.status_note || statusText) +
				'"><i></i>' +
				escapeHtml(statusText) +
				'</span>',
			'</div>',
			'<div class="lv-dom">' + domainChips(login.domains || []) + '</div>',
			'<div class="lv-meta">' + metaParts.join(' · ') + '</div>',
			note,
			switchHtml('', 'toggle', login.allow_ai, false, 'lv.allow'),
			switchHtml(mayAct ? '' : ' dis', 'toggle-act', login.allow_act, !mayAct, 'lv.allow_act'),
			'<div class="lv-actions">',
			ghostButton('', 'data-act="check"', 'rotate-cw', 'lv.check'),
			ghostButton('', 'data-act="replace"', 'clipboard-paste', 'lv.update'),
			ghostButton('', 'data-act="relogin"', 'globe', 'lv.relogin'),
			ghostButton('', 'data-act="more"', 'ellipsis', ''),
			'</div>',
			'<div class="lv-slot"></div>',
			'</div>',
		];
		return parts.join('');
	}

	/* The risk, stated before the owner saves a new sign-in: one short sentence in plain view (an
	   account is at stake), the detail behind (i). The keys sit in a list, like INTRO, so each long
	   line ends up inside the (i) block. */
	var RISK_KEYS = [
		'lv.risk_key',
		'lv.risk_act',
		'lv.risk_inject',
		'lv.risk_seen',
		'lv.risk_lock',
		'lv.risk_own',
	];

	// A bold heading to scan, then the sentence: the same layout as the guide's Safety and Note lines.
	function headedParagraph(headKey, bodyKey) {
		return '<p><b>' + label(headKey) + ':</b> ' + label(bodyKey) + '</p>';
	}

	function riskDetailHtml() {
		return RISK_KEYS.map((key) => headedParagraph(key + '_h', key)).join('');
	}

	function riskHtml() {
		return (
			'<div class="lv-risk" role="note">' +
			icon('triangle-alert') +
			'<div class="lv-risk-body"><span>' +
			label('lv.risk') +
			'</span>' +
			infoPair(riskDetailHtml(), translate('lv.risk_more')) +
			'</div></div>'
		);
	}

	/* The first way into the add form: sign in on the Browser page, whose Save sign-in chip fills the vault. */
	function viaBrowserHtml() {
		return (
			'<div class="lv-via">' +
			icon('globe') +
			'<div class="lv-via-t"><b>' +
			label('lv.via_browser') +
			'</b><span>' +
			label('lv.via_browser_sub') +
			'</span></div>' +
			'<button type="button" class="s-btn" data-f="browser">' +
			label('lv.open_browser') +
			'</button></div>' +
			'<div class="lv-or"><span>' +
			label('lv.or_paste') +
			'</span></div>'
		);
	}

	function inputField(textKey, field, placeholderKey, extraAttrs) {
		return (
			'<div class="si-field"><label>' +
			label(textKey) +
			'</label><input data-f="' +
			field +
			'"' +
			(extraAttrs || '') +
			' placeholder="' +
			label(placeholderKey) +
			'"></div>'
		);
	}

	function pasteFormHtml(withName) {
		var pasteArea =
			'<div class="si-field"><div class="lv-paste-row"><label>' +
			label('lv.paste') +
			'</label>' +
			'<button type="button" class="s-btn-ghost lv-file" data-f="file">' +
			icon('file-up') +
			' ' +
			label('lv.file_pick') +
			'</button><input type="file" data-f="filein" accept="' +
			FILE_ACCEPT +
			'" hidden></div><textarea data-f="text" rows="5" spellcheck="false" placeholder="' +
			label('lv.paste_ph') +
			'"></textarea></div>';
		var siteField =
			'<div class="si-field lv-site" hidden><label>' +
			label('lv.site') +
			'</label><input data-f="site" placeholder="' +
			label('lv.site_ph') +
			'"></div>';
		var buttons =
			'<div class="lv-form-act"><button class="s-btn" data-f="save">' +
			label(withName ? 'lv.save' : 'lv.save_update') +
			'</button>' +
			'<button class="s-btn-ghost" data-f="cancel">' +
			label('lv.cancel') +
			'</button>' +
			'<span class="lv-msg" role="status"></span></div>';
		var html = '<div class="lv-form">';
		if (withName)
			html += viaBrowserHtml() + inputField('lv.name', 'name', 'lv.name_ph', ' maxlength="80"');
		html += pasteArea + siteField;
		if (withName) html += inputField('lv.test_url', 'test_url', 'lv.test_url_ph') + riskHtml();
		return html + buttons + '</div>';
	}

	/* The guide text, assembled here because the dictionaries hold plain text only (test_i18n). All of
	   it goes into the (i) block (mount hands it to infoPair), so none of it sits open on the page.
	   Row kinds: p paragraph, h heading, li numbered step, hp heading plus paragraph. */
	var INTRO = [
		['p', 'lv.intro_what'],
		['hp', 'lv.intro_browser_h', 'lv.intro_browser'],
		['h', 'lv.intro_how'],
		['li', 'lv.intro_s1'],
		['li', 'lv.intro_s2'],
		['li', 'lv.intro_s3'],
		['p', 'lv.intro_formats'],
		['hp', 'lv.intro_safe_h', 'lv.intro_safe'],
		['hp', 'lv.intro_note_h', 'lv.intro_note'],
	];
	var INTRO_RENDERERS = {
		p: (row) => '<p>' + label(row[1]) + '</p>',
		h: (row) => '<p><b>' + label(row[1]) + ':</b></p>',
		li: (row) => '<li>' + label(row[1]) + '</li>',
		hp: (row) => headedParagraph(row[1], row[2]),
	};

	function introHtml() {
		var html = '';
		var listOpen = false;
		INTRO.forEach(function (row) {
			var isStep = row[0] === 'li';
			if (isStep !== listOpen) {
				html += isStep ? '<ol>' : '</ol>';
				listOpen = isStep;
			}
			html += (INTRO_RENDERERS[row[0]] || INTRO_RENDERERS.hp)(row);
		});
		if (listOpen) html += '</ol>';
		return html;
	}

	/* A bare "name=value; ..." header carries no domain, so only then is the site field shown. */
	function needsSite(text) {
		var trimmed = String(text || '').trim();
		if (!trimmed) return false;
		var first = trimmed.charAt(0);
		return first !== '[' && first !== '{' && trimmed.indexOf('\t') < 0;
	}

	/* A cookie file for one site is a few KB. Anything close to the server's 400k-character limit is
	   the whole browser's cookie jar, which the owner should not hand over in any case. */
	var MAX_FILE = 1024 * 1024;
	var FILE_ACCEPT = '.json,.txt,.cookies,text/plain,application/json';
	var GENERIC_EXPORT_NAME =
		/^(cookies?|export|cookie[-_ ]?editor|storage[-_ ]?state)([-_ ]?\d+)?$/i;

	/* A name taken from the file name, so "shopee.vn.json" gives "shopee.vn". Generic export names give
	   "" and the server then names the entry after the cookies' domain. */
	function nameFromFile(fileName) {
		var stem = String(fileName || '')
			.replace(/^.*[\\/]/, '')
			.replace(/\.(json|txt|cookies)$/i, '')
			.replace(/\s*\(\d+\)$/, '')
			.trim();
		if (GENERIC_EXPORT_NAME.test(stem)) return '';
		return stem.replace(/[-_ ]cookies?$/i, '').slice(0, 80);
	}

	function readCookieFile(file) {
		return new Promise((resolve) => {
			var failed = (key) => resolve({ ok: false, error: translate(key) });
			if (!file) return failed('lv.file_err');
			if (file.size > MAX_FILE) return failed('lv.file_big');
			var reader = new FileReader();
			reader.onload = () =>
				resolve({ ok: true, text: String(reader.result || ''), name: file.name || '' });
			reader.onerror = () => failed('lv.file_err');
			reader.readAsText(file);
		});
	}

	var JSON_HEADERS = { 'Content-Type': 'application/json' };

	async function callApi(url, body) {
		var posting = body !== undefined;
		var options = posting
			? { method: 'POST', headers: JSON_HEADERS, body: JSON.stringify(body) }
			: undefined;
		try {
			var response = await fetch(url, options);
			return await response.json();
		} catch (err) {
			return { ok: false, error: translate('lv.err_net') };
		}
	}

	function bindForm(form, onSave, onCancel) {
		var field = (name) => form.querySelector('[data-f="' + name + '"]');
		var textArea = field('text');
		var siteRow = form.querySelector('.lv-site');
		var fileInput = field('filein');
		var message = form.querySelector('.lv-msg');
		var syncSiteRow = () => (siteRow.hidden = !needsSite(textArea.value));
		textArea.addEventListener('input', syncSiteRow);

		async function loadFile(file) {
			var result = await readCookieFile(file);
			message.classList.toggle('ok', !!result.ok);
			if (!result.ok) {
				message.textContent = result.error;
				return;
			}
			textArea.value = result.text;
			textArea.dispatchEvent(new Event('input'));
			var nameInput = field('name');
			if (nameInput && !nameInput.value.trim()) nameInput.value = nameFromFile(result.name);
			message.textContent = translate('lv.file_ok', { f: result.name });
		}

		field('file').onclick = () => fileInput.click();
		function onFilePicked() {
			var picked = fileInput.files && fileInput.files[0];
			if (picked) loadFile(picked);
			fileInput.value = '';
		}
		function onDragOver(event) {
			event.preventDefault();
			textArea.classList.add('drop');
		}
		function onDrop(event) {
			textArea.classList.remove('drop');
			var dropped = event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files[0];
			if (!dropped) return;
			event.preventDefault();
			loadFile(dropped);
		}
		fileInput.onchange = onFilePicked;
		textArea.addEventListener('dragover', onDragOver);
		textArea.addEventListener('dragleave', () => textArea.classList.remove('drop'));
		textArea.addEventListener('drop', onDrop);
		field('cancel').onclick = onCancel;
		field('save').onclick = async function () {
			var saveButton = this;
			var valueOf = (name) => (field(name) ? field(name).value.trim() : '');
			saveButton.disabled = true;
			message.textContent = '';
			message.classList.remove('ok');
			var result = await onSave({
				name: valueOf('name'),
				text: textArea.value,
				site: valueOf('site'),
				test_url: valueOf('test_url'),
			});
			saveButton.disabled = false;
			if (!result.ok) {
				message.textContent = result.error || translate('lv.err_net');
				return;
			}
			textArea.value = '';
		};
		var focusFirst = () => {
			try {
				(field('name') || textArea).focus();
			} catch (err) {}
		};
		setTimeout(focusFirst, 30);
	}

	function pageHtml() {
		// No title inside the page repeating its header; the guide sits behind (i) "How to get a cookie".
		return (
			'<div class="cview-section lv-page">' +
			'<div class="lv-head"><span class="lv-title">' +
			infoPair(introHtml(), translate('lv.intro_how')) +
			'</span>' +
			'<div class="lv-head-act"><button class="s-btn-ghost lv-upload" type="button">' +
			icon('file-up') +
			' ' +
			label('lv.upload') +
			'</button>' +
			'<button class="s-btn lv-add" type="button">' +
			icon('plus') +
			' ' +
			label('lv.add') +
			'</button></div></div>' +
			'<div class="lv-warn" hidden></div>' +
			'<div class="lv-new"></div>' +
			'<div class="lv-list"></div></div>'
		);
	}

	function moreMenuHtml(login) {
		return (
			'<div class="lv-more">' +
			ghostButton('', 'data-m="rename"', 'pencil', 'lv.rename') +
			ghostButton('', 'data-m="test"', 'link', 'lv.set_test') +
			ghostButton(' lv-del', 'data-m="delete"', 'trash-2', 'lv.delete') +
			'<div class="lv-test">' +
			label('lv.test_now', { u: login.test_url || '-' }) +
			'</div></div>'
		);
	}

	// Opens a card's slot with the given panel, or closes it when that panel is already showing.
	function toggleSlot(slot, panel) {
		if (slot.dataset.open === panel) {
			closeSlot(slot);
			return false;
		}
		slot.dataset.open = panel;
		return true;
	}
	function closeSlot(slot) {
		slot.innerHTML = '';
		slot.dataset.open = '';
	}

	function mount(container) {
		if (!container) return;
		container.innerHTML = pageHtml();
		var q = (selector) => container.querySelector(selector);
		var newFormField = (name) => q('.lv-new [data-f="' + name + '"]');
		var logins = [];

		function closeNewForm() {
			q('.lv-new').innerHTML = '';
			q('.lv-add').hidden = false;
		}

		async function saveNew(values) {
			var result = await callApi('/logins', values);
			if (result.ok) {
				closeNewForm();
				await refresh();
				// Check at once, so the new card tells whether the paste worked.
				runAction(result.login.id, 'check');
			}
			return result;
		}

		function openNewForm() {
			q('.lv-add').hidden = true;
			q('.lv-new').innerHTML = '<div class="lv-card lv-card-new">' + pasteFormHtml(true) + '</div>';
			newFormField('browser').onclick = () => {
				var testUrl = newFormField('test_url');
				openInBrowser(testUrl ? testUrl.value.trim() : '', '', false);
			};
			bindForm(q('.lv-new .lv-form'), saveNew, closeNewForm);
		}

		// Upload opens the add form when it is not open yet, then its file picker, all inside the same
		// click so the browser lets the picker open.
		function uploadFile() {
			if (!q('.lv-new .lv-form')) q('.lv-add').onclick();
			newFormField('filein').click();
		}

		q('.lv-upload').onclick = uploadFile;
		q('.lv-add').onclick = openNewForm;

		async function runAction(id, action, extra) {
			var cardEl = container.querySelector('.lv-card[data-id="' + id + '"]');
			var busy = (on) => cardEl && cardEl.classList.toggle('busy', on);
			busy(true);
			var result = await callApi(
				'/logins/action',
				Object.assign({ id: id, action: action }, extra || {}),
			);
			busy(false);
			if (!result.ok) {
				alert(result.error || translate('lv.err_net'));
				return result;
			}
			await refresh();
			// Saved, yet the session could not be removed from Naota's browser: the owner must know it lingers.
			if (result.warning) alert(result.warning);
			return result;
		}

		function askRename(login) {
			var answer = prompt(translate('lv.rename_q'), login.name);
			var newName = answer ? answer.trim() : '';
			if (newName && newName !== login.name) runAction(login.id, 'rename', { name: newName });
		}

		function askTestUrl(login) {
			var answer = prompt(translate('lv.test_q'), login.test_url || '');
			var testUrl = answer == null ? '' : answer.trim();
			if (testUrl) runAction(login.id, 'test_url', { test_url: testUrl });
		}

		function askDelete(login) {
			if (confirm(translate('lv.delete_q', { ten: login.name }))) runAction(login.id, 'delete');
		}

		function openMoreMenu(card, login) {
			var panel = card.querySelector('.lv-slot');
			if (!toggleSlot(panel, 'more')) return;
			panel.innerHTML = moreMenuHtml(login);
			var menuButton = (name) => panel.querySelector('[data-m="' + name + '"]');
			menuButton('rename').onclick = () => askRename(login);
			menuButton('test').onclick = () => askTestUrl(login);
			menuButton('delete').onclick = () => askDelete(login);
		}

		function openReplaceForm(card, login) {
			var panel = card.querySelector('.lv-slot');
			if (!toggleSlot(panel, 'replace')) return;
			panel.innerHTML = pasteFormHtml(false);
			async function saveReplacement(values) {
				var request = { id: login.id, action: 'replace', text: values.text, site: values.site };
				var result = await callApi('/logins/action', request);
				if (result.ok) {
					await refresh();
					runAction(login.id, 'check');
				}
				return result;
			}
			bindForm(panel.querySelector('.lv-form'), saveReplacement, () => closeSlot(panel));
		}

		function wireCard(card) {
			var login = logins.find((item) => item.id === card.dataset.id);
			var control = (act) => card.querySelector('[data-act="' + act + '"]');
			var aiSwitch = control('toggle');
			var actSwitch = control('toggle-act');
			aiSwitch.onchange = () => runAction(login.id, aiSwitch.checked ? 'allow' : 'deny');
			actSwitch.onchange = () => {
				// Turning it on lets Naota really act with this account, so the owner confirms the risk first.
				if (actSwitch.checked && !confirm(translate('lv.act_q', { ten: login.name }))) {
					actSwitch.checked = false;
					return;
				}
				runAction(login.id, actSwitch.checked ? 'allow_act' : 'deny_act');
			};
			control('check').onclick = () => runAction(login.id, 'check');
			control('more').onclick = () => openMoreMenu(card, login);
			control('relogin').onclick = () => openInBrowser(reloginUrl(login), login.id, true);
			control('replace').onclick = () => openReplaceForm(card, login);
		}

		function renderList() {
			var list = q('.lv-list');
			if (logins.length) {
				list.innerHTML = logins.map((login) => cardHtml(login)).join('');
				list.querySelectorAll('.lv-card[data-id]').forEach(wireCard);
			} else {
				list.innerHTML =
					'<div class="lv-empty">' + icon('cookie') + '<p>' + label('lv.empty') + '</p></div>';
			}
		}

		async function refresh() {
			var data = await callApi('/logins');
			var warning = q('.lv-warn');
			if (!data.ok) {
				warning.hidden = false;
				warning.textContent = data.error || translate('lv.err_net');
				return;
			}
			var unencrypted = data.encryption === false;
			warning.hidden = !unencrypted;
			warning.textContent = unencrypted ? translate('lv.no_crypto') : '';
			logins = data.logins || [];
			renderList();
		}

		refresh();
	}

	var publicApi = {
		mount: mount,
		introHtml: introHtml,
		riskHtml: riskHtml,
		cardHtml: cardHtml,
		expiryText: expiryText,
		needsSite: needsSite,
		pasteFormHtml: pasteFormHtml,
		nameFromFile: nameFromFile,
		reloginUrl: reloginUrl,
		OPEN_KEY: OPEN_KEY,
	};
	if (hasWindow) window.NaotaLoginVault = publicApi;
	if (typeof module !== 'undefined' && module.exports) module.exports = publicApi;
})();
