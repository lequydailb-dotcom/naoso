/* backup-link.js - backing the brain up to the signed-in GitHub account (owner, 20/11/2026).
 *
 * The owner asked: "Naota signs in to GitHub directly now, but the two-way sync on the
 * Self-learning page is still manual. Once GitHub is connected, linking should be easy too."
 * This file draws the top of the "Sync brain with GitHub" box in one of five states:
 *   connect  no GitHub and no repo: a single "Connect GitHub" button (same sign-in as the
 *            Connections page)
 *   pick     GitHub connected, no repo yet: "Create a private repo" or "Pick an existing one"
 *   linked   the repo, the account it syncs through, "Change" and "Stop syncing"
 *   lost     linked through GitHub, but GitHub was disconnected since: say so, offer reconnect
 *   unknown  no repo and the GitHub check failed (network, an expired Naota session): "Could
 *            not check" plus a retry, never "Connect GitHub" for an account that may be connected
 * A pasted token still works: "Use my own token" opens the older form (console.js, #bkManual).
 * The server never returns a token. The pure helpers are exported for node tests. No em dash.
 */
(function () {
	'use strict';

	// Pure helpers.
	// Same rule as the GitHub card (github-connect.js statusState), copied so node tests can load
	// this file on its own; tests/js/test_github_status_unknown.js keeps the two in step. Only a
	// real answer may report "not connected".
	function statusState(st) {
		if (!st || st.ok === false || st.auth_required) return 'unknown';
		if (typeof st.connected !== 'boolean') return 'unknown';
		return st.connected ? 'on' : 'off';
	}
	var PHASE_BY_STATUS = { on: 'pick', off: 'connect', unknown: 'unknown' };
	// bk: GET /backup/status, gh: GET /github/status.
	function phase(bk, gh) {
		var backup = bk || {};
		if (backup.repo_url) return backup.token_source ? 'linked' : 'lost';
		return PHASE_BY_STATUS[statusState(gh)];
	}
	// "owner/repo" for a GitHub URL, the last segment of any other URL, "" for nothing.
	function repoName(url) {
		var clean = String(url || '')
			.trim()
			.replace(/\/+$/, '')
			.replace(/\.git$/, '');
		if (!clean) return '';
		var onGithub = clean.match(/github\.com[/:]([^/]+\/[^/]+)$/i);
		return onGithub ? onGithub[1] : clean.split('/').pop();
	}
	function repoWeb(url) {
		var full = repoName(url);
		if (!/github\.com/i.test(String(url || ''))) return '';
		return full.indexOf('/') > 0 ? 'https://github.com/' + full : '';
	}

	var helpers = { phase: phase, repoName: repoName, repoWeb: repoWeb, statusState: statusState };
	if (typeof module !== 'undefined' && module.exports) module.exports = helpers;
	if (typeof document === 'undefined') return;

	function tw(k, v) {
		return window.t ? window.t(k, v) : k;
	}
	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(s) {
		return String(s == null ? '' : s).replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}
	function icon(name) {
		return typeof window.ic === 'function' ? window.ic(name) : '';
	}
	function call(url, body) {
		var init = { credentials: 'same-origin' };
		if (body) {
			var form = new FormData();
			Object.keys(body).forEach(function (key) {
				form.append(key, body[key] == null ? '' : body[key]);
			});
			init.method = 'POST';
			init.body = form;
		}
		return fetch(url, init)
			.then(function (res) {
				return res.json().catch(function () {
					return { ok: false };
				});
			})
			.catch(function () {
				return { ok: false, error: tw('gh.err_net') };
			});
	}
	function failure(res) {
		return (res && res.error) || tw('gh.err_net');
	}
	var GITHUB_MARK =
		'<svg class="cp-ic" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 .5a11.5 11.5 0 0 0-3.64 22.41c.58.1.79-.25.79-.56v-2c-3.2.7-3.88-1.37-3.88-1.37-.52-1.33-1.28-1.69-1.28-1.69-1.05-.71.08-.7.08-.7 1.16.08 1.77 1.2 1.77 1.2 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11 11 0 0 1 5.78 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.42-2.69 5.39-5.26 5.68.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.5 11.5 0 0 0 12 .5z"/></svg>';

	function actionButton(cls, action, iconName, label) {
		return (
			'<button type="button" class="' +
			cls +
			'" data-bl="' +
			action +
			'">' +
			icon(iconName) +
			' ' +
			esc(label) +
			'</button>'
		);
	}
	function connectButton() {
		return (
			'<button type="button" class="s-btn bl-gh" data-bl="connect">' +
			GITHUB_MARK +
			'<span>' +
			esc(tw('bl.connect')) +
			'</span></button>'
		);
	}
	function accountChip(gh) {
		return (
			'<span class="conn-chip gh-acc"><span class="cdot hok">●</span> ' +
			esc(gh.login ? '@' + gh.login : 'GitHub') +
			'</span>'
		);
	}
	function iconButton(cls, action, key, iconName) {
		var label = esc(tw(key));
		return (
			'<button type="button" class="' +
			cls +
			'" data-bl="' +
			action +
			'" aria-label="' +
			label +
			'" title="' +
			label +
			'">' +
			icon(iconName) +
			'</button>'
		);
	}

	function unknownHtml(gh, ownToken) {
		var repos = window.NaotaGithubRepos;
		var why = repos && repos.whyText ? repos.whyText(gh) : tw('gh.err_net');
		return (
			'<div class="lv-meta">' +
			esc(tw('gh.panel_unknown')) +
			'</div><div class="lv-note">' +
			esc(why) +
			'</div><div class="si-actions">' +
			actionButton('s-btn-ghost', 'retry', 'refresh-cw', tw('common.retry')) +
			ownToken +
			'</div>'
		);
	}
	function connectHtml(ownToken) {
		return (
			'<div class="lv-meta">' +
			esc(tw('bl.connect_sub')) +
			'</div><div class="si-actions">' +
			connectButton() +
			ownToken +
			'</div>'
		);
	}
	function pickHtml(gh, ownToken) {
		return (
			'<div class="bl-acc">' +
			accountChip(gh) +
			'<span class="lv-meta">' +
			esc(tw('bl.pick_sub')) +
			'</span></div><div class="si-actions">' +
			actionButton('s-btn', 'create', 'plus', tw('bl.create')) +
			actionButton('s-btn-ghost', 'pick', 'folder-git', tw('bl.pick')) +
			ownToken +
			'</div><div class="lv-msg" role="status" data-bl="msg"></div>'
		);
	}
	function linkedHtml(ph, bk, gh, name) {
		var web = repoWeb(bk.repo_url);
		var via = '';
		if (bk.token_source === 'github') via = accountChip(gh);
		else if (bk.token_source === 'token')
			via =
				'<span class="conn-chip gh-acc">' +
				icon('key-round') +
				' ' +
				esc(tw('bl.own_token_chip')) +
				'</span>';
		// A pasted token on a GitHub repo the signed-in account also reaches: one tap moves it
		// onto the sign-in, which never expires (a fine-grained token lasts a year at most).
		var move = '';
		if (bk.token_source === 'token' && gh.connected && name.indexOf('/') > 0)
			move =
				'<button type="button" class="conn-chip add" data-bl="swap">' +
				esc(tw('bl.use_signin', { login: gh.login || 'GitHub' })) +
				'</button>';
		var title = web
			? '<a href="' + esc(web) + '" target="_blank" rel="noopener">' + esc(name) + '</a>'
			: esc(name);
		var isLost = ph === 'lost';
		return (
			'<div class="gh-rrow bl-repo"><span class="gh-rav">' +
			GITHUB_MARK +
			'</span><div class="gh-rbody"><span class="gh-rti" title="' +
			esc(bk.repo_url) +
			'">' +
			title +
			'</span><span class="gh-rmeta"><span>' +
			icon('lock') +
			esc(tw('bl.private')) +
			'</span><span>' +
			icon('git-branch') +
			esc(bk.branch || 'main') +
			'</span></span></div>' +
			iconButton('bl-ib', 'change', 'bl.change', 'pencil') +
			iconButton('bl-ib danger', 'unlink', 'bl.unlink', 'unplug') +
			'</div>' +
			(via || move ? '<div class="bl-acc">' + via + move + '</div>' : '') +
			(isLost ? '<div class="lv-note">' + esc(tw('bl.lost')) + '</div>' : '') +
			(isLost ? '<div class="si-actions">' + connectButton() + '</div>' : '') +
			'<div class="lv-msg" role="status" data-bl="msg"></div>'
		);
	}

	// host: the #bkLink element. opts.onLinked(): run the first sync; opts.onChange(): redraw the
	// box; opts.showManual(on): open or close the pasted-token form.
	function mount(host, bk, gh, opts) {
		var options = opts || {};
		var ph = phase(bk, gh);
		var github = gh || {};
		host.setAttribute('data-phase', ph);
		var ownToken = actionButton('s-btn-ghost', 'manual', 'key-round', tw('bl.own_token'));
		var name = '';
		if (ph === 'unknown') host.innerHTML = unknownHtml(github, ownToken);
		else if (ph === 'connect') host.innerHTML = connectHtml(ownToken);
		else if (ph === 'pick') host.innerHTML = pickHtml(github, ownToken);
		else {
			name = repoName(bk.repo_url);
			host.innerHTML = linkedHtml(ph, bk, github, name);
		}
		var status = host.querySelector('[data-bl="msg"]');
		function show(text) {
			if (status) status.textContent = text || '';
		}
		function onClick(action, handler) {
			var btn = host.querySelector('[data-bl="' + action + '"]');
			if (btn) btn.onclick = handler;
		}
		// "" once linked, otherwise the reason it was not.
		async function linkRepo(fullName) {
			var res = await call('/backup/github/link', { full_name: fullName });
			if (!res || res.ok === false) return failure(res);
			if (options.onLinked) options.onLinked(res);
			return '';
		}
		function browse() {
			openPicker(github, linkRepo);
		}
		onClick('connect', function () {
			var repos = window.NaotaGithubRepos;
			if (repos && repos.connect) window.NaotaGithubRepos.connect();
		});
		onClick('manual', function () {
			if (options.showManual) options.showManual(true);
		});
		onClick('retry', function () {
			if (options.onChange) options.onChange();
		});
		onClick('create', async function () {
			var btn = host.querySelector('[data-bl="create"]');
			btn.disabled = true;
			show(tw('bl.creating'));
			var res = await call('/backup/github/create', {});
			btn.disabled = false;
			if (!res || res.ok === false) return show(failure(res));
			if (res.manual) {
				show('');
				return manualCreate(res, browse);
			}
			if (options.onLinked) options.onLinked(res);
		});
		onClick('pick', browse);
		onClick('change', browse);
		onClick('swap', async function () {
			show(tw('bl.linking'));
			show(await linkRepo(name));
		});
		onClick('unlink', async function () {
			if (!window.confirm(tw('bl.unlink_q'))) return;
			await call('/backup/github/unlink', {});
			if (options.onChange) options.onChange();
		});
	}

	// GitHub refused to create the repo (a "Sign in with GitHub" token lacks the Administration
	// permission): github.com/new prefilled, the page that lets Naota see the new repo when the
	// sign-in is the app, then back to the list.
	function manualCreate(res, next) {
		var modal = window.NaotaConnModal;
		if (!modal) return;
		var items =
			'<li><a class="s-btn" target="_blank" rel="noopener" href="' +
			esc(res.new_url) +
			'">' +
			icon('external-link') +
			' ' +
			esc(tw('bl.m_new', { name: res.name || 'naota-brain-backup' })) +
			'</a></li>';
		if (res.install_url)
			items +=
				'<li><a class="s-btn-ghost" target="_blank" rel="noopener" href="' +
				esc(res.install_url) +
				'">' +
				icon('external-link') +
				' ' +
				esc(tw('bl.m_access')) +
				'</a></li>';
		items +=
			'<li><button type="button" class="s-btn-ghost" data-f="next">' +
			icon('folder-git') +
			' ' +
			esc(tw('bl.pick')) +
			'</button></li>';
		var body =
			'<div class="conn-form bl-form"><div class="lv-meta">' +
			esc(tw('bl.m_why')) +
			'</div><ol class="bl-steps">' +
			items +
			'</ol></div>';
		var box = modal.open(modal.head(esc(tw('bl.m_head'))) + body, 560);
		box.querySelector('[data-f="next"]').onclick = function () {
			next();
		};
	}

	function repoButton(repo) {
		var parts = repo.full_name.split('/');
		var about = repo.description
			? '<span class="gh-rmeta"><span>' + esc(repo.description) + '</span></span>'
			: '';
		return (
			'<button type="button" class="gh-rrow bl-pick" data-fn="' +
			esc(repo.full_name) +
			'"><span class="gh-rav">' +
			GITHUB_MARK +
			'</span><span class="gh-rbody"><span class="gh-rti"><span class="gh-rown">' +
			esc(parts[0]) +
			'/</span>' +
			esc(parts[1] || repo.full_name) +
			'</span>' +
			about +
			'</span></button>'
		);
	}

	// Private repos the account can push to, most recently pushed first, with a search box when
	// the list is long.
	async function openPicker(gh, linkRepo) {
		var modal = window.NaotaConnModal;
		if (!modal) return;
		var box = modal.open(
			modal.head(esc(tw('bl.pick_head'))) +
				'<div class="conn-form bl-form"><div class="pg-loading" role="status">' +
				esc(tw('gh.loading')) +
				'</div></div>',
			560,
		);
		var form = box.querySelector('.bl-form');
		var res = await call('/backup/github/repos');
		if (!form.isConnected) return;
		if (!res || res.ok === false) {
			form.innerHTML = '<div class="lv-note">' + esc(failure(res)) + '</div>';
			return;
		}
		var repos = res.items || [];
		var access =
			gh.source === 'app' && gh.install_url
				? ' <a target="_blank" rel="noopener" href="' +
					esc(gh.install_url) +
					'">' +
					esc(tw('bl.m_access')) +
					'</a>'
				: '';
		var footer = '<div class="lv-meta">' + esc(tw('bl.pick_foot')) + access + '</div>';
		if (repos.length === 0) {
			form.innerHTML = '<div class="lv-meta">' + esc(tw('bl.pick_empty')) + '</div>' + footer;
			return;
		}
		var searchBox =
			repos.length > 6
				? '<input class="js-input bl-q" type="search" placeholder="' + esc(tw('bl.search')) + '">'
				: '';
		form.innerHTML =
			searchBox +
			'<div class="gh-rlist bl-list"></div><div class="lv-msg" role="status"></div>' +
			footer;
		var list = form.querySelector('.bl-list');
		var note = form.querySelector('.lv-msg');
		var search = form.querySelector('.bl-q');
		function setBusy(busy) {
			list.querySelectorAll('button').forEach(function (btn) {
				btn.disabled = busy;
			});
		}
		function render() {
			var term = search ? search.value.trim().toLowerCase() : '';
			var visible = repos
				.filter(function (repo) {
					return !term || repo.full_name.toLowerCase().indexOf(term) >= 0;
				})
				.slice(0, 20);
			list.innerHTML = visible.map(repoButton).join('');
			list.querySelectorAll('.bl-pick').forEach(function (btn) {
				btn.onclick = async function () {
					setBusy(true);
					note.textContent = tw('bl.linking');
					var problem = await linkRepo(btn.getAttribute('data-fn'));
					if (!problem) return modal.close();
					setBusy(false);
					note.textContent = problem;
				};
			});
		}
		if (search) search.oninput = render;
		render();
	}

	window.NaotaBackupLink = { mount: mount };
})();
