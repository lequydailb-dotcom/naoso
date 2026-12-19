/* team-picker.js - the member chooser of the Teams page (Create a team, Add members), laid out like Zalo's.

   A centred box on a computer; on a phone (640px or less) a full screen with the footer pinned to the bottom. It has:
   - a search box that ignores Vietnamese accents (name, role, slug, tags);
   - a row of tag chips taken from the Partners page (the assistants' own tags). One tag filters at a time, and
     changing the filter never drops anyone already chosen;
   - assistant rows with picture, name and role, and a row of chips for the chosen ones (x removes one);
   - the creator appears as "You · creator / manager", apart from the Coordinator (an AI). The Coordinator is picked on
     the chosen chips; removing the current Coordinator says so plainly instead of quietly handing the role to someone;
   - in Add members, people already in the team read "Joined", cannot be picked again and are not counted as new;
   - a fixed footer: how many are chosen, Cancel, and the main button;
   - Create only (2026-11-12): a "documents" block under the name. Brain files (found by name), files from the device
     and links are collected here and sent with the create request, so the team has them from its first message.
     Nothing is attached before Create is pressed.

   Everything here is a pure function: state in, new state or HTML out. teams.js owns the state, calls the API and
   wires the events. */
(function () {
	'use strict';

	let fallbackStrings = {}; // node tests load vi.json into this through setStrings
	const inNode = typeof module !== 'undefined' && module.exports;
	const hasWindow = typeof window !== 'undefined';

	// Translate `key`; under node, with no window.t, fall back to the loaded strings. {name} slots are filled only from
	// keys the vars object really owns, and an unknown slot is left as written.
	function tw(key, vars) {
		let text = hasWindow && window.t ? window.t(key, vars) : key;
		if (text === key && inNode && fallbackStrings[key]) text = fallbackStrings[key];
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, (slot, name) =>
			Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : slot,
		);
	}

	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) => String(value == null ? '' : value).replace(/[&<>"']/g, (c) => ENTITIES[c]);
	const ic = (name, opts) => (hasWindow && window.ic ? window.ic(name, opts) : '');

	// Drop Vietnamese accents and case so "khong dau" finds "Không dấu". "đ" is a letter of its own, not a letter plus
	// a combining mark, so it is mapped by hand.
	function fold(text) {
		let plain = String(text == null ? '' : text);
		if (plain.normalize) plain = plain.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
		return plain
			.replace(/\u0111/g, 'd')
			.replace(/\u0110/g, 'D')
			.toLowerCase()
			.trim();
	}

	const NO_TAG = '__none'; // the "No tag yet" chip

	const listOf = (value) => value || [];
	const chosen = (state) => listOf(state.selected);

	// Assistants that can still be picked: not retired, not missing.
	const live = (roster) =>
		listOf(roster).filter(
			(agent) => agent && agent.slug && agent.status !== 'retired' && agent.status !== 'missing',
		);

	// The key of an assistant's i-th tag: the one the host sent (`tag_keys`), so "Bán hàng" and "bán hàng" share a chip.
	const tagKey = (agent, i, label) => listOf(agent.tag_keys)[i] || fold(label);

	// The Partners page tags, one per key, with how many assistants carry each; most used first, then by label.
	function tagsOf(roster) {
		const byKey = new Map();
		for (const agent of live(roster)) {
			listOf(agent.tags).forEach((label, i) => {
				const key = tagKey(agent, i, label);
				if (!byKey.has(key)) byKey.set(key, { key: key, label: label, count: 0 });
				byKey.get(key).count++;
			});
		}
		return Array.from(byKey.values()).sort(
			(a, b) => b.count - a.count || (a.label < b.label ? -1 : 1),
		);
	}

	function hasTag(agent, key) {
		const labels = listOf(agent.tags);
		if (key === NO_TAG) return !labels.length;
		return labels.some((label, i) => tagKey(agent, i, label) === key);
	}

	const alreadyIn = (state, slug) => listOf(state.exclude).includes(slug);

	// The assistants shown in the list, by the tag filter and the search text. Someone chosen STAYS in `state.selected`
	// when the filter hides them, so changing the filter never loses a choice. In Add members, people already in the
	// team are still listed (labelled "Joined") but after those who are not.
	function visible(roster, state) {
		const wanted = fold(state.query);
		const matches = live(roster).filter((agent) => {
			if (state.tag && !hasTag(agent, state.tag)) return false;
			if (!wanted) return true;
			const fields = [agent.name, agent.role, agent.slug].concat(listOf(agent.tags));
			return fields.some((field) => fold(field).includes(wanted));
		});
		if (!listOf(state.exclude).length) return matches;
		const fresh = matches.filter((agent) => !alreadyIn(state, agent.slug));
		const members = matches.filter((agent) => alreadyIn(state, agent.slug));
		return fresh.concat(members);
	}

	const bySlug = (roster, slug) => listOf(roster).find((agent) => agent.slug === slug) || null;

	// Pick or unpick one assistant (never someone already in the team). Returns a NEW state; the old one is untouched.
	function toggle(state, slug) {
		if (alreadyIn(state, slug)) return state;
		const picked = chosen(state).slice();
		const at = picked.indexOf(slug);
		if (at >= 0) picked.splice(at, 1);
		else picked.push(slug);
		return normalize(Object.assign({}, state, { selected: picked }));
	}

	function setLeader(state, slug) {
		if (!chosen(state).includes(slug)) return state;
		const change = { leader: slug, leaderTouched: true, leaderDropped: false };
		return normalize(Object.assign({}, state, change));
	}

	// The Coordinator is always one of the CHOSEN people:
	// - nobody picked one yet: the first chosen person (the chip shows the Coordinator label);
	// - exactly one person left: that person, since there is no one else to choose;
	// - the current Coordinator was unpicked while others remain: the Coordinator becomes EMPTY and `leaderDropped`
	//   tells the box to say so, so the owner picks again on a chip. It is never handed to someone else quietly.
	function normalize(state) {
		const picked = chosen(state);
		let leader = state.leader || '';
		let dropped = !!state.leaderDropped;
		if (leader && !picked.includes(leader)) {
			leader = '';
			dropped = picked.length > 1;
		}
		if (!leader) {
			if (picked.length === 1) {
				leader = picked[0];
				dropped = false;
			} else if (!state.leaderTouched && !dropped) {
				leader = picked[0] || '';
			}
		}
		if (!picked.length) dropped = false;
		return Object.assign({}, state, { leader: leader, leaderDropped: dropped });
	}

	const displayName = (agent) => agent.name || agent.slug;

	// A team left without a name is called, as in Zalo, after its first three members.
	function autoName(state, roster) {
		return chosen(state)
			.slice(0, 3)
			.map((slug) => {
				const agent = bySlug(roster, slug);
				return agent ? displayName(agent) : slug;
			})
			.join(', ');
	}

	// Creating a team needs a Coordinator among the chosen: with none, Create stays locked until the owner picks one,
	// rather than making a team where nobody answers the shared messages.
	function canSubmit(state) {
		if (state.saving || !chosen(state).length) return false;
		if (docsBusy(state)) return false; // a file still uploading would miss the team
		return state.mode !== 'create' || !!state.leader;
	}

	// ---- documents collected in the create box (2026-11-12) ----
	// state.docs:  [{ name, brain_path, dir }] for a brain file or a whole brain folder (`dir`);
	//              [{ name, path, uid, busy, err }] for an upload (`path` is the staged path /upload returned, empty
	//              while it uploads or when it failed).
	// state.links: ["https://..."]
	const DOCS_MAX = 10; // files, and links: the most the server takes at creation (team_api.CREATE_DOCS_MAX)

	const docsBusy = (state) => listOf(state.docs).some((doc) => doc.busy);

	const hasDoc = (state, brainPath) =>
		listOf(state.docs).some((doc) => doc.brain_path && doc.brain_path === brainPath);

	// A copy of the state with item `index` taken out of the list under `field`.
	function withoutItem(state, field, index) {
		const items = listOf(state[field]).slice();
		items.splice(Number(index), 1);
		return Object.assign({}, state, { [field]: items });
	}

	// Add one file. The same brain file again, or one past DOCS_MAX, changes nothing. Returns the NEW state.
	function addDoc(state, doc) {
		const docs = listOf(state.docs).slice();
		const full = docs.length >= DOCS_MAX;
		if (!doc || full || (doc.brain_path && hasDoc(state, doc.brain_path))) return state;
		docs.push(doc);
		return Object.assign({}, state, { docs: docs });
	}

	const removeDoc = (state, index) => withoutItem(state, 'docs', index);

	const WEB_URL = /^https?:\/\/[^\/.]+(\.[^\/.]+)+(\/.*)?$/i;
	const LOCAL_URL = /^https?:\/\/localhost(:\d+)?(\/.*)?$/i;
	// A scheme such as mailto: or javascript:. "host:8080" does not count: a digit after the colon is a port.
	const OTHER_SCHEME = /^[a-z][a-z0-9+.-]*:(?!\d)/i;

	// A typed address as a link the server takes ("example.com/a" gains https://), or "" when it cannot be one.
	function cleanLink(raw) {
		let url = String(raw == null ? '' : raw).trim();
		if (!url || /\s/.test(url)) return '';
		if (!/^https?:\/\//i.test(url)) {
			if (OTHER_SCHEME.test(url)) return '';
			url = 'https://' + url;
		}
		return WEB_URL.test(url) || LOCAL_URL.test(url) ? url : '';
	}

	// { st, ok }. ok is false when the text is not a link; the state then carries `linkBad` so the box can say so.
	function addLink(state, raw) {
		const url = cleanLink(raw);
		if (!url) {
			const typed = !!String(raw || '').trim();
			return { st: Object.assign({}, state, { linkBad: typed }), ok: false };
		}
		const links = listOf(state.links).slice();
		if (!links.includes(url) && links.length < DOCS_MAX) links.push(url);
		return {
			st: Object.assign({}, state, { links: links, linkDraft: '', linkBad: false }),
			ok: true,
		};
	}

	const removeLink = (state, index) => withoutItem(state, 'links', index);

	// The body for POST /teams: the files that have a source (a failed upload is left out), and the links.
	function docPayload(state) {
		const usable = listOf(state.docs).filter((doc) => doc.brain_path || doc.path);
		return {
			attachments: usable.map((doc) =>
				doc.brain_path
					? { brain_path: doc.brain_path, name: doc.name }
					: { path: doc.path, name: doc.name },
			),
			links: listOf(state.links).slice(),
		};
	}

	// /files/search rows as the box keeps them. A folder's path ends in exactly ONE "/", the spelling the server stores
	// for a folder document, so "already added" is a plain string comparison here and in the team's Info tab.
	function searchRows(items) {
		return listOf(items).map((item) => {
			const isDir = item.type === 'dir';
			const path = isDir ? String(item.path || '').replace(/\/+$/, '') + '/' : item.path;
			return { path: path, name: item.name, dir: isDir };
		});
	}

	const docsCount = (state) =>
		listOf(state.docs).length + listOf(state.links).length + listOf(state.repos).length;

	// 2026-11-15 (the owner asked that agent and team documents can take repos too): GitHub repos picked in the create
	// box. The picker itself is team-github.js, which saves into this box's state; once POST /teams answers, teams.js
	// attaches them to the new team's chat by the same route as the "Repo GitHub" part of the team's Info tab.
	function repoLogo() {
		const github = hasWindow && window.NaotaGithubRepos;
		return github && github.logo ? github.logo : ic('git-branch');
	}
	// Keep each repo name once (compared without case), trimmed, blanks dropped, in the given order.
	function setRepos(state, names) {
		const repos = [];
		const seen = new Set();
		for (const raw of listOf(names)) {
			const name = String(raw || '').trim();
			if (!name || seen.has(name.toLowerCase())) continue;
			seen.add(name.toLowerCase());
			repos.push(name);
		}
		return Object.assign({}, state, { repos: repos });
	}
	const removeRepo = (state, index) => withoutItem(state, 'repos', index);

	// The x on a document chip, removing it; `attr` names which list it is in.
	const removeButton = (attr, index, name) =>
		`<button type="button" class="tmp-sel-x" ${attr}="${index}" aria-label="${esc(tw('teams.pick.doc_remove', { name: name }))}">${ic('x')}</button>`;
	const docName = (title, text) =>
		`<span class="tmp-doc-name" title="${esc(title)}">${esc(text)}</span>`;

	function repoChipsHtml(state) {
		return listOf(state.repos)
			.map(
				(name, i) =>
					`<span class="tmp-doc tmp-repo">${repoLogo()}` +
					docName(name, String(name).split('/').pop()) +
					removeButton('data-repo-del', i, name) +
					'</span>',
			)
			.join('');
	}

	function fileChipHtml(doc, i) {
		let status = '';
		if (doc.busy) status = tw('teams.pick.doc_uploading');
		else if (doc.err) status = tw('teams.pick.doc_failed');
		let glyph = 'upload-cloud';
		if (doc.dir) glyph = 'folder';
		else if (doc.brain_path) glyph = 'file-text';
		const classes = 'tmp-doc' + (doc.err ? ' is-err' : '') + (doc.busy ? ' is-busy' : '');
		return (
			`<span class="${classes}">${ic(glyph)}` +
			docName(doc.brain_path || doc.name, doc.name) +
			(status ? `<span class="tmp-doc-state">${esc(status)}</span>` : '') +
			removeButton('data-doc-del', i, doc.name) +
			'</span>'
		);
	}
	const linkChipHtml = (url, i) =>
		`<span class="tmp-doc">${ic('link')}` +
		docName(url, url.replace(/^https?:\/\//i, '')) +
		removeButton('data-link-del', i, url) +
		'</span>';

	function docChipsHtml(state) {
		const files = listOf(state.docs).map(fileChipHtml).join('');
		const links = listOf(state.links).map(linkChipHtml).join('');
		return files + links + repoChipsHtml(state);
	}

	const docNote = (key, extra) => `<div class="tmp-doc-note"${extra || ''}>${esc(tw(key))}</div>`;

	// Search results: brain files and folders whose name matches (a folder row has `dir` and a path ending in "/").
	// One that is already picked says so and cannot be added twice.
	function docResultsHtml(state) {
		if (!String(state.docQuery || '').trim()) return '';
		if (state.docState === 'searching')
			return docNote('teams.pick.doc_searching', ' role="status"');
		const results = listOf(state.docResults);
		if (!results.length) return docNote('teams.pick.doc_none');
		const full = listOf(state.docs).length >= DOCS_MAX;
		return results
			.map((result, i) => {
				const added = hasDoc(state, result.path);
				const label = tw(added ? 'teams.pick.doc_added' : 'teams.pick.doc_add');
				return (
					`<div class="tmp-doc-res">${ic(result.dir ? 'folder' : 'file-text')}` +
					`<span class="tmp-doc-res-text"><b>${esc(result.name)}</b><i>${esc(result.path)}</i></span>` +
					`<button type="button" class="ws-btn tmp-doc-pick" data-doc-add="${i}"${added || full ? ' disabled' : ''}>` +
					esc(label) +
					'</button></div>'
				);
			})
			.join('');
	}

	function docsSummaryHtml(state) {
		const total = docsCount(state);
		const badge = total ? ` <span class="tmp-chip-n">${total}</span>` : '';
		return esc(tw('teams.pick.docs_add')) + badge;
	}

	// A text box of the documents block, labelled by its own placeholder.
	function docInput(className, type, value, placeholderKey) {
		const placeholder = esc(tw(placeholderKey));
		return `<input class="${className}" type="${type}" value="${esc(value || '')}" placeholder="${placeholder}" aria-label="${placeholder}">`;
	}

	function docsHtml(state) {
		const open = !!(
			state.docsOpen ||
			docsCount(state) ||
			state.docQuery ||
			state.linkDraft ||
			state.repoOpen
		);
		const searchRow =
			'<div class="tmp-docs-row">' +
			docInput('tmp-doc-search', 'search', state.docQuery, 'teams.pick.doc_search_ph') +
			`<button type="button" class="ws-btn tmp-doc-upload">${ic('upload-cloud')} ${esc(tw('teams.pick.doc_upload'))}</button>` +
			'</div>';
		const linkRow =
			'<div class="tmp-docs-row">' +
			docInput('tmp-link-input', 'url', state.linkDraft, 'teams.pick.link_ph') +
			`<button type="button" class="ws-btn tmp-link-add">${esc(tw('teams.pick.link_add'))}</button>` +
			'</div>';
		const linkWarning = state.linkBad
			? `<div class="tmp-doc-note tmp-doc-warn" role="alert">${esc(tw('teams.pick.link_bad'))}</div>`
			: '';
		const repoRow =
			'<div class="tmp-docs-row">' +
			`<button type="button" class="ws-btn tmp-repo-open" aria-expanded="${state.repoOpen ? 'true' : 'false'}">` +
			`${repoLogo()} ${esc(tw('teams.gh_attach'))}</button></div>` +
			`<div class="tmp-repo-box"${state.repoOpen ? '' : ' hidden'}></div>`;
		return (
			`<details class="tmp-desc tmp-docs"${open ? ' open' : ''}>` +
			`<summary class="tmp-docs-sum">${docsSummaryHtml(state)}</summary>` +
			`<p class="tmp-docs-help">${esc(tw('teams.pick.docs_help'))}</p>` +
			`<div class="tmp-docs-chips">${docChipsHtml(state)}</div>` +
			searchRow +
			`<div class="tmp-doc-results">${docResultsHtml(state)}</div>` +
			linkRow +
			linkWarning +
			repoRow +
			'</details>'
		);
	}

	// An assistant's picture through NaotaAvatar when the page has it, else the first letter of the name.
	function face(agent, size) {
		const avatar = hasWindow && window.NaotaAvatar;
		if (avatar && avatar.html && agent && agent.slug) {
			const picture = avatar.html({ slug: agent.slug, avatar: agent.avatar || undefined }, size);
			return `<span class="tmp-face" aria-hidden="true">${picture}</span>`;
		}
		const name = String((agent && (agent.name || agent.slug)) || '?').trim();
		return `<span class="tmp-face tmp-initial" aria-hidden="true">${esc(name.charAt(0).toUpperCase())}</span>`;
	}

	// A preview of the team picture: up to four chosen assistants, the way team pictures look in the list. An empty
	// square while nobody is chosen.
	function previewHtml(roster, state) {
		const shown = chosen(state).slice(0, 4);
		if (!shown.length) {
			return `<span class="tmp-preview tmp-preview-empty" aria-hidden="true">${ic('users')}</span>`;
		}
		const size = shown.length === 1 ? 48 : 24;
		const faces = shown.map((slug) =>
			face(bySlug(roster, slug) || { slug: slug, name: slug }, size),
		);
		const label = esc(tw('teams.pick.preview', { n: chosen(state).length }));
		return `<span class="tmp-preview tmp-preview-${shown.length}" role="img" aria-label="${label}">${faces.join('')}</span>`;
	}

	function tagsHtml(roster, state) {
		const tags = tagsOf(roster);
		if (!tags.length) return '';
		const untagged = live(roster).filter((agent) => !listOf(agent.tags).length).length;
		const current = state.tag || '';
		const chip = (key, label, count) => {
			const on = current === key;
			const badge = count != null ? ` <span class="tmp-chip-n">${count}</span>` : '';
			return (
				`<button type="button" class="tmp-chip${on ? ' is-on' : ''}" data-pick-tag="${esc(key)}" aria-pressed="${on ? 'true' : 'false'}">` +
				esc(label) +
				badge +
				'</button>'
			);
		};
		const chips = [chip('', tw('teams.pick.all'), null)].concat(
			tags.map((tag) => chip(tag.key, tag.label, tag.count)),
		);
		if (untagged) chips.push(chip(NO_TAG, tw('teams.pick.untagged'), untagged));
		return `<div class="tmp-tags" role="group" aria-label="${esc(tw('teams.pick.tags'))}">${chips.join('')}</div>`;
	}

	// The Coordinator control on a chosen chip: a button on each chip when several are chosen, a fixed label on the
	// only chip when one is, nothing in Add members.
	function leaderControl(state, slug, name) {
		if (state.mode !== 'create') return '';
		const isLeader = state.leader === slug;
		const short = esc(tw('teams.pick.leader_short'));
		if (chosen(state).length > 1) {
			return (
				`<button type="button" class="tmp-lead${isLeader ? ' is-on' : ''}" data-pick-leader="${esc(slug)}" ` +
				`aria-pressed="${isLeader ? 'true' : 'false'}" title="${esc(tw('teams.pick.make_leader', { name: name }))}">` +
				short +
				'</button>'
			);
		}
		return isLeader ? `<span class="tmp-lead is-on">${short}</span>` : '';
	}

	function selectedHtml(roster, state) {
		const picked = chosen(state);
		if (!picked.length) {
			return `<div class="tmp-selected tmp-selected-empty">${esc(tw('teams.pick.none_selected'))}</div>`;
		}
		const chips = picked.map((slug) => {
			const agent = bySlug(roster, slug) || { slug: slug, name: slug };
			const name = displayName(agent);
			const isLeader = state.mode === 'create' && state.leader === slug;
			return (
				`<span class="tmp-sel${isLeader ? ' is-lead' : ''}">${face(agent, 24)}` +
				`<span class="tmp-sel-name">${esc(name)}</span>` +
				leaderControl(state, slug, name) +
				`<button type="button" class="tmp-sel-x" data-pick-toggle="${esc(slug)}" aria-label="${esc(tw('teams.pick.unselect', { name: name }))}">` +
				ic('x') +
				'</button></span>'
			);
		});
		return (
			`<div class="tmp-selected" aria-label="${esc(tw('teams.pick.selected_label'))}">${chips.join('')}</div>` +
			leaderHtml(roster, state)
		);
	}

	// The "You" row on top of the list when creating: the owner is the team's creator, apart from the AI Coordinator.
	function ownerRowHtml() {
		const you = tw('teams.pick.you');
		return (
			'<div class="tmp-row tmp-owner">' +
			`<span class="tmp-face tmp-initial tmp-you" aria-hidden="true">${esc(you.charAt(0))}</span>` +
			`<span class="tmp-text"><span class="tmp-name">${esc(you)}</span>` +
			`<span class="tmp-role">${esc(tw('teams.pick.you_role'))}</span></span>` +
			`<span class="tmp-badge">${esc(tw('teams.pick.owner_badge'))}</span></div>`
		);
	}

	function agentRowHtml(state, agent) {
		const joinedAlready = alreadyIn(state, agent.slug);
		const on = joinedAlready || chosen(state).includes(agent.slug);
		const subtitle = agent.role || listOf(agent.tags).join(' · ');
		let roleHtml = '';
		if (joinedAlready)
			roleHtml = `<span class="tmp-role tmp-joined">${esc(tw('teams.pick.joined'))}</span>`;
		else if (subtitle) roleHtml = `<span class="tmp-role">${esc(subtitle)}</span>`;
		const rowClass = 'tmp-row' + (on ? ' is-on' : '') + (joinedAlready ? ' is-joined' : '');
		return (
			`<label class="${rowClass}">` +
			`<input type="checkbox" class="tmp-check" data-pick-slug="${esc(agent.slug)}"${on ? ' checked' : ''}${joinedAlready ? ' disabled' : ''}>` +
			face(agent, 40) +
			`<span class="tmp-text"><span class="tmp-name">${esc(displayName(agent))}</span>${roleHtml}</span>` +
			`<span class="tmp-tick" aria-hidden="true">${on ? ic('check') : ''}</span></label>`
		);
	}

	function listHtml(roster, state) {
		const owner = state.mode === 'create' ? ownerRowHtml() : '';
		const anyone = live(roster).length > 0;
		if (state.rosterState === 'loading' && !anyone) {
			return (
				owner +
				`<div class="tmp-empty tmp-loading" role="status">${esc(tw('teams.pick.loading'))}</div>`
			);
		}
		if (state.rosterState === 'error' && !anyone) {
			return (
				owner +
				`<div class="tmp-empty tmp-load-error" role="alert">${esc(tw('teams.pick.load_error'))} ` +
				`<button type="button" class="ws-btn tmp-reload">${esc(tw('teams.pick.reload'))}</button></div>`
			);
		}
		const rows = visible(roster, state);
		if (!rows.length) {
			const key = anyone ? 'teams.pick.no_match' : 'teams.pick.no_agents';
			return owner + `<div class="tmp-empty">${esc(tw(key))}</div>`;
		}
		return owner + rows.map((agent) => agentRowHtml(state, agent)).join('');
	}

	// The Coordinator line under the chosen chips (in place of a separate chooser). Unpicking the Coordinator is
	// reported plainly.
	function leaderHtml(roster, state) {
		const picked = chosen(state);
		if (state.mode !== 'create' || !picked.length) return '';
		const warn = (key) =>
			`<div class="tmp-leader tmp-leader-warn" role="status">${esc(tw(key))}</div>`;
		if (state.leaderDropped && !state.leader) return warn('teams.pick.leader_dropped');
		if (!state.leader) return warn('teams.pick.leader_empty');
		const agent = bySlug(roster, state.leader) || { name: state.leader };
		const key = picked.length > 1 ? 'teams.pick.leader_many' : 'teams.pick.leader_one';
		const name = agent.name || agent.slug || state.leader;
		return `<div class="tmp-leader">${esc(tw(key, { name: name }))}</div>`;
	}

	function footerHtml(state) {
		const count = chosen(state).length;
		const creating = state.mode === 'create';
		let mainLabel;
		if (creating) mainLabel = tw(state.saving ? 'teams.pick.creating' : 'teams.pick.create');
		else mainLabel = tw(state.saving ? 'teams.pick.adding' : 'teams.pick.add', { n: count });
		const countLabel = tw(creating ? 'teams.pick.count' : 'teams.pick.count_new', { n: count });
		return (
			`<div class="tmp-foot"><span class="tmp-count">${esc(countLabel)}</span>` +
			`<button type="button" class="ws-btn tmp-cancel">${esc(tw('teams.pick.cancel'))}</button>` +
			`<button type="button" class="ws-btn tm-primary tmp-submit"${canSubmit(state) ? '' : ' disabled'}>${esc(mainLabel)}</button>` +
			'</div>'
		);
	}

	// The name, description and documents block of Create. There is no "change picture" button: the team picture is
	// put together from the assistants' pictures, and saving a picture of its own does not exist yet.
	function createFieldsHtml(roster, state) {
		const descOpen = !!(state.desc || state.descOpen);
		const nameField =
			`<label class="tmp-field"><span>${esc(tw('teams.name'))}</span>` +
			`<input class="tmp-name-input" maxlength="120" value="${esc(state.name || '')}" placeholder="${esc(tw('teams.pick.name_ph'))}"></label>`;
		const descField =
			`<details class="tmp-desc"${descOpen ? ' open' : ''}>` +
			`<summary class="tmp-desc-sum">${esc(tw('teams.pick.desc_add'))}</summary>` +
			`<input class="tmp-desc-input" maxlength="2000" value="${esc(state.desc || '')}" placeholder="${esc(tw('teams.pick.desc_ph'))}" aria-label="${esc(tw('teams.description'))}">` +
			'</details>';
		return (
			'<div class="tmp-namebox">' +
			`<span class="tmp-preview-box">${previewHtml(roster, state)}</span>` +
			`<div class="tmp-namecol">${nameField}${descField}</div></div>` +
			`<div class="tmp-docs-box">${docsHtml(state)}</div>`
		);
	}

	function html(state, roster) {
		const creating = state.mode === 'create';
		const title = tw(creating ? 'teams.pick.title_create' : 'teams.pick.title_add');
		const head =
			`<div class="tmp-head"><h2 class="tmp-title" id="tmp-title">${esc(title)}</h2>` +
			`<button type="button" class="tmp-close tmp-cancel" aria-label="${esc(tw('teams.pick.close'))}">${ic('x')}</button></div>`;
		const searchPh = esc(tw('teams.pick.search_ph'));
		const search =
			`<div class="tmp-search"><span class="tmp-search-ico" aria-hidden="true">${ic('search')}</span>` +
			`<input class="tmp-search-input" type="search" value="${esc(state.query || '')}" placeholder="${searchPh}" aria-label="${searchPh}"></div>`;
		const error = state.error
			? `<div class="tmp-error" role="alert">${esc(state.error)}</div>`
			: '';
		const body =
			'<div class="tmp-body">' +
			(creating ? createFieldsHtml(roster, state) : '') +
			search +
			`<div class="tmp-tags-box">${tagsHtml(roster, state)}</div>` +
			`<div class="tmp-selected-box">${selectedHtml(roster, state)}</div>` +
			`<div class="tmp-list" role="list">${listHtml(roster, state)}</div>` +
			error +
			'</div>';
		return (
			'<div class="tmp-layer"><div class="tmp-scrim tmp-cancel"></div>' +
			'<div class="tmp-dialog" role="dialog" aria-modal="true" aria-labelledby="tmp-title">' +
			head +
			body +
			`<div class="tmp-foot-box">${footerHtml(state)}</div></div></div>`
		);
	}

	const api = {
		fold: fold,
		tagsOf: tagsOf,
		visible: visible,
		toggle: toggle,
		normalize: normalize,
		autoName: autoName,
		canSubmit: canSubmit,
		html: html,
		listHtml: listHtml,
		selectedHtml: selectedHtml,
		tagsHtml: tagsHtml,
		leaderHtml: leaderHtml,
		footerHtml: footerHtml,
		previewHtml: previewHtml,
		setLeader: setLeader,
		NO_TAG: NO_TAG,
		DOCS_MAX: DOCS_MAX,
		docsBusy: docsBusy,
		hasDoc: hasDoc,
		addDoc: addDoc,
		removeDoc: removeDoc,
		cleanLink: cleanLink,
		setRepos: setRepos,
		removeRepo: removeRepo,
		repoChipsHtml: repoChipsHtml,
		addLink: addLink,
		removeLink: removeLink,
		docPayload: docPayload,
		docsCount: docsCount,
		docsHtml: docsHtml,
		docChipsHtml: docChipsHtml,
		docResultsHtml: docResultsHtml,
		docsSummaryHtml: docsSummaryHtml,
		searchRows: searchRows,
		setStrings: function (strings) {
			fallbackStrings = strings || {};
		},
	};
	if (hasWindow) window.NaotaTeamPicker = api;
	if (inNode) module.exports = api;
})();
