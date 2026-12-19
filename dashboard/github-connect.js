/* github-connect.js: GitHub for NAOTA chats (phase G1 of github-trong-chat-spec).
 *
 * This module draws three things:
 *   1. The GitHub card of the Connections page. GitHub is built in, so the card is always there,
 *      connected or not, and needs no Store pack. It connects with a token, or with the brain-backup
 *      token once the server has checked it. It also lists the repos cloned into this brain;
 *      "Remove from brain" deletes the local clone only (nothing on GitHub), and the server says no
 *      when that would lose work.
 *   2. The "GitHub repo" entry of the composer's + menu, which attaches repos to the open chat. A chat
 *      without a session id yet keeps the picks until its first message creates one (app.js then
 *      calls claimPending), the same way a pinned folder waits.
 *   3. A chip beside the pinned-folder chip that names the attached repos and opens the same panel.
 * The server never hands a token back. The pure helpers below are exported for the node tests.
 * Keep the long dash out of this file.
 */
(function () {
	'use strict';

	// ================= pure helpers (no DOM, tested in node) =================

	// The chip label: the first repo's short name, cut to `max`, then "+N" for the others.
	function chipText(names, max) {
		const picked = (names || []).filter(Boolean);
		if (picked.length === 0) return '';
		let label = String(picked[0]).split('/').pop();
		if (label.length > max) label = label.slice(0, max - 1) + '…';
		const others = picked.length - 1;
		return others > 0 ? `${label} +${others}` : label;
	}

	// How the picker lays the repos out: the chosen ones first ("Selected"), then everything else.
	// While nothing is typed in the search box, a chosen repo missing from the server's list is
	// added back, so its X stays reachable.
	function splitRows(items, chosen, query) {
		const picks = chosen || [];
		const rows = (items || []).slice();
		if (!String(query || '').trim()) {
			for (const name of picks) {
				if (!rows.some((row) => row.full_name === name))
					rows.unshift({ full_name: name, cloned: true });
			}
		}
		const isPicked = (row) => picks.indexOf(row.full_name) >= 0;
		const selected = rows.filter(isPicked);
		const rest = rows.filter((row) => !isPicked(row));
		return { selected: selected, rest: rest, all: selected.concat(rest) };
	}

	// A removal the server turned down because work would be lost. Edits not committed are gone for
	// good once removed; commits not pushed stay on the chat's local branch, so the words differ.
	const ASK_UNPUSHED = { text: 'gh.ask_unpushed', go: 'gh.ask_go' };
	const ASK_DIRTY = { text: 'gh.ask_dirty', go: 'gh.ask_drop' };
	function askSpec(question) {
		const words = question && question.risk === 'unpushed' ? ASK_UNPUSHED : ASK_DIRTY;
		return { text: words.text, go: words.go, n: (question && question.count) || 0 };
	}

	// What the chip's X says it removes: the repo by name, or how many when there are several.
	function removeLabel(names) {
		const picked = (names || []).filter(Boolean);
		if (picked.length > 1) return { key: 'gh.remove_all', vars: { n: picked.length } };
		return { key: 'gh.remove_chat', vars: { name: picked[0] || '' } };
	}

	// The status icon of one chat (spec 12.1), from the state the server reports.
	const STATE_KEYS = {
		working: 'gh.st_working',
		ready: 'gh.st_ready',
		merged: 'gh.st_merged',
		broken: 'gh.st_broken',
	};
	function iconSpec(icon) {
		const key = icon && icon.state ? STATE_KEYS[icon.state] : undefined;
		if (!key) return null;
		const classes = ['gh-st', 'gh-' + icon.state];
		if (icon.merged_warning) classes.push('gh-warn');
		if (icon.sub) classes.push('gh-sub-' + icon.sub);
		let subKey = '';
		if (icon.merged_warning) subKey = 'gh.st_post_red';
		else if (icon.sub) subKey = 'gh.sub_' + icon.sub;
		const busy = icon.state === 'working' && icon.running > 1;
		return { cls: classes.join(' '), key: key, count: busy ? icon.running : 0, subKey: subKey };
	}

	// The git step that comes before connecting, read from one answer of /github/git:
	//   ready      git is installed, the sign-in form can open
	//   installing the install runs; wait_user: macOS waits for a press on Install in Apple's dialog
	//   failed     the install was tried and did not work
	//   manual     Naota cannot install git on this machine (Linux with neither root nor sudo)
	//   error      no usable answer
	function gitPhase(answer) {
		if (!answer || answer.ok === false) return 'error';
		if (answer.has_git) return 'ready';
		if (answer.install !== 'installing') return answer.can_install ? 'failed' : 'manual';
		return answer.wait_user ? 'wait_user' : 'installing';
	}

	// Reads one answer of GET /github/status as 'on', 'off' or 'unknown'. Only a genuine server
	// reply ({ok: true, connected: true|false}) may say "not connected". A network failure, an
	// expired Naota session (401), a page that is not JSON or no reply at all tells nothing about
	// GitHub, so every screen shows "Could not check" with a retry. Drawing those as "Not connected"
	// once left the owner unable to tell the two apart after the account takeover.
	function statusState(answer) {
		const genuine =
			Boolean(answer) &&
			answer.ok !== false &&
			!answer.auth_required &&
			typeof answer.connected === 'boolean';
		if (!genuine) return 'unknown';
		return answer.connected ? 'on' : 'off';
	}

	// The line under "Could not check": a dictionary {key}, or the {text} the server sent.
	function unknownWhy(answer) {
		if (answer && answer.auth_required) return { key: 'gh.unknown_signed_out' };
		const said = answer && typeof answer.error === 'string' ? answer.error : '';
		if (said && said !== 'unauthorized') return { text: said };
		return { key: 'gh.err_net' };
	}

	const pure = {
		chipText: chipText,
		splitRows: splitRows,
		askSpec: askSpec,
		removeLabel: removeLabel,
		iconSpec: iconSpec,
		addToConnCount: addToConnCount,
		gitPhase: gitPhase,
		statusState: statusState,
		unknownWhy: unknownWhy,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = pure;
	if (typeof document === 'undefined') return;

	// ================= page helpers =================

	function tw(key, vars) {
		return window.t ? window.t(key, vars) : key;
	}
	function whyText(answer) {
		const reason = unknownWhy(answer);
		return reason.text || tw(reason.key);
	}
	// The error line for a failed answer: what the server said, else the network sentence.
	function errorText(answer) {
		return (answer && answer.error) || tw('gh.err_net');
	}
	function failed(answer) {
		return !answer || answer.ok === false;
	}

	// The "Connected" heading adds up the MCP accounts (data-n, written by console.js) and what each
	// built-in card contributes under its own data-* attribute (data-gh here, data-fb in
	// messenger-connect.js), so neither card wipes out the other's share. Returns the new total.
	function addToConnCount(key, n) {
		const heading = document.getElementById('connCount');
		if (!heading) return 0;
		heading.setAttribute('data-' + key, String(n));
		let total = 0;
		for (const attr of Array.from(heading.attributes)) {
			if (attr.name.startsWith('data-')) total += parseInt(attr.value, 10) || 0;
		}
		heading.textContent = tw('cs.cn_account_n', { so: total });
		return total;
	}

	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	}
	function lucide(name) {
		return typeof window.ic === 'function' ? window.ic(name) : '';
	}
	function infoButton() {
		return window.NaotaInfo ? window.NaotaInfo.btn(tw('info.more')) : '';
	}
	function infoPanel(html) {
		return window.NaotaInfo ? window.NaotaInfo.body(html) : `<div class="info-body">${html}</div>`;
	}
	// Calls `read`; an empty result or a throw falls back to `fallback()`.
	function readOr(read, fallback) {
		try {
			return read() || fallback();
		} catch (error) {
			return fallback();
		}
	}
	function chatBrainPath() {
		return readOr(
			() => window.NaotaSessions && window.NaotaSessions.brain(),
			() => 'brain',
		);
	}
	function pageBrainPath() {
		return readOr(() => window.currentBrainPath && window.currentBrainPath(), chatBrainPath);
	}
	function currentSid() {
		return readOr(
			() => window.NaotaSessions && window.NaotaSessions.current(),
			() => '',
		);
	}
	function isNarrow() {
		return Boolean(window.matchMedia && window.matchMedia('(max-width: 860px)').matches);
	}
	const pause = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
	const sessionPath = (sid) => '/github/session/' + encodeURIComponent(sid);

	// GET, or POST as form data when a body is given. Always resolves to an object.
	function api(url, body) {
		const request = { credentials: 'same-origin' };
		if (body) {
			const form = new FormData();
			for (const key of Object.keys(body)) form.append(key, body[key] == null ? '' : body[key]);
			request.method = 'POST';
			request.body = form;
		}
		return fetch(url, request)
			.then((response) => response.json().catch(() => ({ ok: false })))
			.catch(() => ({ ok: false, error: tw('gh.err_net') }));
	}

	// A form button: `kind` is its class (s-btn or s-btn-ghost), `field` its data-f name.
	function fieldButton(kind, field, label) {
		return `<button class="${kind}" type="button" data-f="${field}">${esc(label)}</button>`;
	}
	const STATUS_LINE = '<span class="lv-msg" role="status"></span>';

	function svgMarkup(cls, paint, body) {
		const classAttr = cls ? `class="${cls}" ` : '';
		return `<svg ${classAttr}viewBox="0 0 24 24" ${paint} aria-hidden="true">${body}</svg>`;
	}
	function outline(width, extra) {
		return `fill="none" stroke="currentColor" stroke-width="${width}"${extra || ''}`;
	}
	const GITHUB_MARK = svgMarkup(
		'cp-ic',
		'fill="currentColor"',
		'<path d="M12 .5a11.5 11.5 0 0 0-3.64 22.41c.58.1.79-.25.79-.56v-2c-3.2.7-3.88-1.37-3.88-1.37-.52-1.33-1.28-1.69-1.28-1.69-1.05-.71.08-.7.08-.7 1.16.08 1.77 1.2 1.77 1.2 1.03 1.77 2.7 1.26 3.36.96.1-.75.4-1.26.73-1.55-2.55-.29-5.24-1.28-5.24-5.69 0-1.26.45-2.29 1.19-3.1-.12-.29-.52-1.46.11-3.05 0 0 .97-.31 3.17 1.18a11 11 0 0 1 5.78 0c2.2-1.49 3.17-1.18 3.17-1.18.63 1.59.23 2.76.11 3.05.74.81 1.19 1.84 1.19 3.1 0 4.42-2.69 5.39-5.26 5.68.41.36.78 1.06.78 2.14v3.17c0 .31.21.67.8.56A11.5 11.5 0 0 0 12 .5z"/>',
	);
	const TICK_SVG = svgMarkup('cp-ic', outline('2.4'), '<path d="M5 12l5 5 9-10"/>');
	const BRANCH_SVG = svgMarkup(
		'cp-ic',
		outline('2'),
		'<circle cx="6" cy="5" r="2.2"/><circle cx="6" cy="19" r="2.2"/><circle cx="18" cy="7" r="2.2"/><path d="M6 7.2v9.6M18 9.2c0 5-6 4-11 7.6"/>',
	);
	const CHEVRON_SVG = svgMarkup('cp-chev', outline('2'), '<path d="M9 6l6 6-6 6"/>');
	const BACK_SVG = svgMarkup('cp-ic', outline('2'), '<path d="M15 6l-6 6 6 6"/>');
	const PLUS_SVG = svgMarkup('cp-ic', outline('2'), '<path d="M12 5v14M5 12h14"/>');
	const CLOSE_SVG = svgMarkup(
		'cp-ic',
		outline('2.2', ' stroke-linecap="round"'),
		'<path d="M6 6l12 12M18 6L6 18"/>',
	);

	// ================= 1. the card on the Connections page =================

	let cardMount = null;

	function cardHeadMarkup(status) {
		const on = status.connected;
		let line = esc(on ? tw('gh.card_desc') : tw('gh.not_connected'));
		if (on && status.source === 'backup') line += ' · ' + esc(tw('gh.uses_backup'));
		if (on && status.source === 'app') line += ' · ' + esc(tw('gh.uses_app'));
		return (
			`<div class="prov-head"><span class="conn-ico gh-logo">${GITHUB_MARK}</span>` +
			`<div class="prov-info"><div class="prov-name">GitHub${infoButton()}</div>` +
			`<div class="prov-status j-clamp2">${line}</div>${infoPanel(esc(tw('gh.intro')))}</div></div>`
		);
	}
	function cardNotesMarkup(status) {
		const note = (text) => `<div class="lv-note">${esc(text)}</div>`;
		const on = status.connected;
		let notes = '';
		if (on && status.missing && status.missing.length) {
			notes += note(tw('gh.missing_scopes', { scopes: status.missing.join(', ') }));
		}
		if (on && status.source === 'app' && status.installs === 0) notes += note(tw('gh.no_install'));
		// Without git, Connect installs it first (ensureGit), so the note only says so; a card that
		// is already connected gets an Install git chip instead.
		if (status.has_git === false) notes += note(on ? tw('gh.no_git') : tw('gh.no_git_auto'));
		return notes;
	}
	// The cloned repos open in a popup, like the bot cards on the Chatbot page: a brain can hold many
	// repos, and an inline list made the Connections page very long. The card keeps one row of counts.
	function cardReposMarkup(status, clones) {
		if (!status.connected || clones.length === 0) return '';
		const chats = clones.reduce((sum, repo) => sum + (repo.chats || 0), 0);
		const count = (text) => `<span class="cb-st-chip">${esc(text)}</span>`;
		const chatCount = chats ? count(tw('gh.local_chats', { n: chats })) : '';
		return (
			'<button type="button" class="cb-st gh-more" data-gh-repos aria-haspopup="dialog">' +
			`<span class="cb-st-chips">${count(tw('gh.repos_n', { n: clones.length }))}${chatCount}</span>` +
			`<span class="cb-st-more">${esc(tw('gh.view'))} ${lucide('chevron-right')}</span></button>`
		);
	}
	// Like the other connection cards, the account is a chip with a green dot. Repos are picked in
	// the chat box, so "Pick repos for Naota" only appears while the app is installed on no account,
	// when the chat's list would come up empty.
	function cardAccountsMarkup(status) {
		if (!status.connected) {
			return `<button class="conn-chip add" type="button" data-gh-open>＋ ${esc(tw('gh.connect'))}</button>`;
		}
		const who = status.login ? '@' + status.login : 'GitHub';
		const chips = [
			`<span class="conn-chip gh-acc"><span class="cdot hok">●</span> ${esc(who)}</span>`,
		];
		const viaApp = status.source === 'app';
		if (viaApp && status.install_url && status.installs === 0) {
			chips.push(
				`<a class="conn-chip add" target="_blank" rel="noopener" href="${esc(status.install_url)}">${esc(tw('gh.pick_repos'))}</a>`,
			);
		}
		if (status.has_git === false) {
			chips.push(
				`<button class="conn-chip add" type="button" data-gh-git>${esc(tw('gh.git_install'))}</button>`,
			);
		}
		const change = viaApp ? tw('gh.change_account') : tw('gh.change_token');
		chips.push(`<button class="conn-chip" type="button" data-gh-open>${esc(change)}</button>`);
		chips.push(
			`<button class="conn-chip" type="button" data-gh-off>${esc(tw('gh.disconnect'))}</button>`,
		);
		return chips.join('');
	}
	function cardMarkup(status, clones) {
		const accounts = `<div class="conn-accounts">${cardAccountsMarkup(status)}</div>`;
		const body = cardHeadMarkup(status) + cardNotesMarkup(status) + cardReposMarkup(status, clones);
		return `<div class="prov-card conn-card gh-card">${body}${accounts}</div>`;
	}
	// The card when the check failed: "Could not check", the reason and a retry. The connection count
	// stays as it was, since nobody knows whether GitHub should count.
	function uncheckedCardMarkup(status) {
		const head =
			`<div class="prov-head"><span class="conn-ico gh-logo">${GITHUB_MARK}</span>` +
			`<div class="prov-info"><div class="prov-name">GitHub</div><div class="prov-status j-clamp2">${esc(tw('gh.status_unknown'))}</div></div></div>`;
		const retry = `<div class="conn-accounts"><button class="conn-chip" type="button" data-gh-retry>${esc(tw('common.retry'))}</button></div>`;
		return `<div class="prov-card conn-card gh-card gh-unknown">${head}<div class="lv-note">${esc(whyText(status))}</div>${retry}</div>`;
	}

	async function refreshCard(fresh) {
		if (!cardMount) return;
		const status = await api(fresh === true ? '/github/status?refresh=1' : '/github/status');
		if (!cardMount) return;
		if (statusState(status) === 'unknown') {
			cardMount.innerHTML = uncheckedCardMarkup(status);
			const retry = cardMount.querySelector('[data-gh-retry]');
			if (retry) {
				retry.onclick = () => {
					retry.disabled = true;
					refreshCard(true);
				};
			}
			return;
		}
		let clones = [];
		if (status.connected) {
			const listing = await api('/github/local?brain=' + encodeURIComponent(pageBrainPath()));
			clones = (listing && listing.items) || [];
		}
		cardMount.innerHTML = cardMarkup(status, clones);
		// A connected GitHub counts as a connection: in the heading, and the "nothing connected yet"
		// line must not stay under it.
		const total = addToConnCount('gh', status.connected ? 1 : 0);
		const emptyLine = document.querySelector('#connList > .mp-empty');
		if (emptyLine) emptyLine.hidden = total > 0;
		wireCard(status, clones);
	}
	function wireCard(status, clones) {
		const hook = (selector, handler) => {
			const button = cardMount.querySelector(selector);
			if (button) button.onclick = handler;
		};
		hook('[data-gh-open]', () => beginConnect(status));
		hook('[data-gh-off]', async () => {
			if (!window.confirm(tw('gh.disconnect_q'))) return;
			await api('/github/disconnect', {});
			refreshCard();
		});
		hook('[data-gh-repos]', () => showClonedRepos(clones));
		hook('[data-gh-git]', () =>
			ensureGit(() => window.NaotaConnModal && window.NaotaConnModal.close()),
		);
	}

	// The auto-merge line of a repo row, drawn here and again when its switch flips.
	function autoMergeLabel(on) {
		return BRANCH_SVG + esc(on ? tw('gh.auto_merge') : tw('gh.auto_merge_off'));
	}
	// One cloned repo, in the look of the Tasks page: the repo, a meta line, the auto-merge switch
	// and a "..." button for Checks, Numbers and Remove (the same kind of sheet the Tasks page opens).
	function cloneRowMarkup(repo) {
		const merging = repo.auto_merge !== false;
		const fullName = repo.full_name;
		const segments = String(fullName).split('/');
		const shortName = segments.pop();
		const owner = segments.join('/');
		const ownerPart = owner ? `<span class="gh-rown">${esc(owner)}/</span>` : '';
		const reviewPart =
			repo.review && repo.review.on
				? `<span class="gh-on">${lucide('eye')}${esc(tw('gh.review_on_meta'))}</span>`
				: '';
		const switchName = esc(tw('gh.auto_merge'));
		return (
			`<div class="gh-rrow${merging ? '' : ' off'}"><span class="gh-rav">${GITHUB_MARK}</span>` +
			`<div class="gh-rbody"><span class="gh-rti" title="${esc(fullName)}">${ownerPart}${esc(shortName)}</span>` +
			`<span class="gh-rmeta"><span>${lucide('message-circle')}${esc(tw('gh.local_chats', { n: repo.chats || 0 }))}</span>` +
			`<span data-gh-am class="${merging ? 'gh-on' : ''}">${autoMergeLabel(merging)}</span>${reviewPart}</span></div>` +
			`<button type="button" class="gh-sw" role="switch" aria-checked="${merging}" aria-label="${switchName}" title="${switchName}" data-gh-auto="${esc(fullName)}"><span></span></button>` +
			`<button type="button" class="gh-dots" aria-label="${esc(tw('gh.more'))}" aria-haspopup="dialog" data-gh-menu="${esc(fullName)}">${lucide('ellipsis')}</button></div>`
		);
	}
	// The "..." sheet of one repo, laid over the dialog like the action sheet of the Tasks page.
	function openRepoActions(name) {
		const safeName = esc(name);
		const sheet = document.createElement('div');
		sheet.className = 'gh-sheet-host';
		sheet.innerHTML =
			`<div class="gh-sheet-scrim" data-gh-close></div><div class="gh-sheet" role="dialog" aria-modal="true" aria-label="${safeName}">` +
			`<div class="gh-sheet-h"><b>${safeName}</b><button type="button" class="gh-x" data-gh-close aria-label="${esc(tw('gh.close'))}">${lucide('x')}</button></div>` +
			`<div class="gh-sheet-b"><button type="button" class="gh-mi" data-gh-checks="${safeName}">${lucide('terminal')}${esc(tw('gh.checks'))}</button>` +
			`<button type="button" class="gh-mi" data-gh-review="${safeName}">${lucide('eye')}${esc(tw('gh.review'))}</button>` +
			`<button type="button" class="gh-mi" data-gh-metrics="${safeName}">${lucide('chart-column')}${esc(tw('gh.metrics'))}</button>` +
			`<button type="button" class="gh-mi danger" data-gh-remove="${safeName}">${lucide('trash-2')}${esc(tw('gh.remove_brain'))}</button></div></div>`;
		document.body.appendChild(sheet);
		const close = () => {
			sheet.remove();
			document.removeEventListener('keydown', onKey, true);
		};
		function onKey(event) {
			if (event.key !== 'Escape') return;
			event.stopPropagation();
			close();
		}
		document.addEventListener('keydown', onKey, true);
		sheet.querySelectorAll('[data-gh-close]').forEach((button) => {
			button.onclick = close;
		});
		const firstItem = sheet.querySelector('.gh-mi');
		if (firstItem) firstItem.focus();
		return { el: sheet, close: close };
	}

	// The popup with this brain's cloned repos. Checks, Numbers and Cross review open in the same
	// dialog and come back here.
	function showClonedRepos(clones) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const reopen = () => showClonedRepos(clones);
		const rows = clones.map((repo) => cloneRowMarkup(repo)).join('');
		const dialog = modal.open(
			modal.head(esc(tw('gh.local_head', { n: clones.length })) + infoButton()) +
				`<div class="conn-form gh-local">${infoPanel(esc(tw('gh.local_how')))}<div class="gh-rlist">${rows}</div>` +
				'<div class="lv-msg" role="status" data-gh-msg></div></div>',
			720,
		);
		dialog.querySelectorAll('[data-gh-auto]').forEach((toggle) => {
			toggle.onclick = () => flipAutoMerge(toggle);
		});
		dialog.querySelectorAll('[data-gh-menu]').forEach((dots) => {
			dots.onclick = () => wireActions(dots);
		});

		function flipAutoMerge(toggle) {
			const fullName = toggle.getAttribute('data-gh-auto');
			const turnOn = toggle.getAttribute('aria-checked') !== 'true';
			for (const repo of clones) if (repo.full_name === fullName) repo.auto_merge = turnOn;
			toggle.setAttribute('aria-checked', String(turnOn));
			const row = toggle.closest('.gh-rrow');
			const meta = row && row.querySelector('[data-gh-am]');
			if (row) row.classList.toggle('off', !turnOn);
			if (meta) {
				meta.className = turnOn ? 'gh-on' : '';
				meta.innerHTML = autoMergeLabel(turnOn);
			}
			api('/github/local/automerge', {
				brain: pageBrainPath(),
				full_name: fullName,
				on: turnOn ? '1' : '0',
			});
		}

		function wireActions(dots) {
			const actions = openRepoActions(dots.getAttribute('data-gh-menu'));
			const each = (attr, handler) => {
				actions.el.querySelectorAll(`[${attr}]`).forEach((button) => {
					button.onclick = () => handler(button.getAttribute(attr));
				});
			};
			each('data-gh-metrics', (name) => {
				actions.close();
				showRepoNumbers(name, reopen);
			});
			each('data-gh-checks', (name) => {
				actions.close();
				showCheckCommands(name, reopen);
			});
			each('data-gh-review', (name) => {
				const record = clones.filter((repo) => repo.full_name === name)[0] || {};
				actions.close();
				showReviewSettings(name, record, (review) => {
					record.review = review;
					showClonedRepos(clones);
				});
			});
			each('data-gh-remove', async (name) => {
				actions.close();
				if (!window.confirm(tw('gh.remove_q', { name: name }))) return;
				const notice = dialog.querySelector('[data-gh-msg]');
				if (notice) notice.textContent = '';
				dots.disabled = true;
				const answer = await api('/github/local/remove', {
					brain: pageBrainPath(),
					full_name: name,
				});
				dots.disabled = false;
				if (failed(answer)) {
					if (notice) notice.textContent = errorText(answer);
					return;
				}
				clones = clones.filter((repo) => repo.full_name !== name);
				refreshCard();
				if (clones.length) showClonedRepos(clones);
				else modal.close();
			});
		}
	}

	// The engines that can review right now, as <option>s. The empty value means the chat's own
	// engine and model, which is the default.
	function reviewerOptionsMarkup(selected) {
		return api('/github/reviewers').then((answer) => {
			const engines = (answer && answer.items) || [];
			if (selected && !engines.some((engine) => engine.provider === selected)) {
				engines.push({ provider: selected, label: selected });
			}
			const options = engines.map((engine) => {
				const mark = engine.provider === selected ? ' selected' : '';
				return `<option value="${esc(engine.provider)}"${mark}>${esc(engine.label)}</option>`;
			});
			return `<option value="">${esc(tw('gh.review_default'))}</option>` + options.join('');
		});
	}
	// Cross review of one repo. Off by default; on means Naota reviews every green commit before
	// it merges.
	async function showReviewSettings(name, record, done) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const current = record.review || { on: false, provider: '' };
		const switchName = esc(tw('gh.review_switch'));
		const dialog = modal.open(
			modal.head(esc(tw('gh.review_head', { name: name }))) +
				'<div class="conn-form gh-form">' +
				`<div class="gh-rv-line"><span>${switchName}</span>${infoButton()}` +
				`<button type="button" class="gh-sw" role="switch" aria-checked="${Boolean(current.on)}" aria-label="${switchName}" data-f="on"><span></span></button></div>` +
				infoPanel(esc(tw('gh.review_how'))) +
				`<div class="si-field"><label>${esc(tw('gh.review_by'))}</label><select class="js-input" data-f="prov"><option value="">${esc(tw('gh.loading'))}</option></select></div>` +
				'<div class="lv-form-act">' +
				fieldButton('s-btn', 'save', tw('gh.save')) +
				fieldButton('s-btn-ghost', 'cancel', tw('gh.cancel')) +
				STATUS_LINE +
				'</div></div>',
			560,
		);
		const form = dialog.querySelector('.gh-form');
		const toggle = form.querySelector('[data-f="on"]');
		const picker = form.querySelector('[data-f="prov"]');
		const notice = form.querySelector('.lv-msg');
		toggle.onclick = () => {
			toggle.setAttribute('aria-checked', String(toggle.getAttribute('aria-checked') !== 'true'));
		};
		reviewerOptionsMarkup(current.provider || '').then((options) => {
			picker.innerHTML = options;
		});
		form.querySelector('[data-f="cancel"]').onclick = () => {
			if (done) done(current);
			else modal.close();
		};
		form.querySelector('[data-f="save"]').onclick = async () => {
			notice.textContent = '';
			const on = toggle.getAttribute('aria-checked') === 'true';
			const answer = await api('/github/local/review', {
				brain: pageBrainPath(),
				full_name: name,
				on: on ? '1' : '0',
				provider: picker.value,
			});
			if (failed(answer)) {
				notice.textContent = errorText(answer);
				return;
			}
			if (done) done(answer.review || { on: on, provider: picker.value });
			else modal.close();
		};
	}
	// The local check commands of one repo (spec 7.2): suggested from its CI, editable, one per line.
	async function showCheckCommands(name, back) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const query =
			'?brain=' + encodeURIComponent(pageBrainPath()) + '&full_name=' + encodeURIComponent(name);
		const saved = await api('/github/local/checks' + query);
		if (failed(saved)) {
			window.alert(errorText(saved));
			return;
		}
		// A command spread over several lines is written back with shell continuations.
		const commands = (saved.checks || []).map((check) => String(check.run).replace(/\n/g, ' \\\n'));
		const origin = saved.custom ? tw('gh.checks_custom') : tw('gh.checks_suggested');
		const dialog = modal.open(
			modal.head(esc(tw('gh.checks_head', { name: name }))) +
				'<div class="conn-form gh-form">' +
				`<div class="si-field"><label>${esc(tw('gh.checks_label'))}${infoButton()}</label>${infoPanel(esc(tw('gh.checks_how')))}` +
				'<textarea class="js-input gh-checks-box" data-f="cmds" rows="8" spellcheck="false"></textarea></div>' +
				`<div class="lv-meta">${esc(origin)}</div>` +
				'<div class="lv-form-act">' +
				fieldButton('s-btn', 'save', tw('gh.save')) +
				fieldButton('s-btn-ghost', 'reset', tw('gh.checks_reset')) +
				fieldButton('s-btn-ghost', 'cancel', tw('gh.cancel')) +
				STATUS_LINE +
				'</div></div>',
			640,
		);
		const form = dialog.querySelector('.gh-form');
		const editor = form.querySelector('[data-f="cmds"]');
		const notice = form.querySelector('.lv-msg');
		editor.value = commands.join('\n');
		const leave = () => (back ? back() : modal.close());
		async function store(fields) {
			notice.textContent = '';
			const answer = await api(
				'/github/local/checks',
				Object.assign({ brain: pageBrainPath(), full_name: name }, fields),
			);
			if (failed(answer)) {
				notice.textContent = errorText(answer);
				return;
			}
			leave();
		}
		form.querySelector('[data-f="save"]').onclick = () => {
			store({ commands: editor.value });
		};
		form.querySelector('[data-f="reset"]').onclick = () => {
			store({ reset: '1' });
		};
		form.querySelector('[data-f="cancel"]').onclick = () => {
			leave();
		};
	}
	// Numbers per engine and model for one repo (spec 13.2), so a model is chosen on data.
	async function showRepoNumbers(name, back) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const answer = await api('/github/local/metrics?full_name=' + encodeURIComponent(name));
		const stats = (answer && answer.rows) || [];
		let table = `<div class="mp-empty">${esc(tw('gh.m_none'))}</div>`;
		if (stats.length) {
			const headings = [
				tw('gh.m_model'),
				tw('gh.m_jobs'),
				tw('gh.m_first'),
				tw('gh.m_rounds'),
				tw('gh.m_findings'),
				tw('gh.m_minutes'),
			];
			const head = headings.map((label) => `<th>${esc(label)}</th>`).join('');
			const body = stats
				.map((stat) => {
					const cells = [
						esc(stat.engine + (stat.model ? ' · ' + stat.model : '')),
						stat.jobs,
						stat.first_push_green_pct + '%',
						stat.avg_fix_rounds,
						stat.review_findings,
						stat.avg_minutes,
					];
					return '<tr>' + cells.map((cell) => `<td>${cell}</td>`).join('') + '</tr>';
				})
				.join('');
			table = `<div class="gh-table-wrap"><table class="gh-table"><thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>`;
		}
		const backRow = back
			? `<div class="lv-form-act">${fieldButton('s-btn-ghost', 'back', tw('gh.back'))}</div>`
			: '';
		const dialog = modal.open(
			modal.head(esc(tw('gh.metrics_head', { name: name }))) +
				`<div class="conn-form">${infoPanel(esc(tw('gh.metrics_how')))}${table}${backRow}</div>`,
			680,
		);
		const backButton = dialog.querySelector('[data-f="back"]');
		if (backButton) backButton.onclick = back;
	}

	// Connecting checks for git first: repos are cloned with git, so a machine without it gets git
	// installed before the sign-in form, instead of a card that connects and then clones nothing.
	function beginConnect(status) {
		if (status && status.has_git === false) {
			ensureGit((gitAnswer) => showConnectDialog(status, gitAnswer));
		} else {
			showConnectDialog(status);
		}
	}

	// The git step. It asks the server to install git when missing (the server answers at once when
	// git is already there), polls while the install runs, then calls `next(answer)`. Closing the
	// dialog does not stop the install: pressing Connect again finds the same install running. A
	// failure shows the command to run by hand, Try again, and a way to go on without git.
	async function ensureGit(next) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const dialog = modal.open(
			modal.head(esc(tw('gh.git_head'))) +
				`<div class="conn-form gh-form gh-git"><div class="pg-loading" role="status">${esc(tw('gh.git_checking'))}</div></div>`,
			560,
		);
		const step = dialog.querySelector('.gh-git');
		const stillOpen = () => step.isConnected && dialog.classList.contains('open');
		let answer = await api('/github/git/install', {});
		let phase = gitPhase(answer);
		while (phase === 'installing' || phase === 'wait_user') {
			if (!stillOpen()) return;
			const waiting = phase === 'wait_user' ? tw('gh.git_wait_apple') : tw('gh.git_installing');
			step.innerHTML =
				`<div class="pg-loading" role="status" aria-live="polite">${esc(waiting)}</div>` +
				`<div class="lv-meta">${esc(tw('gh.git_bg'))}</div>`;
			await pause(2500);
			if (!stillOpen()) return;
			answer = await api('/github/git');
			phase = gitPhase(answer);
		}
		if (!stillOpen()) return;
		if (phase === 'ready') {
			refreshCard();
			next(answer);
			return;
		}
		let reason = tw('gh.git_manual');
		if (phase !== 'manual') {
			reason =
				(answer && answer.error) || (phase === 'error' ? tw('gh.err_net') : tw('gh.git_failed'));
		}
		// One button serves both cases: the server looks for git before installing, so after a
		// manual install it simply finds it.
		const retryLabel = phase === 'manual' ? tw('gh.git_recheck') : tw('gh.git_retry');
		const manual =
			answer && answer.manual
				? `<div class="lv-meta">${esc(tw('gh.git_cmd', { btn: retryLabel }))}</div><pre class="gh-git-cmd">${esc(answer.manual)}</pre>`
				: '';
		const guide =
			answer && answer.manual_url
				? `<a class="s-btn-ghost" target="_blank" rel="noopener" href="${esc(answer.manual_url)}">${esc(tw('gh.git_page'))}</a>`
				: '';
		step.innerHTML =
			`<div class="lv-note">${esc(reason)}</div>${manual}<div class="lv-form-act">` +
			fieldButton('s-btn', 'retry', retryLabel) +
			guide +
			fieldButton('s-btn-ghost', 'skip', tw('gh.git_skip')) +
			'</div>';
		step.querySelector('[data-f="retry"]').onclick = () => {
			ensureGit(next);
		};
		step.querySelector('[data-f="skip"]').onclick = () => {
			next(null);
		};
	}

	// The connect dialog: "Sign in with GitHub" first (the device flow of the NAOTA GitHub App, with
	// no token to create or copy), a pasted token under it for whoever prefers that, and the
	// brain-backup token when one exists. `gitAnswer` is the git step's answer when it ran; a git
	// installed on this visit is announced at the top of the form.
	function showConnectDialog(status, gitAnswer) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const appSignIn = !status || status.app_signin !== false; // no registered app: token only
		const justInstalled = gitAnswer && gitAnswer.install === 'ok' && gitAnswer.has_git;
		const version = justInstalled && gitAnswer.version ? ' ' + gitAnswer.version : '';
		const gitLine = justInstalled
			? `<div class="lv-meta gh-git-ok">${TICK_SVG}<span>${esc(tw('gh.git_ok', { v: version }))}</span></div>`
			: '';
		const signInPart = appSignIn
			? `<div class="gh-signin"><button class="s-btn gh-signin-btn" type="button" data-f="signin">${GITHUB_MARK}<span>${esc(tw('gh.signin'))}</span></button>${infoButton()}</div>` +
				infoPanel(esc(tw('gh.signin_how'))) +
				`<div class="lv-meta">${esc(tw('gh.signin_sub'))}</div>` +
				`<div class="gh-or"><span>${esc(tw('gh.or_token'))}</span></div>`
			: '';
		const backupButton =
			status && status.backup_token
				? fieldButton('s-btn-ghost', 'backup', tw('gh.use_backup'))
				: '';
		const dialog = modal.open(
			modal.head(esc(tw('gh.dialog_head'))) +
				`<div class="conn-form gh-form">${gitLine}${signInPart}` +
				`<div class="si-field"><label>${esc(tw('gh.token'))}${infoButton()}</label>${infoPanel(esc(tw('gh.token_how')))}` +
				`<input class="js-input" data-f="token" type="text" data-secret autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="${esc(tw('gh.token_ph'))}"></div>` +
				'<div class="lv-form-act">' +
				fieldButton('s-btn-ghost', 'go', tw('gh.connect')) +
				backupButton +
				fieldButton('s-btn-ghost', 'cancel', tw('gh.cancel')) +
				STATUS_LINE +
				'</div></div>',
			560,
		);
		const form = dialog.querySelector('.gh-form');
		const notice = form.querySelector('.lv-msg');
		const tokenBox = () => form.querySelector('[data-f="token"]');
		const setBusy = (busy) => {
			form.querySelectorAll('button').forEach((button) => {
				button.disabled = busy;
			});
		};
		async function submit(fields) {
			notice.textContent = tw('gh.checking');
			setBusy(true);
			const answer = await api('/github/connect', fields);
			setBusy(false);
			form.querySelector('[data-f="token"]').value = ''; // used once; never kept in the page
			if (failed(answer)) {
				notice.textContent = errorText(answer);
				return;
			}
			modal.close();
			refreshCard();
			tellConnected();
		}
		const signInButton = form.querySelector('[data-f="signin"]');
		if (signInButton) {
			signInButton.onclick = () => {
				deviceSignIn();
			};
		}
		form.querySelector('[data-f="go"]').onclick = () => {
			submit({ token: tokenBox().value.trim() });
		};
		const backup = form.querySelector('[data-f="backup"]');
		if (backup) {
			backup.onclick = () => {
				submit({ use_backup: '1' });
			};
		}
		form.querySelector('[data-f="cancel"]').onclick = () => {
			modal.close();
		};
	}

	// The device flow, step by step in one dialog: fetch a code, show it with "Open GitHub" and
	// "Copy", poll until the person presses Authorize, then offer "Pick repos for Naota" when the app
	// is not installed anywhere yet.
	async function deviceSignIn() {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		let dialog = modal.open(
			modal.head(esc(tw('gh.dialog_head'))) +
				`<div class="conn-form gh-form"><div class="lv-meta">${esc(tw('gh.loading'))}</div></div>`,
			560,
		);
		const grant = await api('/github/oauth/start', {});
		if (failed(grant)) {
			dialog.querySelector('.gh-form').innerHTML =
				`<div class="lv-note">${esc(errorText(grant))}</div>` +
				`<div class="lv-form-act">${fieldButton('s-btn', 'retry', tw('gh.signin'))}</div>`;
			dialog.querySelector('[data-f="retry"]').onclick = () => {
				deviceSignIn();
			};
			return;
		}
		const verifyUrl = grant.verification_uri || 'https://github.com/login/device';
		dialog = modal.open(
			modal.head(esc(tw('gh.dialog_head'))) +
				'<div class="conn-form gh-form gh-device">' +
				`<div class="lv-meta">${esc(tw('gh.code_how'))}</div>` +
				`<div class="gh-code" data-f="code" aria-label="${esc(tw('gh.code_label'))}">${esc(grant.user_code)}</div>` +
				`<div class="lv-form-act"><a class="s-btn" data-f="open" target="_blank" rel="noopener" href="${esc(verifyUrl)}">${esc(tw('gh.open_github'))}</a>` +
				fieldButton('s-btn-ghost', 'copy', tw('gh.copy')) +
				fieldButton('s-btn-ghost', 'cancel', tw('gh.cancel')) +
				'</div>' +
				`<div class="lv-msg" role="status" data-f="msg">${esc(tw('gh.waiting'))}</div></div>`,
			560,
		);
		const form = dialog.querySelector('.gh-form');
		const notice = form.querySelector('[data-f="msg"]');
		function copyCode() {
			try {
				navigator.clipboard.writeText(grant.user_code).then(
					() => {
						notice.textContent = tw('gh.copied');
					},
					() => {},
				);
			} catch (error) {}
		}
		copyCode();
		// The code is on screen first and the link is a real tap, so no popup blocker interferes,
		// and that tap copies the code again (the first copy fails when the page had no focus).
		form.querySelector('[data-f="open"]').addEventListener('click', copyCode);
		form.querySelector('[data-f="copy"]').onclick = copyCode;
		let waiting = true;
		const stillOpen = () => waiting && form.isConnected && dialog.closest('.mp-overlay.open');
		form.querySelector('[data-f="cancel"]').onclick = () => {
			waiting = false;
			api('/github/oauth/cancel', {});
			modal.close();
		};
		const interval = Math.max(1, grant.interval || 5) * 1000;
		for (;;) {
			await pause(interval);
			if (!stillOpen()) {
				if (waiting) api('/github/oauth/cancel', {});
				return;
			}
			const poll = await api('/github/oauth/poll', {});
			if (!stillOpen()) return;
			if (poll && poll.status === 'pending') continue;
			if (failed(poll) || poll.status === 'error') {
				notice.textContent = errorText(poll);
				form.querySelector('[data-f="open"]').remove();
				const restart = form.querySelector('[data-f="copy"]');
				restart.textContent = tw('gh.signin');
				restart.onclick = () => {
					deviceSignIn();
				};
				return;
			}
			refreshCard();
			tellConnected();
			if (poll.installs === 0) showPickReposStep(poll);
			else modal.close();
			return;
		}
	}
	// Signed in, but the app is installed on no account yet: the last step is picking repos on GitHub.
	function showPickReposStep(status) {
		const modal = window.NaotaConnModal;
		if (!modal) return;
		const dialog = modal.open(
			modal.head(esc(tw('gh.signed_in', { login: status.login || '?' }))) +
				'<div class="conn-form gh-form">' +
				`<div class="lv-meta">${esc(tw('gh.pick_repos_how'))}</div>` +
				`<div class="lv-form-act"><a class="s-btn" target="_blank" rel="noopener" href="${esc(status.install_url || '')}">${esc(tw('gh.pick_repos'))}</a>` +
				fieldButton('s-btn-ghost', 'done', tw('gh.done')) +
				'</div></div>',
			560,
		);
		dialog.querySelector('[data-f="done"]').onclick = () => {
			modal.close();
			refreshCard();
			tellConnected();
		};
	}
	function mountCard(el) {
		cardMount = el || null;
		if (cardMount) refreshCard();
	}
	// Screens that depend on the connection (the brain-backup box of backup-link.js) hear of a new
	// sign-in through this event.
	function tellConnected() {
		try {
			window.dispatchEvent(new CustomEvent('naota:github-connected'));
		} catch (error) {}
	}
	// The Connect dialog of the card, opened from another screen (backup-link.js).
	async function connectFromElsewhere() {
		const status = await api('/github/status');
		beginConnect(status && status.ok !== false ? status : {});
	}

	// ================= 2 and 3. repos of the open chat: + menu panel and chip =================

	// What the server says the chat holds, and the picks an empty chat keeps until its first message.
	let chatRepos = [];
	let pendingNames = null;
	let pendingBrain = '';
	let pendingBases = {};
	// Bumped by every request whose answer redraws the chip, so a late answer is dropped.
	let requestSeq = 0;
	let chatIcon = null;
	// Set when the chip's X hit a repo with unsaved work: the picker then opens on that question.
	let questionOnOpen = null;

	function attachedNames() {
		return chatRepos.map((repo) => repo.full_name);
	}
	function broadcastRepos() {
		try {
			const detail = { sid: currentSid(), repos: chatRepos };
			window.dispatchEvent(new CustomEvent('naota:github-repos-changed', { detail: detail }));
		} catch (error) {}
	}

	// The chip sits in the tray over the composer card (#cpCtx), after the pinned folder; it used to
	// crowd the model and Effort chips in the card's button row. It is a group: the name opens the
	// panel, the status icon opens the work panel, and the X at the end takes the repos off the chat.
	function drawChip() {
		const tray = document.getElementById('cpCtx');
		if (!tray) return;
		let chip = document.getElementById('ghChip');
		const shown = pendingNames ? pendingNames : attachedNames();
		if (!shown.length) {
			if (chip) chip.remove();
			syncTray(tray);
			return;
		}
		if (!chip) chip = createChip();
		if (chip.parentElement !== tray || chip.nextElementSibling) tray.appendChild(chip);
		syncTray(tray);
		const base = chipBaseBranch();
		const branchNote = base ? tw('gh.chip_branch', { branch: base }) : '';
		const removal = removeLabel(shown);
		const removeText = esc(tw(removal.key, removal.vars));
		chip.title = shown.join('\n') + (base ? '\n' + branchNote : '');
		const openLabel =
			tw('gh.chip_label', { names: shown.join(', ') }) + (base ? ', ' + branchNote : '');
		const branchTag = base ? `<span class="gh-chip-br">${BRANCH_SVG}${esc(base)}</span>` : '';
		chip.innerHTML =
			`<button type="button" class="cp-pin-open" aria-label="${esc(openLabel)}">${GITHUB_MARK}` +
			`<span>${esc(chipText(shown, isNarrow() ? 28 : 44))}</span>${branchTag}</button>` +
			(chatIcon ? stateIconMarkup(chatIcon) : '') +
			`<button type="button" class="cp-pin-x" title="${removeText}" aria-label="${removeText}">${CLOSE_SVG}</button>`;
	}
	function createChip() {
		const chip = document.createElement('span');
		chip.id = 'ghChip';
		chip.className = 'cp-pin gh-chip';
		chip.addEventListener('click', onChipClick);
		chip.addEventListener('keydown', (event) => {
			const activates = event.key === 'Enter' || event.key === ' ';
			if (activates && event.target.closest && event.target.closest('.gh-st')) {
				event.preventDefault();
				onChipClick(event);
			}
		});
		return chip;
	}
	function onChipClick(event) {
		event.stopPropagation();
		const target = event.target && event.target.closest ? event.target : null;
		if (target && target.closest('.cp-pin-x')) {
			removeChipRepos();
			return;
		}
		if (target && target.closest('.gh-st')) {
			openWorkPanel(currentSid());
			return;
		}
		if (window.NaotaComposerMenu) window.NaotaComposerMenu.openItem('github');
	}
	// The chip's X: every repo it names leaves the chat, one request after another. The first repo
	// holding unsaved work stops the run and stays; the picker then opens on it with the question
	// "keep it, or remove it anyway" (questionOnOpen).
	function removeChipRepos() {
		const chip = document.getElementById('ghChip');
		if (chip && chip.classList.contains('is-busy')) return;
		if (chip) chip.classList.add('is-busy');
		const targets = pendingNames ? pendingNames.slice() : attachedNames();
		let run = Promise.resolve(null);
		for (const name of targets) {
			run = run.then(
				(blocked) =>
					blocked ||
					detachRepo(name, false).then((answer) =>
						answer && answer.ok !== false ? null : { name: name, answer: answer || {} },
					),
			);
		}
		run.then((blocked) => {
			const current = document.getElementById('ghChip');
			if (current) current.classList.remove('is-busy');
			if (!blocked) return;
			const refusal = blocked.answer;
			if (refusal.code === 'work_at_risk') {
				questionOnOpen = { name: blocked.name, risk: refusal.risk, count: refusal.count };
				if (window.NaotaComposerMenu) window.NaotaComposerMenu.openItem('github');
			} else if (window.NaotaAttach) {
				window.NaotaAttach.note(refusal.error || tw('gh.err_net'));
			}
		});
	}
	// The tray rule shared with composer-folder.js: hidden while empty, .is-two with a folder AND
	// repos. The tray has its own row, so a phone keeps both names (they shrink with "…").
	function syncTray(tray) {
		const count = tray.children.length;
		tray.hidden = count === 0;
		tray.classList.toggle('is-two', count > 1);
	}
	// A base branch other than the default rides on the chip, so the chat shows where work lands.
	function chipBaseBranch() {
		const repos = reposWithBase();
		if (repos.length !== 1) return '';
		if (pendingNames) return repos[0].base_branch;
		const first = chatRepos[0] || {};
		const custom = first.base_branch && first.base_branch !== first.default_branch;
		return custom ? first.base_branch : '';
	}
	function applySessionView(view) {
		chatRepos = (view && view.repos) || [];
		chatIcon = view && view.icon && view.icon.state ? view.icon : null;
		drawChip();
		broadcastRepos();
	}
	function reloadChatRepos() {
		const sid = currentSid();
		const ticket = ++requestSeq;
		if (!sid) {
			if (pendingNames && pendingBrain !== chatBrainPath()) pendingNames = null;
			chatRepos = [];
			drawChip();
			return Promise.resolve();
		}
		pendingNames = null;
		const url = sessionPath(sid) + '?brain=' + encodeURIComponent(chatBrainPath());
		return api(url).then((view) => {
			if (ticket === requestSeq && sid === currentSid() && view && view.ok !== false) {
				applySessionView(view);
			}
		});
	}
	// Keeps the icon already shown when a change answer carries none.
	function applyChange(sid, ticket, answer) {
		if (ticket === requestSeq && sid === currentSid()) {
			applySessionView(Object.assign({ icon: chatIcon }, answer));
		}
	}
	// One repo joins the chat. A chat with no session yet keeps it until its first message.
	function attachRepo(name) {
		const sid = currentSid();
		if (!sid) {
			const kept = pendingNames ? pendingNames.slice() : [];
			if (kept.indexOf(name) < 0) kept.push(name);
			pendingNames = kept;
			pendingBrain = chatBrainPath();
			drawChip();
			return Promise.resolve({ ok: true });
		}
		const ticket = ++requestSeq;
		return api(sessionPath(sid) + '/repos', { brain: chatBrainPath(), add: name }).then(
			(answer) => {
				if (failed(answer)) return answer || { ok: false };
				applyChange(sid, ticket, answer);
				return { ok: true };
			},
		);
	}
	// One repo leaves the chat. The server refuses while its worktree holds unsaved work (code
	// "work_at_risk", with risk and count); `force` is the person's "remove anyway" to that refusal.
	function detachRepo(name, force) {
		const sid = currentSid();
		if (!sid) {
			const kept = (pendingNames || []).filter((other) => other !== name);
			pendingNames = kept.length ? kept : null;
			delete pendingBases[name];
			drawChip();
			return Promise.resolve({ ok: true });
		}
		const fields = { brain: chatBrainPath(), full_name: name, force: force ? '1' : '' };
		return api(sessionPath(sid) + '/detach', fields).then((answer) => {
			if (failed(answer)) return answer || { ok: false };
			return reloadChatRepos().then(() => ({ ok: true }));
		});
	}
	// Called by app.js once the first message has created a session id: the repos kept on the empty
	// chat are attached, then their chosen branches, all before the first turn runs.
	function attachPendingRepos(newSid) {
		if (!newSid || !pendingNames) return null;
		const names = pendingNames;
		const bases = pendingBases;
		const sameBrain = pendingBrain === chatBrainPath();
		pendingNames = null;
		pendingBrain = '';
		pendingBases = {};
		if (!sameBrain) {
			drawChip();
			return null;
		}
		const brain = chatBrainPath();
		return api(sessionPath(newSid) + '/repos', { brain: brain, repos: names.join(',') }).then(
			(answer) => {
				if (failed(answer)) {
					applySessionView(null);
					if (window.NaotaAttach) window.NaotaAttach.note(errorText(answer));
					return;
				}
				const branched = Object.keys(bases).filter((fullName) => names.indexOf(fullName) >= 0);
				let latest = Promise.resolve(answer);
				for (const fullName of branched) {
					latest = latest.then((last) =>
						api(sessionPath(newSid) + '/base', {
							brain: chatBrainPath(),
							full_name: fullName,
							branch: bases[fullName],
						}).then((reply) => (reply && reply.ok !== false ? reply : last)),
					);
				}
				return latest.then(applySessionView);
			},
		);
	}

	// The GitHub panel of the + menu and of the repo chip (modelled on Claude Code's own picker): a
	// short "Change repo / Change branch" menu once repos are attached, a repo list split into
	// "Selected" and "Repos", and a branch list per repo. All views share one box, each with a row
	// back to the menu.
	function drawGithubPanel(box, menuApi) {
		box.innerHTML = `<div class="cp-empty pg-loading">${esc(tw('gh.loading'))}</div>`;
		// The + menu stops clicks from reaching the page, so the shared (i) handler of info-tip.js
		// never sees them; this box toggles its own info panels.
		box.addEventListener('click', (event) => {
			const toggle = event.target.closest ? event.target.closest('button.info-i') : null;
			const details = toggle && toggle.parentElement && toggle.parentElement.nextElementSibling;
			if (!details || !details.classList.contains('info-body')) return;
			details.hidden = !details.hidden;
			toggle.setAttribute('aria-expanded', details.hidden ? 'false' : 'true');
			toggle.classList.toggle('on', !details.hidden);
		});
		// A retry reads the status again into the same box; the click handler above stays single.
		function readStatus(fresh) {
			if (fresh) box.innerHTML = `<div class="cp-empty pg-loading">${esc(tw('gh.loading'))}</div>`;
			api(fresh ? '/github/status?refresh=1' : '/github/status').then((status) => {
				const state = statusState(status);
				panelStatus = state === 'unknown' ? null : status;
				if (state === 'unknown') {
					box.innerHTML =
						`<div class="cp-empty">${esc(tw('gh.panel_unknown'))}<br>${esc(whyText(status))}</div>` +
						`<button type="button" class="cp-mi" data-gh-retry="1">${lucide('refresh-cw')}<span class="cp-mi-lbl">${esc(tw('common.retry'))}</span></button>`;
					box.querySelector('[data-gh-retry]').onclick = () => readStatus(true);
					return;
				}
				if (state === 'off') {
					box.innerHTML =
						`<div class="cp-empty">${esc(tw('gh.panel_not_connected'))}</div>` +
						`<button type="button" class="cp-mi" data-go-connect="1">${GITHUB_MARK}<span class="cp-mi-lbl">${esc(tw('gh.open_connections'))}</span></button>`;
					box.querySelector('[data-go-connect]').onclick = () => {
						menuApi.close();
						openConnectionsPage();
					};
					return;
				}
				// The chip's X on a repo with unsaved work lands on the list, where that row asks.
				const hasRepos = Boolean(pendingNames || attachedNames().length);
				if (!hasRepos) showChatRepoList(box, menuApi, false);
				else if (questionOnOpen) showChatRepoList(box, menuApi, true);
				else showGithubMenu(box, menuApi);
			});
		}
		readStatus(false);
	}
	// The status read when the panel opened; it tells the repo list whether "add repos on GitHub"
	// applies.
	let panelStatus = null;
	// With the NAOTA app, a repo reaches the chat list only once the app may see it, so the shortcut
	// opens the app's page on GitHub to tick more repos. A pasted token already sees every repo and
	// gets no shortcut.
	function installMoreUrl() {
		const viaApp = panelStatus && panelStatus.source === 'app' && panelStatus.install_url;
		return viaApp ? String(panelStatus.install_url) : '';
	}
	function openConnectionsPage() {
		try {
			window.Alpine.store('nav').go('mcp');
		} catch (error) {
			location.hash = '#p=mcp';
		}
	}
	// Inside a sub view, our own back row returns to the GitHub menu; the + menu's back row above it
	// would only repeat "Repo GitHub", so it hides there and comes back on the menu view.
	function toggleMenuBack(box, show) {
		const holder = box.parentElement;
		if (!holder) return;
		const back = holder.querySelector(':scope > [data-back]');
		const divider = back && back.nextElementSibling;
		if (back) back.hidden = !show;
		if (divider && divider.classList.contains('cp-sep')) divider.hidden = !show;
	}
	function backRowMarkup(label) {
		return `<button type="button" class="cp-mi cp-back gh-back" data-gh-back="1">${BACK_SVG}<span>${esc(label)}</span></button>`;
	}
	// The chat's repos with their base branch: attached ones from the server, or those kept on an
	// empty chat.
	function reposWithBase() {
		if (pendingNames) {
			return pendingNames.map((name) => ({
				full_name: name,
				base_branch: pendingBases[name] || '',
			}));
		}
		return chatRepos.map((repo) => ({
			full_name: repo.full_name,
			base_branch: repo.base_branch || repo.default_branch || '',
		}));
	}
	function menuRow(target, iconMarkup, label, hint) {
		const hintPart = hint === null ? '' : `<span class="cp-mi-hint">${esc(hint)}</span>`;
		return `<button type="button" class="cp-mi" data-gh-go="${target}">${iconMarkup}<span class="cp-mi-lbl">${esc(label)}</span>${hintPart}${CHEVRON_SVG}</button>`;
	}
	function showGithubMenu(box, menuApi) {
		toggleMenuBack(box, true);
		const repos = reposWithBase();
		const bases = repos.map((repo) => repo.base_branch).filter(Boolean);
		const branchHint =
			repos.length === 1
				? bases[0] || tw('gh.branch_default')
				: tw('gh.repos_n', { n: repos.length });
		const repoHint = chipText(
			repos.map((repo) => repo.full_name),
			18,
		);
		const statusRow =
			chatIcon && currentSid()
				? menuRow('status', stateIconMarkup(chatIcon), tw('gh.view_status'), null)
				: '';
		box.innerHTML =
			menuRow('repos', GITHUB_MARK, tw('gh.change_repo'), repoHint) +
			menuRow('branch', BRANCH_SVG, tw('gh.change_branch'), branchHint) +
			statusRow;
		box.querySelector('[data-gh-go="repos"]').onclick = () => showChatRepoList(box, menuApi, true);
		box.querySelector('[data-gh-go="branch"]').onclick = () => {
			const current = reposWithBase();
			if (current.length === 1) showBranchList(box, menuApi, current[0]);
			else showBranchRepoChoice(box, menuApi);
		};
		const statusButton = box.querySelector('[data-gh-go="status"]');
		if (statusButton) {
			statusButton.onclick = () => {
				menuApi.close();
				openWorkPanel(currentSid());
			};
		}
		const firstRow = box.querySelector('.cp-mi');
		if (firstRow) firstRow.focus();
	}
	// The row at the foot of the list: add repos on GitHub (app sign-in), or connect more (token).
	function listFootMarkup(addUrl) {
		if (addUrl) {
			return `<a class="cp-mi gh-more-conn" data-gh-add="1" target="_blank" rel="noopener" href="${esc(addUrl)}">${PLUS_SVG}<span class="cp-mi-lbl">${esc(tw('gh.add_on_github'))}</span></a>`;
		}
		return `<button type="button" class="cp-mi gh-more-conn" data-gh-conn="1">${PLUS_SVG}<span class="cp-mi-lbl">${esc(tw('gh.connect_more'))}</span></button>`;
	}

	// THE repo list, shared by every picker: the main chat (showChatRepoList below), a team chat, a
	// project and an assistant (team-github.js).
	//   - A chosen repo is a row with an X. Tapping the row does nothing, so a stray tap drops no repo.
	//   - Every other repo is a single tap to add, marked with a +.
	//   - Adding and removing are separate requests, one at a time. Each tick used to send the whole
	//     list: one repo the server would not drop (unsaved work) failed it all, the repo just ticked
	//     went with it, and the chat "jumped back" to the old repo.
	//   - A repo holding unsaved work asks on its own row: keep it, or remove it anyway.
	// options: { brain(), current() -> [full names], add(name) -> Promise<{ok, error}>,
	//            remove(name, force) -> Promise<{ok, error, code, risk, count}>, head: html above
	//            the search box, addUrl, connections(), ask: {name, risk, count} to open on }
	const LIST_TAPS = [
		['data-gh-force', 'remove', true],
		['data-gh-x', 'remove', false],
		['data-gh-i', 'add', false],
	];
	function mountRepoList(box, options) {
		let items = [];
		let shown = [];
		const inFlight = {};
		let question = options.ask || null;
		let searchTimer = 0;
		let loadSeq = 0;
		let queue = Promise.resolve();
		const addUrl = options.addUrl || '';
		const searchLabel = esc(tw('gh.search_ph'));
		box.innerHTML =
			(options.head || '') +
			`<input type="search" class="cp-search" placeholder="${searchLabel}" aria-label="${searchLabel}">` +
			'<div class="cp-results gh-results"></div>' +
			`<div class="gh-foot"><div class="cp-pin-err" role="status"></div>${listFootMarkup(addUrl)}</div>`;
		const search = box.querySelector('.cp-search');
		const results = box.querySelector('.cp-results');
		const errorLine = box.querySelector('.cp-pin-err');
		const connectMore = box.querySelector('[data-gh-conn]');
		if (connectMore) {
			connectMore.onclick = () => {
				if (options.connections) options.connections();
			};
		}
		// Back from GitHub with more repos ticked: list them again without a reload, once per return.
		let leftForGithub = false;
		function onReturn() {
			if (!box.isConnected) {
				document.removeEventListener('visibilitychange', onReturn);
				window.removeEventListener('focus', onReturn);
				return;
			}
			if (document.visibilityState === 'hidden') {
				leftForGithub = true;
				return;
			}
			if (!leftForGithub) return;
			leftForGithub = false;
			fetchRepos();
		}
		if (addUrl) {
			box.addEventListener('click', (event) => {
				if (event.target.closest && event.target.closest('[data-gh-add]')) leftForGithub = true;
			});
			document.addEventListener('visibilitychange', onReturn);
			window.addEventListener('focus', onReturn);
		}
		// What the list marks as chosen: what the chat has, plus a repo still being added.
		function chosenNow() {
			const names = (options.current() || []).slice();
			for (const name of Object.keys(inFlight)) {
				if (inFlight[name] === 'add' && names.indexOf(name) < 0) names.push(name);
			}
			return names;
		}
		// Two lines: the owner small on top (with "downloaded" or "private"), the name large below.
		function nameLines(repo) {
			const segments = String(repo.full_name).split('/');
			let tag = '';
			if (repo.cloned) tag = tw('gh.cloned');
			else if (repo.private) tag = tw('gh.private');
			const ownerLine = esc(segments[0]) + (tag ? ' · ' + esc(tag) : '');
			return `<span class="gh-two"><span class="gh-owner">${ownerLine}</span><span class="gh-name">${esc(segments[1] || repo.full_name)}</span></span>`;
		}
		function questionMarkup(asked, index) {
			const words = askSpec(asked);
			return (
				`<div class="gh-ask" role="group"><div class="gh-ask-t">${esc(tw(words.text, { n: words.n }))}</div>` +
				`<div class="gh-ask-act"><button type="button" class="gh-ask-keep" data-gh-keep="1">${esc(tw('gh.ask_keep'))}</button>` +
				`<button type="button" class="gh-ask-go" data-gh-force="${index}">${esc(tw(words.go))}</button></div></div>`
			);
		}
		function chosenRow(repo, index) {
			const busy = inFlight[repo.full_name];
			const asking = !busy && question && question.name === repo.full_name;
			const label = esc(tw('gh.remove_one', { name: repo.full_name }));
			const tail = busy
				? `<span class="gh-busy">${esc(busy === 'add' ? tw('gh.adding') : tw('gh.removing'))}</span>`
				: `<button type="button" class="gh-row-x" data-gh-x="${index}" title="${label}" aria-label="${label}">${CLOSE_SVG}</button>`;
			const classes = 'gh-sel' + (busy ? ' is-busy' : '') + (asking ? ' is-asking' : '');
			const ask = asking ? questionMarkup(question, index) : '';
			return `<div class="${classes}"><div class="cp-mi gh-repo gh-on">${nameLines(repo)}${tail}</div>${ask}</div>`;
		}
		function addableRow(repo, index) {
			const label = esc(tw('gh.add_one', { name: repo.full_name }));
			return `<button type="button" class="cp-mi gh-repo" data-gh-i="${index}" aria-label="${label}">${nameLines(repo)}<span class="gh-add">${PLUS_SVG}</span></button>`;
		}
		const section = (title, rows) =>
			rows ? `<div class="gh-sec">${esc(title)}</div><div class="gh-group">${rows}</div>` : '';
		function paint() {
			const layout = splitRows(items, chosenNow(), search.value);
			shown = layout.all;
			const offset = layout.selected.length;
			const chosenRows = layout.selected.map((repo, k) => chosenRow(repo, k)).join('');
			const otherRows = layout.rest.map((repo, k) => addableRow(repo, offset + k)).join('');
			let empty = '';
			if (!shown.length) {
				const link = addUrl
					? ` <a data-gh-add="1" target="_blank" rel="noopener" href="${esc(addUrl)}">${esc(tw('gh.add_on_github'))}</a>`
					: '';
				empty = `<div class="cp-empty">${esc(tw('gh.none_found'))}${link}</div>`;
			}
			results.innerHTML =
				section(tw('gh.sec_selected'), chosenRows) + section(tw('gh.sec_repos'), otherRows) + empty;
		}
		// Changes run one at a time, in the order asked: the server binds a repo by rewriting the
		// chat's whole folder list.
		function change(repo, kind, force) {
			const name = repo.full_name;
			if (inFlight[name]) return;
			inFlight[name] = kind;
			if (question && question.name === name) question = null;
			errorLine.textContent = kind === 'add' && !repo.cloned ? tw('gh.cloning') : '';
			paint();
			queue = queue
				.then(() => (kind === 'add' ? options.add(name) : options.remove(name, Boolean(force))))
				// A call that throws must not leave its row busy forever.
				.catch(() => ({ ok: false }))
				.then((answer) => {
					delete inFlight[name];
					if (!box.isConnected) return;
					errorLine.textContent = '';
					if (failed(answer)) {
						const atRisk = kind === 'remove' && answer && answer.code === 'work_at_risk';
						if (atRisk) question = { name: name, risk: answer.risk, count: answer.count };
						else errorLine.textContent = errorText(answer);
					} else if (kind === 'add') {
						repo.cloned = true;
					}
					paint();
				});
		}
		function fetchRepos() {
			const typed = search.value.trim();
			const ticket = ++loadSeq;
			const url =
				'/github/repos?brain=' +
				encodeURIComponent(options.brain()) +
				'&q=' +
				encodeURIComponent(typed);
			api(url).then((answer) => {
				if (ticket !== loadSeq || !box.isConnected) return;
				if (failed(answer)) {
					errorLine.textContent = errorText(answer);
					items = [];
				} else {
					items = answer.items || [];
				}
				paint();
			});
		}
		results.addEventListener('click', (event) => {
			const target = event.target.closest ? event.target : null;
			if (!target) return;
			if (target.closest('[data-gh-keep]')) {
				question = null;
				paint();
				return;
			}
			for (const [attr, kind, force] of LIST_TAPS) {
				const hit = target.closest('[' + attr + ']');
				if (!hit) continue;
				const repo = shown[+hit.getAttribute(attr)];
				if (repo) change(repo, kind, force);
				return;
			}
		});
		search.addEventListener('input', () => {
			clearTimeout(searchTimer);
			searchTimer = setTimeout(fetchRepos, 200);
		});
		// Opened on a question: the eye belongs on that row, and a phone must not raise its keyboard.
		if (!question) search.focus();
		paint();
		fetchRepos();
	}
	// The repo list of the main chat. Its back row returns to the short menu, or leaves the panel
	// once no repo is left.
	function showChatRepoList(box, menuApi, canBack) {
		toggleMenuBack(box, !canBack);
		const asked = questionOnOpen;
		questionOnOpen = null;
		mountRepoList(box, {
			head: canBack ? backRowMarkup(tw('gh.menu')) + '<div class="cp-sep"></div>' : '',
			addUrl: installMoreUrl(),
			brain: chatBrainPath,
			ask: asked,
			current: () => (pendingNames ? pendingNames.slice() : attachedNames()),
			add: attachRepo,
			remove: detachRepo,
			connections: () => {
				menuApi.close();
				openConnectionsPage();
			},
		});
		const back = box.querySelector('[data-gh-back]');
		if (!back) return;
		back.onclick = () => {
			if (pendingNames || attachedNames().length) {
				showGithubMenu(box, menuApi);
				return;
			}
			toggleMenuBack(box, true);
			menuApi.back();
		};
	}
	// With more than one repo the branch is picked in two steps: the repo, then its branch.
	function showBranchRepoChoice(box, menuApi) {
		toggleMenuBack(box, false);
		const repos = reposWithBase();
		const rows = repos.map((repo, index) => {
			const segments = String(repo.full_name).split('/');
			const branch = repo.base_branch || tw('gh.branch_default');
			return (
				`<button type="button" class="cp-mi gh-repo" data-gh-r="${index}"><span class="gh-two"><span class="gh-owner">${esc(segments[0])}</span>` +
				`<span class="gh-name">${esc(segments[1] || repo.full_name)}</span></span>` +
				`<span class="cp-mi-hint">${BRANCH_SVG} ${esc(branch)}</span>${CHEVRON_SVG}</button>`
			);
		});
		box.innerHTML =
			backRowMarkup(tw('gh.menu')) +
			`<div class="cp-sep"></div><div class="gh-sec">${esc(tw('gh.branch_which'))}</div><div class="gh-group">${rows.join('')}</div>`;
		box.querySelector('[data-gh-back]').onclick = () => showGithubMenu(box, menuApi);
		box.querySelectorAll('[data-gh-r]').forEach((button) => {
			button.onclick = () => {
				showBranchList(box, menuApi, repos[+button.getAttribute('data-gh-r')], true);
			};
		});
	}
	function showBranchList(box, menuApi, repo, fromRepos) {
		toggleMenuBack(box, false);
		let branches = [];
		let defaultBranch = '';
		const chosen = repo.base_branch || '';
		const searchLabel = esc(tw('gh.branch_search_ph'));
		box.innerHTML =
			backRowMarkup(fromRepos ? tw('gh.change_branch') : tw('gh.menu')) +
			'<div class="cp-sep"></div>' +
			`<div class="gh-sec">${esc(tw('gh.branch_of', { name: repo.full_name }))}${infoButton()}</div>${infoPanel(esc(tw('gh.branch_how')))}` +
			`<input type="search" class="cp-search" placeholder="${searchLabel}" aria-label="${searchLabel}">` +
			`<div class="cp-results gh-results"><div class="cp-empty">${esc(tw('gh.loading'))}</div></div>` +
			'<div class="cp-pin-err" role="status"></div>';
		const search = box.querySelector('.cp-search');
		const results = box.querySelector('.cp-results');
		const errorLine = box.querySelector('.cp-pin-err');
		box.querySelector('[data-gh-back]').onclick = () => {
			if (fromRepos) showBranchRepoChoice(box, menuApi);
			else showGithubMenu(box, menuApi);
		};
		const active = () => chosen || defaultBranch;
		function branchRow(branch) {
			const on = branch === active();
			const hint =
				branch === defaultBranch
					? `<span class="cp-mi-hint">${esc(tw('gh.branch_default'))}</span>`
					: '';
			const tick = on ? `<span class="gh-tick">${TICK_SVG}</span>` : '';
			return `<button type="button" class="cp-mi gh-branch" role="option" aria-selected="${on}" data-gh-b="${esc(branch)}">${BRANCH_SVG}<span class="cp-mi-lbl">${esc(branch)}</span>${hint}${tick}</button>`;
		}
		function paint() {
			const typed = search.value.trim().toLowerCase();
			const matching = branches.filter(
				(branch) => !typed || branch.toLowerCase().indexOf(typed) >= 0,
			);
			results.innerHTML = matching.length
				? `<div class="gh-group">${matching.map(branchRow).join('')}</div>`
				: `<div class="cp-empty">${esc(tw('gh.branch_none'))}</div>`;
		}
		results.addEventListener('click', (event) => {
			const button = event.target.closest ? event.target.closest('[data-gh-b]') : null;
			if (!button) return;
			const picked = button.getAttribute('data-gh-b');
			if (picked === active()) return;
			errorLine.textContent = tw('gh.branch_switching');
			saveBaseBranch(repo.full_name, picked === defaultBranch ? '' : picked, picked).then(
				(problem) => {
					if (problem) {
						errorLine.textContent = problem;
						return;
					}
					errorLine.textContent = '';
					showGithubMenu(box, menuApi);
				},
			);
		});
		search.addEventListener('input', paint);
		api('/github/branches?full_name=' + encodeURIComponent(repo.full_name)).then((answer) => {
			if (failed(answer)) {
				results.innerHTML = '';
				errorLine.textContent = errorText(answer);
				return;
			}
			branches = answer.items || [];
			defaultBranch = answer.default || '';
			paint();
			search.focus();
		});
	}
	// Stores the chat's base branch for one repo and resolves to an error line, or '' when it worked.
	// A chat with no session yet keeps the choice with its pending repos until the first message.
	function saveBaseBranch(fullName, keptValue, branch) {
		const sid = currentSid();
		if (!sid) {
			if (keptValue) pendingBases[fullName] = keptValue;
			else delete pendingBases[fullName];
			drawChip();
			return Promise.resolve('');
		}
		const ticket = ++requestSeq;
		const fields = { brain: chatBrainPath(), full_name: fullName, branch: branch };
		return api(sessionPath(sid) + '/base', fields).then((answer) => {
			if (failed(answer)) return errorText(answer);
			applyChange(sid, ticket, answer);
			return '';
		});
	}

	// ================= 4. status icons in the chat list, and the work panel (spec 12) =================

	const STATE_ICONS = {
		working: svgMarkup(
			'',
			outline('2'),
			'<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="8" r="2.5"/><path d="M6 8.5v7M18 10.5c0 4-6 3.5-10 6"/>',
		),
		ready: svgMarkup(
			'',
			outline('2'),
			'<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><path d="M6 8.5v7"/><path d="M13 13l3 3 6-6"/>',
		),
		merged: svgMarkup(
			'',
			outline('2'),
			'<circle cx="6" cy="6" r="2.5"/><circle cx="6" cy="18" r="2.5"/><circle cx="18" cy="14" r="2.5"/><path d="M6 8.5v7M6 8.5c0 4 5 5.5 9.5 5.5"/>',
		),
		broken: svgMarkup(
			'',
			outline('2'),
			'<path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/><path d="M12 9v4M12 17h.01"/>',
		),
	};
	function stateIconMarkup(icon) {
		const spec = iconSpec(icon);
		if (!spec) return '';
		const title = esc(tw(spec.key) + (spec.subKey ? ' · ' + tw(spec.subKey) : ''));
		const count = spec.count ? `<b>${spec.count}</b>` : '';
		return `<span class="${spec.cls}" role="button" tabindex="0" title="${title}" aria-label="${title}">${STATE_ICONS[icon.state]}${count}</span>`;
	}
	let iconRound = 0;
	let chatListEl = null;
	function decorateChatList(listEl) {
		chatListEl = listEl || chatListEl;
		if (!chatListEl) return;
		const rows = Array.from(chatListEl.querySelectorAll('.cside-item[data-sid]'));
		if (!rows.length) return;
		const round = ++iconRound;
		const sids = rows.map((row) => row.getAttribute('data-sid'));
		api('/github/icons?sids=' + encodeURIComponent(sids.join(','))).then((answer) => {
			if (round !== iconRound || failed(answer)) return;
			const icons = answer.icons || {};
			rows.forEach((row) => placeRowIcon(row, icons[row.getAttribute('data-sid')]));
		});
	}
	function placeRowIcon(row, icon) {
		const previous = row.querySelector('.gh-st');
		if (previous) previous.remove();
		const markup = stateIconMarkup(icon);
		row.classList.toggle('has-gh', Boolean(markup));
		if (!markup) return;
		const holder = document.createElement('div');
		holder.innerHTML = markup;
		const badge = holder.firstChild;
		const open = () => openWorkPanel(row.getAttribute('data-sid'));
		badge.addEventListener('click', (event) => {
			event.stopPropagation();
			open();
		});
		badge.addEventListener('keydown', (event) => {
			if (event.key !== 'Enter' && event.key !== ' ') return;
			event.preventDefault();
			event.stopPropagation();
			open();
		});
		row.appendChild(badge);
	}
	const CI_LABELS = {
		none: 'gh.ci_none',
		pending: 'gh.ci_pending',
		running: 'gh.ci_running',
		green: 'gh.ci_green',
		red: 'gh.ci_red',
		no_ci: 'gh.ci_no_ci',
		cancelled: 'gh.ci_cancelled',
	};
	const PR_LABELS = {
		no_pr: 'gh.in_no_pr',
		pr_open: 'gh.in_pr_open',
		ready: 'gh.in_ready',
		merged: 'gh.in_merged',
		conflict: 'gh.in_conflict',
		merge_failed: 'gh.in_merge_failed',
	};
	function closeWorkPanel() {
		const panel = document.getElementById('ghDetail');
		if (panel) panel.remove();
	}
	// The work panel's body: one block per repo with work, then the queue. It uses only esc, tw,
	// CI_LABELS and PR_LABELS, so the node test can build it alone.
	function workPanelMarkup(view) {
		function checksList(row) {
			const items = (row.checks_summary || []).map((check) => {
				const result = esc(check.conclusion || '');
				const name = check.url
					? `<a href="${esc(check.url)}" target="_blank" rel="noopener">${esc(check.name)}</a>`
					: esc(check.name);
				return `<li class="gh-chk gh-chk-${result}">${name} · ${result}</li>`;
			});
			const joined = items.join('');
			return joined ? `<ul class="gh-checks">${joined}</ul>` : '';
		}
		function findingsBlock(row, findings) {
			if (row.reviewing) return `<div class="lv-meta">${esc(tw('gh.reviewing'))}</div>`;
			if (!findings.length) return '';
			const lines = findings.map((finding) => {
				const scenario = finding.scenario ? ' (' + esc(finding.scenario) + ')' : '';
				return `<li><code>${esc(finding.file + ':' + finding.line)}</code> ${esc(finding.problem)}${scenario}</li>`;
			});
			return `<div class="gh-findings"><div class="gh-local-head">${esc(tw('gh.review_found', { n: findings.length }))}</div><ul>${lines.join('')}</ul></div>`;
		}
		function stateLine(row) {
			let line =
				esc(tw(CI_LABELS[row.ci] || 'gh.ci_none')) +
				' · ' +
				esc(tw(PR_LABELS[row.integ] || 'gh.in_no_pr'));
			if (row.post_merge === 'red') line += ' · ' + esc(tw('gh.st_post_red'));
			if (row.fix_rounds) line += ' · ' + esc(tw('gh.rounds', { n: row.fix_rounds }));
			return `<div class="gh-row-state">${line}</div>`;
		}
		function actionRow(row, findings) {
			const repo = esc(row.full_name);
			const prReady = row.integ === 'ready' || row.integ === 'merge_failed';
			const ciReady = row.ci === 'green' || row.ci === 'no_ci';
			const canMerge = !row.merging && prReady && ciReady;
			// Push or PR failed after green local checks: Naota retries on its own; this is the shortcut.
			const canPush = Boolean(row.gate && row.gate.ship_failed);
			// Cross review is the person's call: Review now on an open PR, then Fix or Skip its findings.
			const canReview = !!row.pr_number && row.integ !== 'merged' && !row.reviewing && !row.merging;
			let buttons = '';
			if (row.pr_url) {
				buttons += `<a class="s-btn-ghost" href="${esc(row.pr_url)}" target="_blank" rel="noopener">${esc(tw('gh.open_pr', { n: row.pr_number }))}</a>`;
			}
			if (findings.length && !row.reviewing) {
				buttons +=
					`<button class="s-btn" type="button" data-rv-fix="${repo}">${esc(tw('gh.review_fix'))}</button>` +
					`<button class="s-btn-ghost" type="button" data-rv-skip="${repo}">${esc(tw('gh.review_skip'))}</button>`;
			}
			if (canMerge && !findings.length) {
				buttons += `<button class="s-btn" type="button" data-merge="${repo}">${esc(tw('gh.merge'))}</button>`;
			}
			if (canReview) {
				buttons +=
					`<span class="gh-rv-now"><select class="js-input" data-rv-prov aria-label="${esc(tw('gh.review_by'))}"></select>` +
					`<button class="s-btn-ghost" type="button" data-rv-now="${repo}">${esc(tw('gh.review_now'))}</button></span>`;
			}
			if (canPush) {
				buttons += `<button class="s-btn" type="button" data-push="${repo}">${esc(tw('gh.push_again'))}</button>`;
			}
			const busy = row.merging ? esc(tw('gh.merging')) : '';
			return `<div class="lv-form-act">${buttons}<span class="lv-msg" role="status">${busy}</span></div>`;
		}
		function repoBlock(row) {
			const findings = row.review_open || [];
			const branch = row.branch ? ` <code>${esc(row.branch)}</code>` : '';
			const stuck = row.stuck_reason ? `<div class="lv-note">${esc(row.stuck_reason)}</div>` : '';
			const blocked = row.merge_block || [];
			const needsPerson = blocked.length
				? `<div class="lv-note">${esc(tw('gh.needs_person'))} ${blocked.map((item) => esc(item.path + ' (' + item.kind + ')')).join(', ')}</div>`
				: '';
			return (
				`<div class="gh-row" data-repo="${esc(row.full_name)}"><div class="gh-row-head"><b>${esc(row.full_name)}</b>${branch}</div>` +
				stateLine(row) +
				stuck +
				needsPerson +
				checksList(row) +
				findingsBlock(row, findings) +
				actionRow(row, findings) +
				'</div>'
			);
		}
		const work = view.work || [];
		const blocks = work.length
			? work.map(repoBlock).join('')
			: `<div class="mp-empty">${esc(tw('gh.no_work'))}</div>`;
		const waiting = view.queue || [];
		if (!waiting.length) return blocks;
		const entries = waiting.map(
			(entry) =>
				`<div class="gh-local-row"><span class="gh-local-meta">${esc(entry.text)}</span><button class="s-btn-ghost" type="button" data-unqueue="${entry.id}">${esc(tw('gh.queue_cancel'))}</button></div>`,
		);
		return `${blocks}<div class="gh-queue"><div class="gh-local-head">${esc(tw('gh.queue_head'))}</div>${entries.join('')}</div>`;
	}
	function openWorkPanel(sid) {
		if (!sid) return;
		closeWorkPanel();
		const overlay = document.createElement('div');
		overlay.id = 'ghDetail';
		overlay.className = 'mp-overlay open';
		overlay.innerHTML =
			'<div class="mp-box gh-detail" style="max-width:640px" role="dialog" aria-modal="true">' +
			`<div class="mp-head"><div class="mp-title">${esc(tw('gh.detail_head'))}</div><button class="mp-x" type="button" data-x="1" aria-label="${esc(tw('gh.cancel'))}">×</button></div>` +
			`<div class="gh-detail-body"><div class="mp-empty">${esc(tw('gh.loading'))}</div></div></div>`;
		document.body.appendChild(overlay);
		overlay.addEventListener('click', (event) => {
			const onClose = event.target.closest && event.target.closest('[data-x]');
			if (event.target === overlay || onClose) closeWorkPanel();
		});
		const body = overlay.querySelector('.gh-detail-body');
		const showing = () => document.getElementById('ghDetail') === overlay;
		// Posts one action of a repo, shows `busyKey` meanwhile, and reloads the panel when it worked.
		function act(button, path, fields, busyKey, notice) {
			const line = notice || button.closest('.lv-form-act').querySelector('.lv-msg');
			button.disabled = true;
			line.textContent = tw(busyKey);
			api(sessionPath(sid) + path, fields).then((answer) => {
				decorateChatList();
				if (!showing()) return;
				if (failed(answer)) {
					button.disabled = false;
					line.textContent = errorText(answer);
					return;
				}
				if (!notice && answer.reviewer) {
					line.textContent = tw('gh.review_started', { who: answer.reviewer });
				}
				reload();
			});
		}
		function wire(attr, handler) {
			body.querySelectorAll(`[${attr}]`).forEach((button) => {
				button.onclick = () => handler(button, button.getAttribute(attr));
			});
		}
		function reload() {
			const url = sessionPath(sid) + '?brain=' + encodeURIComponent(chatBrainPath());
			api(url).then((view) => {
				if (!showing()) return;
				if (failed(view)) {
					body.innerHTML = `<div class="lv-note">${esc(errorText(view))}</div>`;
					return;
				}
				body.innerHTML = workPanelMarkup(view);
				// A merge or review started earlier (maybe before this panel was closed) still runs on
				// the server: keep following it.
				const running = (view.work || []).some((row) => row.merging || row.reviewing);
				if (running) {
					setTimeout(() => {
						if (showing()) reload();
					}, 3000);
				}
				const pickers = body.querySelectorAll('[data-rv-prov]');
				if (pickers.length) {
					reviewerOptionsMarkup('').then((options) => {
						pickers.forEach((picker) => {
							picker.innerHTML = options;
						});
					});
				}
				wire('data-rv-now', (button, name) => {
					const picker = button.parentElement.querySelector('[data-rv-prov]');
					const provider = picker ? picker.value : '';
					act(button, '/review', { full_name: name, provider: provider }, 'gh.reviewing');
				});
				wire('data-rv-fix', (button, name) => {
					act(button, '/review/fix', { full_name: name }, 'gh.review_fixing');
				});
				wire('data-rv-skip', (button, name) => {
					act(button, '/review/skip', { full_name: name }, 'gh.merging');
				});
				// The server merges in the background: closing this panel or the tab does not stop it.
				wire('data-merge', (button, name) => {
					const line = button.parentElement.querySelector('.lv-msg');
					act(button, '/merge', { full_name: name }, 'gh.merging', line);
				});
				wire('data-push', (button, name) => {
					const line = button.parentElement.querySelector('.lv-msg');
					act(button, '/push', { full_name: name }, 'gh.pushing', line);
				});
				wire('data-unqueue', (button, id) => {
					api(sessionPath(sid) + '/next', { cancel: id }).then(reload);
				});
			});
		}
		reload();
	}

	function start() {
		if (window.NaotaComposerMenu) {
			window.NaotaComposerMenu.register({
				id: 'github',
				order: 25,
				icon: GITHUB_MARK,
				label: 'gh.menu',
				hint: () => chipText(pendingNames || attachedNames(), 18),
				panel: drawGithubPanel,
			});
		}
		window.addEventListener('naota:sessions-changed', reloadChatRepos);
		for (const name of ['resize', 'naota:i18n', 'naota:pinned-folder-changed']) {
			window.addEventListener(name, drawChip);
		}
		reloadChatRepos();
		// CI and merges move on their own: every 30 seconds, while the page is visible, refresh the
		// list icons and the chip.
		setInterval(() => {
			if (document.hidden) return;
			decorateChatList();
			if (currentSid()) reloadChatRepos();
		}, 30000);
	}
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
	else start();

	// `logo`: the GitHub mark, so other chat screens (Teams) show the same logo as the main chat.
	// `list`: the shared repo list, for the pickers of team-github.js (team chat, project, assistant).
	// `statusState` / `whyText`: the single reading of GET /github/status, so a failed check reads
	// "Could not check" on every screen.
	window.NaotaGithubRepos = {
		mount: mountCard,
		connect: connectFromElsewhere,
		claimPending: attachPendingRepos,
		refresh: reloadChatRepos,
		decorate: decorateChatList,
		openDetail: openWorkPanel,
		current: () => chatRepos.slice(),
		logo: GITHUB_MARK,
		list: mountRepoList,
		statusState: statusState,
		whyText: whyText,
	};
})();
