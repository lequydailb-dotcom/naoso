// Partners page (#workspace): assistants and workflows on the left, the shared chat box in
// the middle, and settings / history / jobs on the right. The chat box is borrowed from the
// main page and handed back on leave. Other scripts reach it via window.NaotaWorkspace.
(function () {
	'use strict';
	// i18n lookup; falls back to the key itself outside the browser.
	var t = function (key, value) {
		return window.t ? window.t(key, value) : key;
	};
	// Run fn once the lazily loaded script group is in (teams.js, packs.js...).
	var lazyCall = function (group, handler) {
		return window.NaotaNapCham ? window.NaotaNapCham.goi(group, handler) : handler();
	};
	// The (i) toggle from info-tip.js; node tests have no NaotaInfo, so the panel is inlined.
	function infoButton() {
		var infoTip = typeof window !== 'undefined' && window.NaotaInfo;
		return infoTip ? infoTip.btn(t('info.more')) : '';
	}
	function infoPanel(html) {
		var infoTip = typeof window !== 'undefined' && window.NaotaInfo;
		return infoTip ? infoTip.body(html) : '<div class="info-body">' + html + '</div>';
	}
	var iconHtml = function (name, opts) {
		return window.ic ? window.ic(name, opts) : '';
	};
	function escapeHtml(text) {
		return String(text == null ? '' : text).replace(/[&<>"']/g, function (ch) {
			return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
		});
	}
	// Lowercase and strip Vietnamese accents so search ignores diacritics.
	function foldAccents(text) {
		return String(text || '')
			.normalize('NFD')
			.replace(/[̀-ͯ]/g, '')
			.replace(/\u0111/g, 'd')
			.replace(/\u0110/g, 'D')
			.toLowerCase();
	}
	// Key of the brain on screen, as the sessions module reports it.
	function brainKey() {
		try {
			return window.NaotaSessions ? window.NaotaSessions.brain() : 'brain';
		} catch (err) {
			return 'brain';
		}
	}
	async function getJson(url, init) {
		var res = await fetch(url, init);
		return res.json();
	}
	function formOf(fields) {
		var form = new FormData();
		Object.keys(fields).forEach(function (key) {
			form.append(key, fields[key]);
		});
		return form;
	}

	function avatarHtml(agent, size, state) {
		return window.NaotaAvatar ? window.NaotaAvatar.html(agent, size, state) : iconHtml('bot');
	}
	function agentBySlug(slug) {
		return (
			view.agents.find(function (agent) {
				return agent.slug === slug || agent.name === slug;
			}) || { slug: slug || '' }
		);
	}
	// listLoaded tells a brand-new empty brain apart from a list request that failed:
	// both leave empty arrays, but only the first may show the onboarding screen.
	var openTicket = 0,
		chatUsable = false,
		pageShown = false,
		queuedOpen = null,
		listLoaded = false;
	// Bumped on every mount; a list fetch started on an older mount (or another brain) is dropped.
	var mountCount = 0;
	// True when the page was built before the dictionary arrived, so every label is a raw key.
	// console.js reads it and mounts the page once more when i18n is ready.
	var builtBeforeI18n = false;
	// The main brain's chat that was open before entering, handed back on leave (restoreMainChat).
	var mainChatBefore = null;
	// Lock or unlock the borrowed chat box. Send is shared with app.js, which owns the final say.
	function setChatUsable(value) {
		chatUsable = value;
		var inputEl = document.getElementById('chatInput');
		if (inputEl) inputEl.disabled = !value;
		['plusBtn', 'sendBtn'].forEach(function (id) {
			var btn = document.getElementById(id);
			if (!btn) return;
			if (id === 'plusBtn') {
				btn.disabled = !value;
				return;
			}
			btn.dataset.wsLock = value ? '' : '1';
			if (window.NaotaSyncActiveUI) window.NaotaSyncActiveUI();
			else btn.disabled = !value;
		});
		var filesBtn = view.el && view.el.querySelector('#wsFiles');
		if (filesBtn) filesBtn.disabled = !value;
		var run = view.el && view.el.querySelector('#wsRun');
		if (run) run.disabled = !value;
	}
	function showChatState(state) {
		if (!pageShown || !view.el || view.loai !== 'agent') return;
		view.el
			.querySelectorAll(
				'.ws-id .agent-avatar, .aa-preview .agent-avatar, .ws-item.on .agent-avatar',
			)
			.forEach(function (root) {
				root.dataset.state = state || 'idle';
			});
	}
	// Order: Naota Core first, then pinned rows, then most recent stamp, then name.
	function sortByRecent(list, field) {
		return list.slice().sort(function (left, right) {
			var sysA = left.system ? 1 : 0,
				sysB = right.system ? 1 : 0;
			if (sysA !== sysB) return sysB - sysA;
			var pinA = left.pinned ? 1 : 0,
				pinB = right.pinned ? 1 : 0;
			if (pinA !== pinB) return pinB - pinA;
			var timeA = Number(left[field] || 0),
				timeB = Number(right[field] || 0);
			if (timeA !== timeB) return timeB - timeA;
			return String(left.name || '').localeCompare(String(right.name || ''), 'vi');
		});
	}
	// Workflow groups come from the `group` field; rows without one fall into this default group.
	var DEFAULT_GROUP = 'Chung';
	var FOLDED_STORE = 'naota_ws_thu';
	function groupOf(member) {
		return String((member && member.group) || '').trim() || DEFAULT_GROUP;
	}
	function readFolded() {
		try {
			return JSON.parse(localStorage.getItem(FOLDED_STORE) || '{}') || {};
		} catch (err) {
			return {};
		}
	}
	function saveFolded() {
		try {
			localStorage.setItem(FOLDED_STORE, JSON.stringify(view.thu));
		} catch (err) {}
	}
	function foldedKey() {
		return brainKey() + '|' + view.loai;
	}
	function isFolded(name) {
		return (view.thu[foldedKey()] || []).indexOf(name) >= 0;
	}
	function toggleFolded(name) {
		var list = view.thu[foldedKey()] || (view.thu[foldedKey()] = []);
		var idx = list.indexOf(name);
		if (idx >= 0) list.splice(idx, 1);
		else list.push(name);
		saveFolded();
	}
	// Split the filtered, sorted list into drawing blocks: Naota Core, needs-you, pinned,
	// unread, then either one rest block (filtered) or one block per group (default group last).
	// Remove the rows matching `test` from `rows` and hand them back separately.
	function splitOff(rows, test) {
		var taken = [],
			kept = [];
		(rows || []).forEach(function (member) {
			(test(member) ? taken : kept).push(member);
		});
		return { taken: taken, kept: kept };
	}
	function buildBlocks(list, onlyGroup, emptyGroups, needsYou, isUnread) {
		var out = [];
		var rows = list || [];
		var part = splitOff(rows, function (member) {
			return member.system;
		});
		if (part.taken.length) {
			out.push({ he: true, nhom: '', items: part.taken });
			rows = part.kept;
		}
		if (typeof needsYou === 'function') {
			part = splitOff(rows, needsYou);
			if (part.taken.length) {
				out.push({ can: true, nhom: '', items: part.taken });
				rows = part.kept;
			}
		}
		part = splitOff(rows, function (member) {
			return !!member.pinned;
		});
		var rest = part.kept;
		if (part.taken.length) out.push({ ghim: true, nhom: '', items: part.taken });
		if (typeof isUnread === 'function') {
			part = splitOff(rest, isUnread);
			if (part.taken.length) {
				out.push({ unread: true, nhom: '', items: part.taken });
				rest = part.kept;
			}
		}
		if (onlyGroup) {
			if (!rest.length) return out;
			var labelled = out.length > 0;
			out.push({ ghim: false, nhom: onlyGroup, items: rest, theoNhom: false, tieuDe: labelled });
			return out;
		}
		var byGroup = {};
		rest.forEach(function (member) {
			var name = groupOf(member);
			if (!byGroup[name]) byGroup[name] = [];
			byGroup[name].push(member);
		});
		(emptyGroups || []).forEach(function (raw) {
			var name = String(raw || '').trim();
			if (name && name !== DEFAULT_GROUP && !byGroup[name]) byGroup[name] = [];
		});
		var names = Object.keys(byGroup).sort(function (left, right) {
			if (left === DEFAULT_GROUP || right === DEFAULT_GROUP) return left === DEFAULT_GROUP ? 1 : -1;
			return left.localeCompare(right, 'vi');
		});
		names.forEach(function (name) {
			out.push({ ghim: false, nhom: name, items: byGroup[name], theoNhom: true, tieuDe: true });
		});
		return out;
	}

	// Pseudo filter values start with a space, which no real tag can (the server trims tags).
	var UNTAGGED = ' none';
	var AUTO_ON = ' auto';
	function autoIsOn(autoMap, slug) {
		var rec = autoMap && autoMap[slug];
		return !!(rec && rec.enabled && rec.status === 'active');
	}
	// A missing or retired assistant can never be on, but its Auto block holds the confirm buttons.
	function autoNeedsConfirm(autoMap, slug) {
		var rec = autoMap && autoMap[slug];
		return !!(rec && (rec.status === 'missing' || rec.status === 'retired'));
	}
	function coreAutoEntry(member) {
		var rec = view.rs[member.slug] || {};
		return {
			slug: member.slug,
			name: member.name,
			enabled: true,
			status: 'active',
			goals_open: rec.goals_open || 0,
		};
	}
	function isPseudoFilter(value) {
		return value === UNTAGGED || value === AUTO_ON;
	}
	// Tags of a row; an old server without `tags` turns a real group into one tag.
	function tagNames(member) {
		if (member && Array.isArray(member.tags)) return member.tags.map(String);
		var name = String((member && member.group) || '').trim();
		return name && name !== DEFAULT_GROUP ? [name] : [];
	}
	// Local stand-in for the server's tag key (NFC + lowercase) when `tag_keys` is absent.
	function fallbackTagKey(raw) {
		var text = String(raw == null ? '' : raw);
		try {
			text = text.normalize('NFC');
		} catch (err) {}
		return text.toLowerCase();
	}
	function tagPairs(member) {
		var tags = tagNames(member);
		var keys =
			member && Array.isArray(member.tag_keys) && member.tag_keys.length === tags.length
				? member.tag_keys.map(String)
				: null;
		return tags.map(function (name, idx) {
			return { ten: name, key: keys ? keys[idx] : fallbackTagKey(name) };
		});
	}
	function hasTagKey(member, key) {
		return tagPairs(member).some(function (pair) {
			return pair.key === key;
		});
	}
	// A filter value may be a key or a typed name: map it to the key the host data uses.
	function resolveTagKey(list, value) {
		// First look for an exact key, then for a tag spelled exactly like the value.
		var fields = ['key', 'ten'];
		for (var f = 0; f < fields.length; f++) {
			var found = null;
			(list || []).some(function (member) {
				return tagPairs(member).some(function (pair) {
					if (pair[fields[f]] !== value) return false;
					found = pair.key;
					return true;
				});
			});
			if (found != null) return found;
		}
		return fallbackTagKey(value);
	}
	// Every tag in the list with its count, plus how many rows have none. A Map keeps
	// names like "__proto__" safe.
	function countTags(list) {
		var map = new Map(),
			untagged = 0;
		(list || []).forEach(function (member) {
			var pairs = tagPairs(member);
			if (!pairs.length) untagged++;
			pairs.forEach(function (pair) {
				if (!map.has(pair.key)) map.set(pair.key, { ten: pair.ten, key: pair.key, n: 0 });
				map.get(pair.key).n++;
			});
		});
		var out = orderTags(Array.from(map.values()));
		return { tags: out, khong: untagged };
	}
	function orderTags(list) {
		var reorder = typeof window !== 'undefined' && window.NaotaReorder;
		return reorder
			? reorder.sortTags(
					list,
					'tags_agents',
					function (tag) {
						return tag.key;
					},
					function (tag) {
						return tag.ten;
					},
				)
			: list.sort(function (left, right) {
					return left.ten.localeCompare(right.ten, 'vi');
				});
	}

	// Filter by tag (agents) or group (workflows), then by every word of the search text.
	function filterItems(list, query, filter, byTag, autoMap) {
		var needle = foldAccents(query || '').trim();
		var wantKey = byTag && filter && !isPseudoFilter(filter) ? resolveTagKey(list, filter) : null;
		return list.filter(function (member) {
			if (byTag) {
				if (filter === UNTAGGED) {
					if (tagNames(member).length) return false;
				} else if (filter === AUTO_ON) {
					if (!autoIsOn(autoMap, member.slug)) return false;
				} else if (wantKey != null && !hasTagKey(member, wantKey)) return false;
			} else if (filter && (member.group || 'Chung') !== filter) return false;
			if (!needle) return true;
			var haystack = foldAccents(
				[
					member.name,
					member.role,
					member.description,
					member.slug,
					byTag ? tagNames(member).join(' ') : member.group,
				].join(' '),
			);
			return needle.split(/\s+/).every(function (part) {
				return haystack.indexOf(part) >= 0;
			});
		});
	}
	function blankStep(idx) {
		return { i: idx, agent: '', trang_thai: 'cho', loi: '' };
	}
	function freshProgress(count) {
		var steps = [];
		for (var idx = 0; idx < count; idx++) steps.push(blankStep(idx));
		return { buoc: steps, hien_tai: -1, trang_thai: 'cho', cho_duyet: null, run_id: '' };
	}
	// State machine for one workflow run, fed the raw events of execute_workflow.
	// A failed step never turns green again, whatever event follows.
	function applyEvent(progress, evt) {
		var idx = Number(evt.i);
		if (evt.type === 'start') {
			progress.run_id = evt.run_id || '';
			while (progress.buoc.length < Number(evt.steps || 0))
				progress.buoc.push(blankStep(progress.buoc.length));
			progress.trang_thai = 'dang';
		} else if (evt.type === 'step_start') {
			while (progress.buoc.length <= idx) progress.buoc.push(blankStep(progress.buoc.length));
			progress.buoc[idx].agent = evt.agent || progress.buoc[idx].agent;
			progress.buoc[idx].trang_thai = 'dang';
			progress.hien_tai = idx;
			progress.trang_thai = 'dang';
		} else if (evt.type === 'step_done') {
			if (progress.buoc[idx] && progress.buoc[idx].trang_thai !== 'loi')
				progress.buoc[idx].trang_thai = 'xong';
		} else if (evt.type === 'step_error') {
			if (progress.buoc[idx]) {
				progress.buoc[idx].trang_thai = 'loi';
				progress.buoc[idx].loi = evt.content || progress.buoc[idx].loi;
			}
		} else if (evt.type === 'wait_user') {
			progress.trang_thai = 'cho';
			progress.cho_duyet = {
				node: evt.node || '',
				prompt: evt.prompt || '',
				task_id: evt.task_id || '',
				code: evt.code || '',
			};
		} else if (evt.type === 'error') {
			progress.trang_thai = 'loi';
			var pos = isFinite(idx) ? idx : progress.hien_tai;
			if (pos >= 0 && progress.buoc[pos] && progress.buoc[pos].trang_thai !== 'xong') {
				progress.buoc[pos].trang_thai = 'loi';
				progress.buoc[pos].loi = evt.content || progress.buoc[pos].loi;
			}
		} else if (evt.type === 'stopped') {
			progress.trang_thai = 'dung';
			progress.cho_duyet = null;
			progress.buoc.forEach(function (step) {
				if (step.trang_thai === 'dang') step.trang_thai = 'cho';
			});
		} else if (evt.type === 'done') {
			progress.trang_thai = 'xong';
			progress.cho_duyet = null;
			progress.buoc.forEach(function (step) {
				if (step.trang_thai !== 'loi') step.trang_thai = 'xong';
			});
		}
		return progress;
	}
	function percentDone(progress) {
		if (!progress.buoc.length) return 0;
		if (progress.trang_thai === 'xong') return 100;
		return Math.round(
			(progress.buoc.filter(function (step) {
				return step.trang_thai === 'xong';
			}).length /
				progress.buoc.length) *
				100,
		);
	}

	// Right column tabs in drawing order: history, jobs, settings.
	var RIGHT_TABS = ['lichsu', 'viec', 'cai'];
	// Rows drawn per page of the left list, same page size as the history column.
	var PAGE_SIZE = 20;
	// Page state. Its property names are read by tests through NaotaWorkspace.state().
	var view = {
		loai: 'agent',
		q: '',
		nhom: '',
		thu: readFolded(),
		agents: [],
		workflows: [],
		chon: { agent: null, workflow: null },
		el: null,
		tienDo: {},
		sessionCuaPhien: {},
		tabPhai: 'lichsu',
		rs: {},
		rsSaving: {},
		packSaving: {},
		jc: {},
		un: {},
		unWf: {},
		tabCua: { agent: 'lichsu', workflow: 'cai' },
		hien: PAGE_SIZE,
		lanChay: {},
		menu: null,
	};

	// Last chat opened per partner (brain + channel). Lives outside the page state so a
	// return visit opens it from the chat cache at once; the server's answer still wins.
	var lastChatBy = {};
	function lastChatKey(entry) {
		return brainKey() + '|' + channelOf(entry);
	}

	function currentList() {
		return view.loai === 'agent' ? view.agents : view.workflows;
	}
	function channelOf(entry) {
		return (view.loai === 'agent' ? 'agent:' : 'workflow:') + entry.slug;
	}
	function selectedItem() {
		var slug = view.chon[view.loai];
		return (
			currentList().find(function (member) {
				return member.slug === slug;
			}) || null
		);
	}
	var SPOT_STORE = 'naota_workspace_view';
	function readSpot() {
		try {
			var spot = JSON.parse(localStorage.getItem(SPOT_STORE) || 'null');
			return spot && spot.brain === brainKey() && spot.sessionId ? spot : null;
		} catch (err) {
			return null;
		}
	}
	function saveSpot(id) {
		var entry = selectedItem();
		if (!id || !entry) return;
		try {
			localStorage.setItem(
				SPOT_STORE,
				JSON.stringify({
					brain: brainKey(),
					kind: view.loai,
					slug: entry.slug,
					sessionId: id,
					mainSessionId: mainChatBefore,
				}),
			);
		} catch (err) {}
	}
	function stepsOf(entry) {
		return (entry && entry.steps) || [];
	}
	// Width at which the left list becomes a drawer (must match console.css).
	function isDrawerWidth() {
		try {
			return window.matchMedia('(max-width: 900px)').matches;
		} catch (err) {
			return false;
		}
	}
	// Compare by slug: fetchLists swaps in new objects, so identity would drop valid redraws.
	function stillViewing(entry) {
		var member = selectedItem();
		return !!(entry && member && member.slug === entry.slug);
	}

	// Auto state per slug. A failed read keeps the previous map instead of wiping the switches.
	function autoMapFrom(reply, prior) {
		if (!reply || !Array.isArray(reply.agents)) return prior || {};
		var map = {};
		reply.agents.forEach(function (agent) {
			if (agent && agent.slug) map[agent.slug] = agent;
		});
		return map;
	}
	// Read the Auto state after the list is shown; results from an old mount are ignored.
	async function fetchAutoState() {
		var mountAtStart = mountCount,
			brainAtStart = brainKey();
		var reply = await getJson('/resonance/agents?brain=' + encodeURIComponent(brainAtStart)).catch(
			function () {
				return null;
			},
		);
		if (mountAtStart !== mountCount || brainAtStart !== brainKey()) return false;
		view.rs = autoMapFrom(reply, view.rs);
		return true;
	}
	var countBusy = false,
		countAgain = false;
	// One job count request at a time; events during a request trigger exactly one more.
	async function fetchJobCounts() {
		var mountAtStart = mountCount,
			brainAtStart = brainKey(),
			jobsApi = window.NaotaAgentJobs;
		if (!jobsApi || !jobsApi.loadCounts) return false;
		if (countBusy) {
			countAgain = true;
			return false;
		}
		countBusy = true;
		var counts;
		try {
			counts = await jobsApi.loadCounts(brainAtStart);
		} finally {
			countBusy = false;
		}
		if (countAgain) {
			countAgain = false;
			setTimeout(scheduleJobCounts, 0);
		}
		if (mountAtStart !== mountCount || brainAtStart !== brainKey() || !counts) return false;
		view.jc = counts;
		return true;
	}
	var jobCountTimer = null;

	var unreadBusy = false,
		unreadAgain = false,
		unreadTimer = null;
	function unreadSkipQuery() {
		try {
			return (
				(window.NaotaChatSide &&
					window.NaotaChatSide.unreadSkipQuery &&
					window.NaotaChatSide.unreadSkipQuery()) ||
				''
			);
		} catch (err) {
			return '';
		}
	}
	// Unread count, newest message and mute per partner and workflow, one request per brain.
	async function fetchUnread() {
		var mountAtStart = mountCount,
			brainAtStart = brainKey();
		if (unreadBusy) {
			unreadAgain = true;
			return false;
		}
		unreadBusy = true;
		var reply = null;
		try {
			reply = await getJson(
				'/agents/unread?brain=' + encodeURIComponent(brainAtStart) + unreadSkipQuery(),
			);
		} catch (err) {
			reply = null;
		} finally {
			unreadBusy = false;
		}
		if (unreadAgain) {
			unreadAgain = false;
			setTimeout(scheduleUnread, 0);
		}
		if (mountAtStart !== mountCount || brainAtStart !== brainKey() || !reply || !reply.ok)
			return false;
		view.un = reply.agents || {};
		view.unWf = reply.workflows || {};
		view.unBrain = brainAtStart;
		view.agents.forEach(function (agent) {
			var mark = view.un[agent.slug];
			if (mark && Number(mark.last_at) > Number(agent.last_chat_at || 0))
				agent.last_chat_at = Number(mark.last_at);
		});
		view.agents = sortByRecent(view.agents, 'last_chat_at');
		return true;
	}
	// Coalesce unread refreshes into one request 800 ms after the last event.
	function scheduleUnread() {
		if (!pageShown) return;
		if (unreadTimer) clearTimeout(unreadTimer);
		unreadTimer = setTimeout(function () {
			unreadTimer = null;
			if (pageShown)
				fetchUnread().then(function (fresh) {
					if (fresh && pageShown) {
						if (view.el) paintTabDots(view.el);
						drawList();
					}
				});
		}, 800);
	}
	function tabDotMarkup() {
		var label = escapeHtml(t('sess.unread'));
		return (
			'<span class="cs-proj-unread ws-tab-unread" role="img" title="' +
			label +
			'" aria-label="' +
			label +
			'" hidden></span>'
		);
	}
	function paintTabDots(root) {
		if (!root) return;
		root.querySelectorAll('[data-loai]').forEach(function (btn) {
			var dotEl = btn.querySelector('.ws-tab-unread');
			if (dotEl) dotEl.hidden = !kindHasUnread(btn.dataset.loai);
		});
	}
	// Red dot on a right tab: History has another unread chat, Jobs has a job that needs you.
	function rightTabDotMarkup(tab) {
		var label = escapeHtml(t(tab === 'viec' ? 'ws.rtab_jobs_need' : 'sess.unread'));
		return (
			'<span class="cs-proj-unread ws-rtab-dot" data-rtab-dot="' +
			tab +
			'" role="img" title="' +
			label +
			'" aria-label="' +
			label +
			'" hidden></span>'
		);
	}
	function rightTabDotState(member) {
		var isAgent = view.loai === 'agent',
			jobsApi = typeof window !== 'undefined' ? window.NaotaAgentJobs : null;
		return {
			lichsu: !!member && unreadCount(member.slug) > 0,
			viec:
				!!member &&
				isAgent &&
				!!(view.jc && jobsApi && jobsApi.statusOf) &&
				jobsApi.statusOf(view.jc[member.slug]) === 'need',
		};
	}
	function paintRightTabDots(root) {
		if (!root) return;
		var dotOn = rightTabDotState(selectedItem());
		root.querySelectorAll('[data-rtab-dot]').forEach(function (dotEl) {
			dotEl.hidden = !dotOn[dotEl.getAttribute('data-rtab-dot')];
		});
	}
	function unreadFilteredOut() {
		if (!view.q && !view.nhom) return false;
		var shown = {};
		filterItems(currentList(), view.q, view.nhom, view.loai === 'agent', view.rs).forEach(
			function (member) {
				shown[member.slug] = 1;
			},
		);
		return currentList().some(function (member) {
			return !shown[member.slug] && unreadCount(member.slug) > 0;
		});
	}
	// A dot on the filter button when the filter or search hides an unread row.
	function paintFilterDot(root) {
		var current = root && root.querySelector('#wsGroup .cs-proj-cur');
		if (!current) return;
		var dotEl = current.querySelector('.ws-filter-unread'),
			hiddenDot = unreadFilteredOut();
		if (hiddenDot && !dotEl) {
			var label = escapeHtml(t('ws.unread_hidden'));
			current.insertAdjacentHTML(
				'beforeend',
				'<span class="cs-proj-unread ws-filter-unread" role="img" title="' +
					label +
					'" aria-label="' +
					label +
					'"></span>',
			);
		} else if (!hiddenDot && dotEl) dotEl.parentNode.removeChild(dotEl);
	}
	// Mute deadline in seconds, -1 for forever, 0 when not muted.
	function mutedUntil(mark) {
		var until = Number((mark && mark.muted_until) || 0);
		return until === -1 || until > Date.now() / 1000 ? until : 0;
	}
	function unreadCount(slug, kind) {
		var mark = ((kind || view.loai) === 'workflow' ? view.unWf : view.un)[slug];
		return mark ? Number(mark.n) || 0 : 0;
	}
	function kindHasUnread(kind) {
		var map = kind === 'workflow' ? view.unWf : view.un,
			list = kind === 'workflow' ? view.workflows : view.agents;
		return (list || []).some(function (member) {
			var mark = map && map[member.slug];
			return !!(mark && Number(mark.n) > 0);
		});
	}
	function muteMarkHtml(member) {
		return mutedUntil(view.un[member.slug])
			? '<span class="tm-muted" title="' +
					escapeHtml(t('ws.muted')) +
					'" aria-label="' +
					escapeHtml(t('ws.muted')) +
					'">' +
					iconHtml('bell-off') +
					'</span>'
			: '';
	}
	// Unread pill on the avatar's corner; grey while the partner is muted.
	function unreadPillHtml(member, kind) {
		var unread = unreadCount(member.slug, kind);
		var muted = (kind || view.loai) === 'workflow' ? 0 : mutedUntil(view.un[member.slug]);
		return unread
			? '<span class="notification-badge tm-unread ws-av-unread' +
					(muted ? ' is-muted' : '') +
					'" title="' +
					escapeHtml(t('ws.unread_n', { n: unread })) +
					'">' +
					(unread > 99 ? '99+' : String(unread)) +
					'</span>'
			: '';
	}
	async function setMute(entry, span) {
		var res;
		try {
			res = await getJson('/agents/mute', {
				method: 'POST',
				body: formOf({ brain: brainKey(), slug: entry.slug, choice: span }),
			});
		} catch (err) {
			res = null;
		}
		if (!res || !res.ok) {
			view.tagNote = { loi: true, msg: t('ws.mute_err') };
			if (pageShown) drawLeft();
			return;
		}
		view.tagNote = null;
		view.un[entry.slug] = view.un[entry.slug] || { n: 0, last_at: 0 };
		view.un[entry.slug].muted_until = res.muted_until;
		if (pageShown) drawList();
	}
	// Recount job badges 800 ms after the last group event, only while the agent list is visible.
	function scheduleJobCounts() {
		if (!pageShown || view.loai !== 'agent' || (typeof document !== 'undefined' && document.hidden))
			return;
		if (jobCountTimer) clearTimeout(jobCountTimer);
		jobCountTimer = setTimeout(function () {
			jobCountTimer = null;
			if (pageShown && view.loai === 'agent')
				fetchJobCounts().then(function (fresh) {
					if (fresh && pageShown && view.loai === 'agent') drawList();
				});
		}, 800);
	}
	// Toggle one assistant's Auto from the card switch or the menu. Locked while saving;
	// only the server's answer changes the state.
	function flipAuto(slug, wantOn) {
		var autoRow = view.rs[slug],
			autoApi = window.NaotaResonanceAgent;
		if (!autoApi || !autoRow || view.rsSaving[slug]) return false;
		var confirmText = wantOn
			? autoApi.onConfirmText
				? autoApi.onConfirmText(autoRow)
				: ''
			: autoApi.offConfirmText(autoRow);
		if (confirmText && !window.confirm(confirmText)) {
			drawList();
			return false;
		}
		view.rsSaving[slug] = true;
		drawList();
		autoApi.toggleAgent(slug, wantOn).then(function (outcome) {
			settleToggle(slug, outcome);
			if (pageShown) drawLeft();
		});
		return true;
	}
	// Clear the saving flag of that one assistant and keep or clear the error note.
	function settleToggle(slug, outcome) {
		delete view.rsSaving[slug];
		view.tagNote =
			outcome && outcome.ok
				? null
				: { loi: true, msg: t('resonance.t0_failed', { error: (outcome && outcome.error) || '' }) };
	}
	function repaintAuto() {
		if (view.el) drawFilterBar(view.el);
		drawList();
	}
	var listDrawTimer = 0;
	function drawListSoon() {
		if (listDrawTimer) return;
		listDrawTimer = setTimeout(function () {
			listDrawTimer = 0;
			if (pageShown && view.el) drawList();
		}, 0);
	}
	// Load agents (light list, no prompts) and active workflows. Returns false when the answer
	// is stale, throws when the server sends no real list. Auto, jobs and unread load after it.
	async function fetchLists() {
		var mountAtStart = mountCount,
			brainAtStart = brainKey();
		var brainParam = encodeURIComponent(brainAtStart);
		var replies = await Promise.all([
			getJson('/agents?brain=' + brainParam + '&prompt=0&system=1'),
			getJson('/workflows?brain=' + brainParam),
		]);
		// A newer mount or another brain took over while this was in flight: drop the answer.
		if (mountAtStart !== mountCount || brainAtStart !== brainKey()) return false;
		var agentsReply = replies[0],
			flowsReply = replies[1];
		var usable =
			agentsReply &&
			Array.isArray(agentsReply.agents) &&
			flowsReply &&
			Array.isArray(flowsReply.workflows);
		if (!usable) {
			var reason = (agentsReply && agentsReply.error) || (flowsReply && flowsReply.error);
			throw new Error(reason || 'list');
		}
		refreshSideState();
		view.agents = sortByRecent(agentsReply.agents, 'last_chat_at');
		var activeFlows = flowsReply.workflows.filter(function (flow) {
			return flow.status === 'active';
		});
		view.workflows = sortByRecent(activeFlows, 'last_run_at');
		listLoaded = true;
		return true;
	}
	// Auto state, job counts and unread counts load on their own requests, so a slow one
	// never holds the list back; each redraws only once it brings something new.
	function refreshSideState() {
		fetchAutoState().then(function (fresh) {
			if (!fresh || !pageShown || view.loai !== 'agent') return;
			if (view.el) drawFilterBar(view.el);
			drawListSoon();
			drawAuto(selectedItem());
		});
		fetchJobCounts().then(function (fresh) {
			if (fresh && pageShown && view.loai === 'agent') drawListSoon();
		});
		fetchUnread().then(function (fresh) {
			if (!fresh || !pageShown) return;
			if (view.el) paintTabDots(view.el);
			drawListSoon();
		});
	}

	function loadingHtml(key) {
		return (
			'<div class="pg-loading" role="status" aria-live="polite">' + escapeHtml(t(key)) + '</div>'
		);
	}

	// Drag handle on the inner edge of a side column.
	function resizerHtml(side, labelKey) {
		return (
			`<div class="ws-resize ws-resize-${side}" data-resize="${side}" role="separator" ` +
			`aria-orientation="vertical" tabindex="0" aria-label="${escapeHtml(t(labelKey))}" ` +
			`title="${escapeHtml(t('ws.resize_hint'))}"></div>`
		);
	}
	function iconLabelButton(attrs, icon, labelKey) {
		return `<button type="button" ${attrs}>${iconHtml(icon)} ${escapeHtml(t(labelKey))}</button>`;
	}
	// Left column: kind tabs, filter bar with the folding search, the list, and the create buttons.
	function leftColumnHtml() {
		var kindTab = function (kind, icon, labelKey) {
			return (
				`<button type="button" data-loai="${kind}">${iconHtml(icon)} ` +
				`${escapeHtml(t(labelKey))}${tabDotMarkup()}</button>`
			);
		};
		var searchText = t('ws.search_ph');
		var searchBtn =
			'<button type="button" class="ws-ico ws-search-btn" id="wsSearchBtn" aria-controls="wsSearch" ' +
			`aria-expanded="${view.q ? 'true' : 'false'}" ${tipAttrs(searchText)}>${iconHtml('search')}</button>`;
		var searchBox =
			`<input class="ws-search" id="wsSearch" data-esc${view.q ? '' : ' hidden'} ` +
			`value="${escapeHtml(view.q)}" placeholder="${escapeHtml(searchText)}">`;
		var foot = [
			iconLabelButton('class="ws-btn" id="wsNew"', 'plus', 'ws.new_item'),
			iconLabelButton('class="ws-btn" id="wsImport"', 'upload-cloud', 'ws.upload_agent'),
			iconLabelButton('class="ws-btn" id="wsStore"', 'package', 'page.packs.label'),
		];
		return [
			'<aside class="ws-left" id="wsLeft">',
			`<div class="ws-seg">${kindTab('agent', 'bot', 'ws.tab_agent')}${kindTab('workflow', 'workflow', 'ws.tab_workflow')}</div>`,
			`<div class="ws-filters" id="wsFilters"><div class="cside-proj ws-nhom-bar" id="wsGroup"></div>${searchBtn}${searchBox}</div>`,
			`<div class="ws-list" id="wsList">${loadingHtml('ws.loading_list')}</div>`,
			resizerHtml('left', 'ws.resize_list'),
			`<div class="ws-left-foot">${foot.join('')}</div>`,
			'</aside>',
		].join('');
	}
	// Middle column: the tool bar, the partner's name row, onboarding, the borrowed chat slot
	// and the slot where the note editor opens.
	function middleColumnHtml() {
		var docs = docsButtonLabel();
		var bar = [
			`<button type="button" class="ws-ico" id="wsLeftBtn" title="${escapeHtml(t('ws.toggle_list'))}">${iconHtml('panel-left')}</button>`,
			`<button type="button" class="ws-btn" id="wsFiles" ${tipAttrs(docs)}>${iconHtml('paperclip')} <span class="ws-files-lbl">${escapeHtml(docs)}</span></button>`,
			`<button type="button" class="ws-btn" id="wsNewChat">${escapeHtml(t('sess.new_chat'))}</button>`,
			'<span class="proj-chip-host ws-proj-host" data-proj-only></span>',
			`<button type="button" class="ws-ico lat" id="wsRightBtn" title="${escapeHtml(t('ws.toggle_panel'))}">${iconHtml('panel-left')}</button>`,
		];
		return [
			`<div class="ws-main"><div class="ws-bar">${bar.join('')}</div>`,
			`<div class="ws-idrow"><div class="ws-id" id="wsIdentity">${loadingHtml('ws.loading_chat')}</div><span class="ws-marks-host"></span></div>`,
			'<div class="ws-onboard" id="wsOnboard" hidden></div>',
			'<div class="ws-slot" id="wsSlot"></div>',
			'<div class="ws-edit" id="wsEdit" data-ne-host></div></div>',
		].join('');
	}
	// Right column: close button, resizer, the three tabs and their panes.
	function rightColumnHtml() {
		var tab = function (name, icon, labelKey, withDot) {
			var text = t(labelKey);
			return (
				`<button type="button" class="cside-tab" data-rtab="${name}" ${tipAttrs(text)}>${iconHtml(icon)} ` +
				`<span class="ws-rtab-lbl">${escapeHtml(text)}</span>${withDot ? rightTabDotMarkup(name) : ''}</button>`
			);
		};
		var panes = [
			['cai', 'wsRightSet'],
			['lichsu', 'wsRightHistory'],
			['viec', 'wsRightJobs'],
		].map(function (pane) {
			return `<div class="cside-pane ws-rpane" data-rpane="${pane[0]}" id="${pane[1]}"></div>`;
		});
		return [
			'<aside class="ws-right" id="wsRight">',
			`<button type="button" class="ws-ico ws-panel-close" aria-label="${escapeHtml(t('common.close'))}">${iconHtml('x')}</button>`,
			resizerHtml('right', 'ws.resize_panel'),
			'<div class="cside-tabs ws-rtabs">',
			tab('lichsu', 'history', 'ws.tab_history', true),
			tab('viec', 'list-todo', 'ws.tab_jobs', true),
			tab('cai', 'settings', 'ws.tab_settings', false),
			'</div>',
			panes.join(''),
			'</aside>',
		].join('');
	}
	// Handlers of the static buttons of a freshly built shell.
	function wireShell(root) {
		root.querySelectorAll('[data-loai]').forEach(function (btn) {
			btn.onclick = function () {
				view.loai = btn.dataset.loai;
				view.nhom = '';
				view.hien = PAGE_SIZE;
				saveChoice();
				reloadView();
			};
		});
		wireSearch(root);
		root.querySelectorAll('[data-rtab]').forEach(function (btn) {
			btn.onclick = function () {
				pickRightTab(btn.dataset.rtab);
			};
		});
		var clicks = {
			'.ws-panel-close': function () {
				setRight(false);
			},
			'#wsNew': function () {
				createNew(view.loai);
			},
			'#wsImport': function () {
				if (!window.NaotaStudio) return;
				window.NaotaStudio.importItems(async function () {
					if (!pageShown) return;
					await fetchLists();
					reloadView();
				});
			},
			'#wsFiles': function () {
				var side = window.NaotaChatSide;
				if (!chatUsable || !side) return;
				var member = selectedItem();
				if (view.loai === 'agent' && member && side.moTaiLieu)
					side.moTaiLieu(member.slug, member.name);
				else side.moKhungCuoc();
			},
			'#wsStore': openStore,
			'#wsNewChat': function () {
				var member = selectedItem();
				if (member) openChat(member, true);
			},
		};
		Object.keys(clicks).forEach(function (selector) {
			root.querySelector(selector).onclick = clicks[selector];
		});
		hookHeaderNewChat();
	}
	// The Store dialog for the kind on screen (packs.js loads lazily).
	function openStore() {
		lazyCall('packs', function () {
			var packs = window.NaotaPacks;
			if (packs && packs.moKho) packs.moKho(view.loai, 'workspace', t('page.workspace.label'));
		});
	}
	// Settle the choice, redraw the left column and open the chosen row.
	function reloadView() {
		presetChoice();
		drawLeft();
		return openDefault();
	}
	// Forget everything tied to the previous mount (possibly another brain): pending opens,
	// the main chat to give back, chat ownership, run progress, the lists and the open menu.
	function resetForMount() {
		chatUsable = false;
		openTicket++;
		mountCount++;
		closeMenu();
		mainChatBefore = null;
		view.sessionCuaPhien = {};
		view.tienDo = {};
		view.lanChay = {};
		view.agents = [];
		view.workflows = [];
		listLoaded = false;
	}
	// Build the page from scratch. Also runs in place on a brain switch, so everything
	// left from the previous brain is reset here first.
	function mountPage(root, options) {
		builtBeforeI18n = !!(window.NaotaI18n && window.NaotaI18n.ready && !window.NaotaI18n.ready());
		view.el = root;
		pageShown = true;
		resetForMount();
		root.innerHTML = `<div class="wspage" id="wsPage">${leftColumnHtml()}${middleColumnHtml()}${rightColumnHtml()}</div>`;
		if (options && options.borrow) options.borrow(root.querySelector('#wsSlot'));
		wireShell(root);
		var pageEl = root.querySelector('#wsPage');
		root.querySelector('#wsLeftBtn').onclick = function () {
			pageEl.classList.toggle('left-open');
		};
		root.querySelector('#wsRightBtn').onclick = function () {
			setRight(!rightVisible());
		};
		root.querySelector('#wsRightHistory').addEventListener('click', function (evt) {
			if (!isWide() && evt.target.closest && evt.target.closest('.cside-item')) setRight(false);
		});
		if (isWide() && !rightRemembered()) pageEl.classList.add('right-open');
		followWidth();
		restoreWidths(pageEl);
		wireResizers(pageEl);
		pageEl.addEventListener('click', function (evt) {
			if (evt.target !== pageEl) return;
			pageEl.classList.remove('left-open');
			pageEl.classList.remove('right-open');
		});
		try {
			var storedKind = localStorage.getItem('naota_ws_loai');
			if (storedKind === 'agent' || storedKind === 'workflow') view.loai = storedKind;
			view.chon.agent = localStorage.getItem('naota_ws_agent');
			view.chon.workflow = localStorage.getItem('naota_ws_workflow');
		} catch (err) {}
		try {
			var savedTab = localStorage.getItem('naota_ws_rtab');
			view.tabPhai = RIGHT_TABS.indexOf(savedTab) >= 0 ? savedTab : 'lichsu';
		} catch (err) {
			view.tabPhai = 'lichsu';
		}
		view.tabCua = { agent: view.tabPhai, workflow: 'cai' };
		view.tabPhai = view.tabCua[view.loai] || view.tabPhai;
		pickRightTab(view.tabPhai);
		rememberMainChat();
		var mountNow = mountCount;
		fetchLists()
			.then(function (fresh) {
				if (fresh === false || mountNow !== mountCount) return;
				if (queuedOpen) {
					var request = queuedOpen;
					queuedOpen = null;
					runOpenRequest(request);
				} else {
					reloadView();
				}
			})
			.catch(function () {
				if (mountNow !== mountCount) return;
				if (queuedOpen) {
					queuedOpen.resolve(false);
					queuedOpen = null;
				}
				showError(t('ws.err_list'));
			});
	}
	async function runOpenRequest(request) {
		view.loai = request.kind;
		view.chon[request.kind] = request.slug;
		view.q = '';
		view.nhom = '';
		saveChoice();
		drawLeft();
		var entry = selectedItem();
		if (!entry) {
			request.resolve(false);
			return;
		}
		request.resolve(await openChat(entry, false, request.sid));
	}
	// Open a partner (optionally one exact chat, e.g. from the inbox), navigating here if needed.
	function requestOpen(kind, slug, sessionId) {
		return new Promise(function (resolve) {
			var request = { kind: kind, slug: slug, sid: sessionId || '', resolve: resolve };
			if (pageShown) {
				runOpenRequest(request);
				return;
			}
			if (!window.NaotaNav) {
				resolve(false);
				return;
			}
			if (queuedOpen) queuedOpen.resolve(false);
			queuedOpen = request;
			window.NaotaNav.go('workspace');
		});
	}
	// Open the page on the agent or workflow tab. The kind is stored before navigating,
	// because render() reads it back from storage.
	function requestTab(kind) {
		var wanted = kind === 'workflow' ? 'workflow' : 'agent';
		view.loai = wanted;
		view.nhom = '';
		saveChoice();
		if (pageShown) {
			reloadView();
			return true;
		}
		if (!window.NaotaNav) return false;
		window.NaotaNav.go('workspace');
		return true;
	}
	function saveChoice() {
		try {
			localStorage.setItem('naota_ws_loai', view.loai);
			if (view.chon.agent) localStorage.setItem('naota_ws_agent', view.chon.agent);
			if (view.chon.workflow) localStorage.setItem('naota_ws_workflow', view.chon.workflow);
		} catch (err) {}
	}

	function showSearch(root, open) {
		var searchBox = root.querySelector('#wsSearch'),
			searchBtn = root.querySelector('#wsSearchBtn');
		if (!searchBox || !searchBtn) return;
		searchBox.hidden = !open;
		searchBtn.setAttribute('aria-expanded', open ? 'true' : 'false');
		if (open) searchBox.focus();
		else searchBtn.focus();
	}
	// Collapsible search: an empty box folds on blur; Esc clears the text, redraws, then folds.
	function wireSearch(root) {
		var searchBox = root.querySelector('#wsSearch'),
			searchBtn = root.querySelector('#wsSearchBtn');
		if (!searchBox || !searchBtn) return;
		searchBtn.onclick = function () {
			if (searchBox.hidden) showSearch(root, true);
			else if (!searchBox.value.trim()) showSearch(root, false);
			else searchBox.focus();
		};
		searchBox.oninput = function (evt) {
			view.q = evt.target.value;
			view.hien = PAGE_SIZE;
			drawList();
		};
		searchBox.onblur = function () {
			if (!searchBox.value.trim()) {
				searchBox.hidden = true;
				searchBtn.setAttribute('aria-expanded', 'false');
			}
		};
		searchBox.onkeydown = function (evt) {
			if (evt.key !== 'Escape' && evt.key !== 'Esc') return;
			evt.preventDefault();
			evt.stopPropagation();
			searchBox.value = '';
			view.q = '';
			view.hien = PAGE_SIZE;
			drawList();
			showSearch(root, false);
		};
	}

	// The vault tree is a single borrowed node; give it back whenever the tab changes.
	function returnVaultTree() {
		try {
			if (window.NaotaVaultPanel) window.NaotaVaultPanel.giveBack();
		} catch (err) {}
	}
	// Switch the right column tab. Leaving Jobs destroys it so it stops polling.
	function pickRightTab(tab) {
		var root = view.el;
		if (!root) return;
		view.tabPhai = RIGHT_TABS.indexOf(tab) >= 0 ? tab : 'cai';
		if (view.tabPhai === 'viec' && view.loai !== 'agent') view.tabPhai = 'cai';
		if (view.tabCua) view.tabCua[view.loai] = view.tabPhai;
		if (view.loai !== 'workflow') {
			try {
				localStorage.setItem('naota_ws_rtab', view.tabPhai);
			} catch (err) {}
		}
		root.querySelectorAll('[data-rtab]').forEach(function (btn) {
			btn.classList.toggle('active', btn.dataset.rtab === view.tabPhai);
		});
		root.querySelectorAll('[data-rpane]').forEach(function (pane) {
			pane.classList.toggle('on', pane.dataset.rpane === view.tabPhai);
		});
		var jobsTab = root.querySelector('[data-rtab="viec"]');
		if (jobsTab) jobsTab.hidden = view.loai !== 'agent';
		paintRightTabDots(root);
		returnVaultTree();
		if (view.tabPhai === 'viec') mountJobs(selectedItem());
		else if (jobsPanel) {
			jobsPanel.destroy();
			jobsPanel = null;
		}
	}

	var jobsPanel = null;
	// Mount the Jobs tab (agent-jobs.js) for the chosen assistant.
	function mountJobs(entry) {
		var box = view.el && view.el.querySelector('#wsRightJobs');
		if (jobsPanel) {
			jobsPanel.destroy();
			jobsPanel = null;
		}
		if (!box) return;
		if (!entry || view.loai !== 'agent' || !window.NaotaAgentJobs) {
			box.innerHTML = '';
			return;
		}
		jobsPanel = window.NaotaAgentJobs.mount(box, {
			slug: entry.slug,
			name: entry.name || entry.slug,
			brain: brainKey,
			noAssign: !!entry.system,
			agents: function () {
				return view.agents
					.filter(function (agent) {
						return agent.slug !== entry.slug;
					})
					.map(function (agent) {
						return { slug: agent.slug, name: agent.name || agent.slug };
					});
			},
			openChat: function (sessionId) {
				var member = selectedItem();
				if (member) openChat(member, false, sessionId);
			},
			liveTurn: function () {
				return window.NaotaChatLive ? window.NaotaChatLive.turn() : null;
			},
			openTeam: function (teamId, taskId) {
				lazyCall(['congviec', 'teams'], function () {
					if (window.NaotaTeams && window.NaotaTeams.open) window.NaotaTeams.open(teamId, taskId);
				});
			},
			openWork: function () {
				if (window.NaotaNav && window.NaotaNav.go) window.NaotaNav.go('kanban');
			},
			openWorkflow: function (wfSlug, sessionId) {
				if (wfSlug) requestOpen('workflow', wfSlug, sessionId || '');
			},
		});
	}

	// Groups created with "+ New group" have no members yet, so they only exist in
	// localStorage (per brain and kind) until a row joins them.
	var EMPTY_GROUPS_STORE = 'naota_ws_nhom_trong';
	function emptyGroupsKey() {
		return brainKey() + '|' + view.loai;
	}
	function readEmptyGroups() {
		try {
			var store = JSON.parse(localStorage.getItem(EMPTY_GROUPS_STORE) || '{}') || {};
			return (store[emptyGroupsKey()] || []).slice();
		} catch (err) {
			return [];
		}
	}
	function saveEmptyGroups(list) {
		try {
			var store = JSON.parse(localStorage.getItem(EMPTY_GROUPS_STORE) || '{}') || {};
			store[emptyGroupsKey()] = list;
			localStorage.setItem(EMPTY_GROUPS_STORE, JSON.stringify(store));
		} catch (err) {}
	}
	function groupSizes() {
		var map = {};
		currentList().forEach(function (member) {
			var name = groupOf(member);
			map[name] = (map[name] || 0) + 1;
		});
		return map;
	}
	function groupNames() {
		var sizes = groupSizes(),
			list = Object.keys(sizes).filter(function (name) {
				return name !== DEFAULT_GROUP;
			});
		readEmptyGroups().forEach(function (name) {
			if (name && name !== DEFAULT_GROUP && list.indexOf(name) < 0) list.push(name);
		});
		return list.sort(function (left, right) {
			return left.localeCompare(right, 'vi');
		});
	}
	function groupLabel(name) {
		return !name ? t('ws.all_groups') : name === DEFAULT_GROUP ? t('ws.group_none') : name;
	}
	// Set the list filter. On the agent tab a tag name is turned into its key.
	function setFilter(name) {
		view.nhom = name || '';
		if (view.loai === 'agent' && view.nhom && !isPseudoFilter(view.nhom))
			view.nhom = resolveTagKey(currentList(), view.nhom);
		view.hien = PAGE_SIZE;
		view.tagNote = null;
		drawLeft();
	}
	function askNewGroup() {
		var typed = window.prompt(t('ws.group_ask'), '');
		if (typed == null) return;
		typed = String(typed).trim();
		if (!typed) return;
		if (typed !== DEFAULT_GROUP && !groupSizes()[typed]) {
			var list = readEmptyGroups();
			if (list.indexOf(typed) < 0) {
				list.push(typed);
				saveEmptyGroups(list);
			}
		}
		setFilter(typed);
	}
	// Deleting a group moves its rows to the default group; no row is deleted.
	async function deleteGroup(name) {
		var rows = currentList().filter(function (member) {
			return groupOf(member) === name;
		});
		if (rows.length && !window.confirm(t('ws.group_delete_ask', { ten: name, n: rows.length })))
			return;
		await moveRows(rows, '');
		saveEmptyGroups(
			readEmptyGroups().filter(function (other) {
				return other !== name;
			}),
		);
		var folded = view.thu[foldedKey()] || [];
		if (folded.indexOf(name) >= 0) {
			folded.splice(folded.indexOf(name), 1);
			saveFolded();
		}
		if (view.nhom === name) view.nhom = '';
		await refreshAfterChange();
	}
	function openGroupPicker(anchor) {
		var chatSide = window.NaotaChatSide;
		if (!chatSide || !chatSide.menu) return;
		var sizes = groupSizes();
		var entries = [
			{
				label: t('ws.all_groups'),
				icon: 'layers',
				on: !view.nhom,
				run: function () {
					setFilter('');
				},
			},
			{
				label: t('ws.group_none'),
				icon: 'circle',
				right: String(sizes[DEFAULT_GROUP] || 0),
				on: view.nhom === DEFAULT_GROUP,
				run: function () {
					setFilter(DEFAULT_GROUP);
				},
			},
		];
		var list = groupNames();
		if (list.length) entries.push({ sep: true });
		list.forEach(function (name) {
			entries.push({
				label: name,
				icon: 'folder',
				right: String(sizes[name] || 0),
				on: view.nhom === name,
				run: function () {
					setFilter(name);
				},
				acts: [
					{
						icon: 'ellipsis-vertical',
						title: t('ws.group_acts'),
						run: function () {
							openGroupActions(anchor, name);
						},
					},
				],
			});
		});
		entries.push({ sep: true });
		entries.push({
			label: t('ws.group_new_row'),
			run: function () {
				askNewGroup();
			},
		});
		chatSide.menu(anchor, entries);
	}
	function openGroupActions(anchor, name) {
		var chatSide = window.NaotaChatSide;
		if (!chatSide || !chatSide.menu) return;
		chatSide.menu(anchor, [
			{
				label: name,
				icon: 'folder',
				wrap: true,
				run: function () {
					setFilter(name);
				},
			},
			{ sep: true },
			{
				label: t('ws.group_only'),
				icon: 'folder-open',
				run: function () {
					setFilter(name);
				},
			},
			{
				label: t('ws.group_rename'),
				icon: 'pencil',
				run: function () {
					renameGroup(name);
				},
			},
			{
				label: t('ws.group_delete'),
				icon: 'trash-2',
				run: function () {
					deleteGroup(name);
				},
			},
		]);
	}
	// Filter bar: the tag bar for agents, the group bar for workflows.
	function drawFilterBar(root) {
		var barEl = root.querySelector('#wsGroup');
		if (!barEl) return;
		if (view.loai === 'agent') {
			drawTagBar(barEl);
			return;
		}
		var barIcon = !view.nhom ? 'layers' : view.nhom === DEFAULT_GROUP ? 'circle' : 'folder';
		var clearBtn = view.nhom
			? `<button type="button" class="cs-proj-x" title="${escapeHtml(t('ws.group_clear_title'))}">${iconHtml('x')}</button>`
			: '';
		barEl.innerHTML =
			`<button type="button" class="cs-proj-cur" title="${escapeHtml(t('ws.group_pick_title'))}">` +
			`<span class="cs-proj-name">${iconHtml(barIcon)} ${escapeHtml(groupLabel(view.nhom))}</span>` +
			`<span class="cs-proj-caret">${iconHtml('chevron-down')}</span></button>${clearBtn}` +
			`<button type="button" class="cs-proj-add" title="${escapeHtml(t('ws.group_add_title'))}">${iconHtml('folder-plus')}</button>`;
		bindBarButtons(barEl, {
			'.cs-proj-cur': function (evt) {
				openGroupPicker(evt.currentTarget);
			},
			'.cs-proj-x': function () {
				setFilter('');
			},
			'.cs-proj-add': function () {
				askNewGroup();
			},
		});
	}
	// title and aria-label carrying the same text.
	function tipAttrs(text) {
		var safe = escapeHtml(text);
		return `title="${safe}" aria-label="${safe}"`;
	}
	// Attach click handlers to whichever of the given buttons exist inside `host`.
	function bindBarButtons(host, handlers) {
		Object.keys(handlers).forEach(function (selector) {
			var target = host.querySelector(selector);
			if (target) target.onclick = handlers[selector];
		});
	}

	// Display name of a tag filter key, taken from the host's data.
	function tagLabel(filterKey) {
		if (!filterKey) return t('ws.tag_all');
		if (filterKey === UNTAGGED) return t('ws.tag_none');
		if (filterKey === AUTO_ON) return t('ws.tag_auto');
		var found = countTags(currentList()).tags.find(function (tag) {
			return tag.key === filterKey;
		});
		return found ? found.ten : filterKey;
	}
	function drawTagBar(barEl) {
		var barIcon = 'tag';
		if (!view.nhom) barIcon = 'layers';
		else if (view.nhom === UNTAGGED) barIcon = 'circle';
		else if (view.nhom === AUTO_ON) barIcon = 'zap';
		var note = view.tagNote;
		var noteHtml = note
			? `<div class="ws-tag-note${note.loi ? ' loi' : ''}" role="status">${escapeHtml(note.msg)}` +
				`<button type="button" class="ws-tag-note-x" title="${escapeHtml(t('common.close'))}">${iconHtml('x')}</button></div>`
			: '';
		var bar = window.NaotaTagPicker.barHtml({
			label: tagLabel(view.nhom),
			icon: barIcon,
			canClear: !!view.nhom,
			pickTitle: t('ws.tag_pick_title'),
			clearTitle: t('ws.tag_clear_title'),
		});
		barEl.innerHTML = bar + noteHtml + packConfirmMarkup();
		bindBarButtons(barEl, {
			'.cs-proj-cur': function (evt) {
				openTagPicker(evt.currentTarget);
			},
			'.cs-proj-x': function () {
				setFilter('');
			},
			'.ws-tag-note-x': function () {
				view.tagNote = null;
				drawTagBar(barEl);
			},
		});
		barEl.querySelectorAll('[data-pack-confirm]').forEach(function (btn) {
			btn.onclick = function () {
				confirmPack(btn.getAttribute('data-pack-confirm'), barEl);
			};
		});
	}
	function packConfirmMarkup() {
		var autoApi = window.NaotaResonanceAgent;
		if (!autoApi || !autoApi.packConfirmHtml) return '';
		var entries = Object.keys(view.rs || {}).map(function (slug) {
			return view.rs[slug];
		});
		return autoApi.packConfirmHtml(autoApi.missingByPack(entries), view.packSaving);
	}
	// Answer "same assistant" for a whole Store pack in one click.
	function confirmPack(packId, barEl) {
		var autoApi = window.NaotaResonanceAgent;
		if (!autoApi || !autoApi.confirmPack || !packId || view.packSaving[packId]) return false;
		view.packSaving[packId] = true;
		drawTagBar(barEl);
		autoApi.confirmPack(packId).then(function (outcome) {
			delete view.packSaving[packId];
			view.tagNote =
				outcome && outcome.ok
					? null
					: {
							loi: true,
							msg: t('resonance.pack_confirm_failed', { error: (outcome && outcome.error) || '' }),
						};
			if (pageShown && view.el) drawFilterBar(view.el);
		});
		return true;
	}
	function openTagPicker(anchor) {
		var chatSide = window.NaotaChatSide;
		if (!chatSide || !chatSide.menu) return;
		var sizes = countTags(currentList());
		var entries = [
			{
				label: t('ws.tag_all'),
				icon: 'layers',
				right: String(currentList().length),
				on: !view.nhom,
				run: function () {
					setFilter('');
				},
			},
			{
				label: t('ws.tag_none'),
				icon: 'circle',
				right: String(sizes.khong),
				on: view.nhom === UNTAGGED,
				run: function () {
					setFilter(UNTAGGED);
				},
			},
		];
		if (window.NaotaResonanceAgent) {
			var autoCount = currentList().filter(function (member) {
				return autoIsOn(view.rs, member.slug);
			}).length;
			entries.push({
				label: t('ws.tag_auto'),
				icon: 'zap',
				right: String(autoCount),
				on: view.nhom === AUTO_ON,
				run: function () {
					setFilter(AUTO_ON);
				},
			});
		}
		if (sizes.tags.length) entries.push({ sep: true });
		sizes.tags.forEach(function (tag) {
			entries.push({
				label: tag.ten,
				icon: 'tag',
				right: String(tag.n),
				on: view.nhom === tag.key,
				run: function () {
					setFilter(tag.key);
				},
				acts: [
					{
						icon: 'ellipsis-vertical',
						title: t('ws.tag_acts'),
						run: function () {
							openTagActions(anchor, tag);
						},
					},
				],
			});
		});
		if (sizes.tags.length > 1 && window.NaotaReorder) {
			entries.push({ sep: true });
			entries.push({
				label: t('reorder.menu_tags'),
				icon: 'arrow-up-down',
				run: function () {
					var reorder = window.NaotaReorder;
					reorder.open({
						title: t('reorder.title_tags'),
						items: sizes.tags.map(function (tag) {
							return { id: tag.key, label: tag.ten, icon: 'tag' };
						}),
						save: function (keys) {
							return reorder.saveTags('tags_agents', keys);
						},
					});
				},
			});
		}
		chatSide.menu(anchor, entries);
	}
	function openTagActions(anchor, tag) {
		var chatSide = window.NaotaChatSide;
		if (!chatSide || !chatSide.menu) return;
		chatSide.menu(anchor, [
			{
				label: tag.ten,
				icon: 'tag',
				wrap: true,
				run: function () {
					setFilter(tag.key);
				},
			},
			{ sep: true },
			{
				label: t('ws.tag_only'),
				icon: 'filter',
				run: function () {
					setFilter(tag.key);
				},
			},
			{
				label: t('ws.tag_rename'),
				icon: 'pencil',
				run: function () {
					renameTag(tag);
				},
			},
			{
				label: t('ws.tag_delete'),
				icon: 'trash-2',
				run: function () {
					deleteTag(tag);
				},
			},
		]);
	}
	// Note under the bar after a bulk tag change: merged, partly failed, or failed.
	function noteTagResult(res, tagName) {
		if (res && res.ok) {
			view.tagNote = res.merged ? { msg: t('ws.tag_merged', { ten: tagName }), loi: false } : null;
			return;
		}
		var failed = (res && res.failed) || [];
		view.tagNote = {
			loi: true,
			msg: failed.length
				? t('ws.tag_partial', {
						n: failed.length,
						ds: failed
							.map(function (fail) {
								return fail.slug;
							})
							.join(', '),
					})
				: (res && res.error) || t('ws.err_meta'),
		};
	}
	async function renameTag(tag) {
		var newName = window.prompt(t('ws.tag_rename_ask', { ten: tag.ten }), tag.ten);
		if (newName == null) return;
		newName = String(newName).trim();
		if (!newName || newName === tag.ten) return;
		var res;
		try {
			res = await getJson('/agents/tags/rename', {
				method: 'POST',
				body: formOf({ brain: brainKey(), from_tag: tag.ten, to_tag: newName }),
			});
		} catch (err) {
			res = { ok: false, error: String((err && err.message) || err) };
		}
		if (view.nhom === tag.key && res && res.ok)
			view.nhom = res.tag_key || fallbackTagKey(res.tag || newName);
		await fetchLists();
		if (!pageShown) return;
		noteTagResult(res, (res && res.tag) || newName);
		drawLeft();
		drawHeader(selectedItem());
	}
	async function deleteTag(tag) {
		var tagged = currentList().filter(function (member) {
			return hasTagKey(member, tag.key);
		}).length;
		if (tagged && !window.confirm(t('ws.tag_delete_ask', { ten: tag.ten, n: tagged }))) return;
		var res;
		try {
			res = await getJson('/agents/tags/delete', {
				method: 'POST',
				body: formOf({ brain: brainKey(), tag: tag.ten }),
			});
		} catch (err) {
			res = { ok: false, error: String((err && err.message) || err) };
		}
		if (view.nhom === tag.key && res && res.ok) view.nhom = '';
		await fetchLists();
		if (!pageShown) return;
		noteTagResult(res, tag.ten);
		drawLeft();
		drawHeader(selectedItem());
	}

	var headerHooked = false;
	// On phones the header + only clicks a hidden reset button; while this page is shown it
	// starts a new chat with the chosen partner instead. Bound once, in the capture phase.
	function hookHeaderNewChat() {
		if (headerHooked || typeof document === 'undefined') return;
		headerHooked = true;
		document.addEventListener(
			'click',
			function (evt) {
				if (!pageShown || !view.el || !view.el.isConnected) return;
				var plusBtn = evt.target && evt.target.closest ? evt.target.closest('#newChatBtn') : null;
				if (!plusBtn) return;
				var ownBtn = view.el.querySelector('#wsNewChat');
				if (!ownBtn) return;
				evt.preventDefault();
				evt.stopPropagation();
				if (chatUsable && selectedItem()) ownBtn.click();
			},
			true,
		);
	}

	function docsButtonLabel() {
		return t(view.loai === 'agent' ? 'ws.docs_learned' : 'ws.files_links');
	}

	// Redraw the left column: tabs, file button label, filter bar and the list.
	function drawLeft() {
		var root = view.el;
		if (!root) return;
		root.querySelectorAll('[data-loai]').forEach(function (btn) {
			btn.classList.toggle('on', btn.dataset.loai === view.loai);
		});
		paintTabDots(root);
		var labelEl = root.querySelector('.ws-files-lbl');
		if (labelEl) labelEl.textContent = docsButtonLabel();
		var filesBtn = root.querySelector('#wsFiles');
		if (filesBtn) {
			filesBtn.title = docsButtonLabel();
			filesBtn.setAttribute('aria-label', docsButtonLabel());
		}
		if (view.loai === 'agent') {
			if (view.nhom && !isPseudoFilter(view.nhom)) {
				var filterKey = resolveTagKey(currentList(), view.nhom);
				view.nhom = currentList().some(function (member) {
					return hasTagKey(member, filterKey);
				})
					? filterKey
					: '';
			}
		} else {
			var sizes = groupSizes();
			var emptyGroups = readEmptyGroups(),
				stillEmpty = emptyGroups.filter(function (name) {
					return !sizes[name];
				});
			if (stillEmpty.length !== emptyGroups.length) saveEmptyGroups(stillEmpty);
			if (view.nhom && !sizes[view.nhom] && stillEmpty.indexOf(view.nhom) < 0) view.nhom = '';
		}
		drawFilterBar(root);
		root.querySelector('#wsNew').innerHTML =
			iconHtml('plus') +
			' ' +
			escapeHtml(view.loai === 'agent' ? t('ws.new_agent') : t('ws.new_workflow'));
		root.querySelector('#wsImport').innerHTML =
			iconHtml('upload-cloud') +
			' ' +
			escapeHtml(t(view.loai === 'agent' ? 'ws.upload_agent' : 'ws.upload_workflow'));
		drawList();
	}
	// A workflow runs while any of its sessions has a progress state of "dang".
	function isRunning(slug) {
		return Object.keys(view.tienDo).some(function (sessionId) {
			return (
				view.sessionCuaPhien[sessionId] === slug &&
				view.tienDo[sessionId] &&
				view.tienDo[sessionId].trang_thai === 'dang'
			);
		});
	}
	// Draw the left list in blocks, one page at a time. Identical HTML is not drawn again,
	// which keeps scroll, hover and focus and skips the costly chip fitting.
	function drawList() {
		var root = view.el;
		if (!root) return;
		var byTag = view.loai === 'agent';
		var list = filterItems(currentList(), view.q, view.nhom, byTag, view.rs),
			chosenSlug = view.chon[view.loai];
		var box = root.querySelector('#wsList');
		paintFilterDot(root);
		paintRightTabDots(root);
		var emptyGroups = view.q || view.nhom || byTag ? [] : readEmptyGroups();
		if (!listLoaded && !list.length) {
			hideTip();
			box.__wsHtml = null;
			box.innerHTML = loadingHtml('ws.loading_list');
			return;
		}
		if (!list.length && !emptyGroups.length) {
			var emptyPicked =
				!byTag && !!(view.nhom && !view.q && readEmptyGroups().indexOf(view.nhom) >= 0);
			hideTip();
			box.__wsHtml = null;
			box.innerHTML =
				'<div class="ws-empty">' +
				escapeHtml(t(emptyPicked ? 'ws.group_empty_hint' : 'ws.empty')) +
				'</div>';
			return;
		}
		if (view.hien < PAGE_SIZE) view.hien = PAGE_SIZE;
		var html = '',
			drawn = 0,
			total = 0;
		var needsYou =
			byTag && view.jc
				? function (member) {
						var jobs = view.jc[member.slug];
						return !!(jobs && jobs.needs_you);
					}
				: null;
		var isUnread = function (member) {
			return unreadCount(member.slug) > 0;
		};
		buildBlocks(
			list,
			byTag ? view.nhom || '*' : view.nhom,
			emptyGroups,
			needsYou,
			isUnread,
		).forEach(function (block) {
			var folded = block.theoNhom && isFolded(block.nhom);
			html += blockHeading(block, folded);
			if (folded) return;
			total += block.items.length;
			block.items.forEach(function (member) {
				if (drawn < view.hien) {
					html += rowHtml(member, chosenSlug);
					drawn++;
				}
			});
		});
		if (total > view.hien) {
			var nextPage = Math.min(PAGE_SIZE, total - view.hien);
			html += `<button type="button" class="ws-more" id="wsMore">${escapeHtml(t('sess.more', { so: nextPage }))}</button>`;
		}
		if (box.__wsHtml === html) return;
		hideTip();
		box.innerHTML = html;
		box.__wsHtml = html;
		var moreBtn = box.querySelector('#wsMore');
		if (moreBtn)
			moreBtn.onclick = function () {
				var scrollAt = box.scrollTop;
				view.hien += PAGE_SIZE;
				drawList();
				var listEl = view.el && view.el.querySelector('#wsList');
				if (listEl) listEl.scrollTop = scrollAt;
			};
		wireList(box);
		if (byTag) watchChips(box);
	}
	// Heading above a block of rows; Naota Core's block has none (its row carries the badge).
	function blockHeading(block, folded) {
		var plain = function (cls, key) {
			return `<div class="${cls}">${escapeHtml(t(key))}</div>`;
		};
		if (block.he) return '';
		if (block.can) return plain('ws-glabel ws-glabel-need', 'ws.grp_needs');
		if (block.ghim) return plain('ws-glabel', 'ws.grp_pinned');
		if (block.unread) return plain('ws-glabel', 'sess.unread');
		if (block.theoNhom) return groupHeadHtml(block.nhom, block.items.length, folded);
		return block.tieuDe ? plain('ws-glabel', 'ws.grp_rest') : '';
	}
	// Heading row of one group: a fold toggle (name and size) and a separate "..." button.
	function groupHeadHtml(name, count, folded) {
		var safe = escapeHtml(name);
		var toggle =
			`<button type="button" class="ws-grp-tog" aria-expanded="${folded ? 'false' : 'true'}" ` +
			`title="${escapeHtml(t('ws.group_toggle'))}">${iconHtml('chevron-down')}` +
			`<span class="ws-grp-name">${safe}</span><span class="ws-grp-n">${count}</span></button>`;
		var manage =
			`<button type="button" class="ws-grp-more" data-gmore="${safe}" ` +
			`${tipAttrs(t('ws.group_manage'))}>${iconHtml('ellipsis-vertical')}</button>`;
		return `<div class="ws-glabel ws-grp${folded ? ' thu' : ''}" data-nhom="${safe}">${toggle}${manage}</div>`;
	}
	var MAX_CHIPS = 3;
	// Tag chips of a row: at most `max` (default MAX_CHIPS), the rest folded into "+n".
	function tagChipsHtml(member, max) {
		var tags = tagNames(member);
		if (!tags.length) return '';
		var limit = max > 0 ? max : MAX_CHIPS;
		var chips = tags.slice(0, limit).map(function (name) {
			var safe = escapeHtml(name);
			return `<span class="ws-tag" title="${safe}">${safe}</span>`;
		});
		var extra = tags.length - chips.length;
		if (extra > 0) {
			var hiddenNames = escapeHtml(tags.slice(limit).join(', '));
			chips.push(
				`<span class="ws-tag ws-tag-more" title="${hiddenNames}">${escapeHtml(t('ws.tag_more', { n: extra }))}</span>`,
			);
		}
		return `<span class="ws-tags" aria-label="${escapeHtml(t('ws.tags_aria'))}">${chips.join('')}</span>`;
	}
	var CARD_CHIPS = 2;
	var BADGE_MIN_PX = 44;
	function cardLineInner(member, isCore, max) {
		return (
			(isCore ? '<span class="ws-sys">' + escapeHtml(t('ws.system_badge')) + '</span>' : '') +
			tagChipsHtml(member, max)
		);
	}
	function cardLineHtml(member, isCore) {
		var chips = cardLineInner(member, isCore, CARD_CHIPS);
		return chips ? '<span class="ws-item-sub">' + chips + '</span>' : '';
	}
	// Keep as many whole chips as fit before the time/Auto corner; the first chip may be cut.
	function fitChips(box) {
		if (!box || !box.querySelectorAll) return;
		view.tagFitW = box.clientWidth;
		box.querySelectorAll('.ws-item-sub').forEach(function (line) {
			var card = line.closest ? line.closest('.ws-item-wrap') : null;
			var pickBtn = card && card.querySelector('[data-slug]'),
				corner = card && card.querySelector('.ws-item-end');
			var member =
				pickBtn &&
				currentList().find(function (candidate) {
					return candidate.slug === pickBtn.dataset.slug;
				});
			var tags = member ? tagNames(member) : [];
			var isCore = !!card && card.classList.contains('he');
			if ((!tags.length && !isCore) || !corner || !line.getBoundingClientRect) return;
			var space = Math.floor(
				corner.getBoundingClientRect().left - line.getBoundingClientRect().left - 8,
			);
			if (!(space > 0) || !line.clientWidth) return;
			line.style.paddingRight = '0';
			line.style.maxWidth = space + 'px';
			if (!tags.length) {
				line.style.visibility = space < BADGE_MIN_PX ? 'hidden' : '';
				return;
			}
			line.classList.add('measure');
			for (var chips = Math.min(tags.length, MAX_CHIPS); chips >= 1; chips--) {
				line.innerHTML = cardLineInner(member, isCore, chips);
				var chipsEl = line.querySelector('.ws-tags');
				if (chips === 1 || !chipsEl || chipsEl.scrollWidth <= chipsEl.clientWidth + 1) break;
			}
			line.classList.remove('measure');
		});
	}
	// Refit chips when the column really changes width.
	function watchChips(box) {
		fitChips(box);
		if (typeof ResizeObserver === 'undefined' || view.tagRoHost === box) return;
		if (view.tagRo) view.tagRo.disconnect();
		view.tagRoHost = box;
		view.tagRo = new ResizeObserver(function () {
			var width = box.clientWidth;
			if (typeof width === 'number' && width > 0 && width === view.tagFitW) return;
			fitChips(box);
		});
		view.tagRo.observe(box);
	}
	// Short time of the last chat: clock today, "yesterday", else day/month (year if different).
	function shortTime(stamp, now) {
		stamp = Number(stamp) || 0;
		if (!stamp) return '';
		var when = new Date(stamp * 1000),
			today = now ? new Date(now) : new Date();
		var pad = function (value) {
			return (value < 10 ? '0' : '') + value;
		};
		var sameDay = function (left, right) {
			return (
				left.getFullYear() === right.getFullYear() &&
				left.getMonth() === right.getMonth() &&
				left.getDate() === right.getDate()
			);
		};
		if (sameDay(when, today)) return pad(when.getHours()) + ':' + pad(when.getMinutes());
		var yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
		if (sameDay(when, yesterday)) return t('ws.yesterday');
		return (
			pad(when.getDate()) +
			'/' +
			pad(when.getMonth() + 1) +
			(when.getFullYear() !== today.getFullYear() ? '/' + when.getFullYear() : '')
		);
	}
	function timeHtml(stamp) {
		var short = shortTime(stamp);
		if (!short) return '';
		var fullStamp = '';
		try {
			fullStamp = new Date(Number(stamp) * 1000).toLocaleString();
		} catch (err) {}
		var tip = escapeHtml(t('ws.last_chat', { when: fullStamp }));
		return `<span class="ws-item-time" title="${tip}">${escapeHtml(short)}</span>`;
	}
	// Markup of one list row. The select button, the corner cluster and the "..." button
	// are siblings, never nested buttons.
	function rowHtml(member, chosenSlug) {
		var isAgent = view.loai === 'agent';
		var running = !isAgent && isRunning(member.slug);
		var isCore = isAgent && !!member.system;
		var tags = isAgent ? tagNames(member) : [];
		var jobs = isAgent && view.jc ? window.NaotaAgentJobs : null;
		var jobBadge = jobs && jobs.badgeHtml ? jobs.badgeHtml(view.jc[member.slug]) : '';
		var jobState = jobs && jobs.statusOf ? jobs.statusOf(view.jc[member.slug]) : '';
		var unread = unreadCount(member.slug, isAgent ? 'agent' : 'workflow');
		var about = isAgent ? aboutHtml(member, tags) : '';
		var classes = ['ws-item-wrap'];
		if (member.pinned) classes.push('ghim');
		if (isCore) classes.push('he');
		if (jobBadge) classes.push('co-tt');
		if (unread) classes.push('has-unread');
		if (isAgent) classes.push('has-end');
		if (about) classes.push('has-info');
		var stateAttr = jobState ? ` data-st="${jobState}"` : '';
		return (
			`<div class="${classes.join(' ')}"${stateAttr}>` +
			rowPickButton(member, chosenSlug, {
				isAgent: isAgent,
				isCore: isCore,
				tags: tags,
				running: running,
				badge: jobBadge,
			}) +
			(isAgent ? rowCorner(member, isCore) : '') +
			(isCore ? '' : rowMoreButton(member)) +
			about +
			'</div>'
		);
	}
	// The big select button of a row: avatar or workflow icon with the unread pill, then the texts.
	function rowPickButton(member, chosenSlug, info) {
		var chosen = member.slug === chosenSlug;
		var tooltip = '';
		if (info.isAgent) {
			var lines = [member.name, member.role || ''];
			if (info.tags.length) lines.push(t('ws.tags_aria') + ': ' + info.tags.join(', '));
			tooltip = lines.filter(Boolean).join('\n');
		}
		var picture;
		if (info.isAgent) picture = avatarHtml(member, 40) + unreadPillHtml(member, 'agent');
		else {
			var flowIcon = info.running
				? iconHtml('loader', { cls: 'ic-spin', title: t('ws.running') })
				: iconHtml('workflow');
			picture = flowIcon + unreadPillHtml(member, 'workflow');
		}
		var subLine = '';
		if (!info.isAgent) {
			subLine =
				(member.group || 'Chung') + ' · ' + stepsOf(member).length + ' ' + t('studio.steps');
			if (info.running) subLine += ' · ' + t('ws.running');
		}
		var texts =
			`<span class="ws-item-top"><strong>${escapeHtml(member.name)}</strong></span>` +
			(info.isAgent ? cardLineHtml(member, info.isCore) : '') +
			(subLine ? `<small>${escapeHtml(subLine)}</small>` : '') +
			(info.badge ? `<span class="ws-item-tt">${info.badge}</span>` : '');
		return (
			`<button type="button" class="ws-item${chosen ? ' on' : ''}" aria-pressed="${chosen}" ` +
			`data-slug="${escapeHtml(member.slug)}"${tooltip ? ` title="${escapeHtml(tooltip)}"` : ''}>` +
			`<span class="ws-item-ic">${picture}</span><span class="ws-item-text">${texts}</span></button>`
		);
	}
	// Bottom right corner of an assistant card: last chat time, mute mark and the Auto switch
	// (always on and locked for Naota Core).
	function rowCorner(member, isCore) {
		var autoApi = window.NaotaResonanceAgent;
		var toggle = autoApi
			? autoApi.rowToggleHtml(isCore ? coreAutoEntry(member) : view.rs[member.slug], {
					saving: !isCore && !!view.rsSaving[member.slug],
					locked: isCore,
				})
			: '';
		return `<div class="ws-item-end">${timeHtml(member.last_chat_at)}${muteMarkHtml(member)}${toggle}</div>`;
	}
	function rowMoreButton(member) {
		return (
			`<button type="button" class="ws-item-more" data-more="${escapeHtml(member.slug)}" ` +
			`${tipAttrs(t('ws.manage'))}>${iconHtml('ellipsis-vertical')}</button>`
		);
	}
	// The (i) popup of an assistant card: name, role and tags.
	function aboutHtml(member, tags) {
		var infoTip = typeof window !== 'undefined' && window.NaotaInfo;
		var role = String(member.role || '').trim();
		if (!infoTip || (!role && !tags.length)) return '';
		var title = member.name || member.slug;
		var body = `<p class="ws-info-name"><strong>${escapeHtml(title)}</strong></p>`;
		if (role) body += `<p class="ws-info-role">${escapeHtml(role)}</p>`;
		if (tags.length)
			body += `<p class="ws-info-tags">${escapeHtml(t('ws.tags_aria'))}: ${escapeHtml(tags.join(', '))}</p>`;
		return `<span class="ws-item-info">${infoTip.btn(t('ws.about_agent', { ten: title }))}${infoTip.body(body)}</span>`;
	}
	// Wire the freshly drawn rows (handlers die with the old nodes).
	function wireList(box) {
		box.querySelectorAll('[data-slug]').forEach(function (btn) {
			btn.addEventListener('mouseenter', function () {
				showTip(btn);
				var member = currentList().find(function (candidate) {
					return candidate.slug === btn.dataset.slug;
				});
				var sessionId = member && lastChatBy[lastChatKey(member)];
				try {
					if (sessionId && window.NaotaSessions && window.NaotaSessions.prefetch)
						window.NaotaSessions.prefetch(sessionId);
				} catch (err) {}
			});
			btn.addEventListener('mouseleave', hideTip);
			btn.addEventListener('focus', function () {
				showTip(btn);
			});
			btn.addEventListener('blur', hideTip);
			btn.onclick = function () {
				view.chon[view.loai] = btn.dataset.slug;
				saveChoice();
				drawList();
				openChat(selectedItem(), false);
				if (isDrawerWidth()) view.el.querySelector('#wsPage').classList.remove('left-open');
			};
		});
		box.querySelectorAll('[data-more]').forEach(function (btn) {
			btn.onclick = function (evt) {
				evt.stopPropagation();
				var member = currentList().find(function (candidate) {
					return candidate.slug === btn.dataset.more;
				});
				if (member) openItemMenu(member, btn);
			};
		});
		box.querySelectorAll('.ws-grp-tog').forEach(function (btn) {
			btn.onclick = function () {
				var scrollAt = box.scrollTop;
				toggleFolded(btn.parentNode.dataset.nhom);
				drawList();
				var listEl = view.el && view.el.querySelector('#wsList');
				if (listEl) listEl.scrollTop = scrollAt;
			};
		});
		box.querySelectorAll('[data-gmore]').forEach(function (btn) {
			btn.onclick = function (evt) {
				evt.stopPropagation();
				openGroupMenu(btn.dataset.gmore, btn);
			};
		});
		box.querySelectorAll('.ws-rs-toggle').forEach(function (toggleBox) {
			toggleBox.onclick = function (evt) {
				evt.stopPropagation();
			};
			toggleBox.onchange = function () {
				var wantOn = toggleBox.checked;
				toggleBox.checked = !wantOn;
				flipAuto(toggleBox.dataset.rs, wantOn);
			};
		});
		box.querySelectorAll('.ws-rs-confirm').forEach(function (btn) {
			btn.onclick = function (evt) {
				evt.stopPropagation();
				view.chon[view.loai] = btn.dataset.rsOpen;
				saveChoice();
				drawList();
				openChat(selectedItem(), false);
				pickRightTab('cai');
				setRight(true, true);
			};
		});
	}

	// Item menus are fixed to <body> so the scrolling list never clips them.
	function closeMenu() {
		if (!view.menu) return;
		try {
			view.menu.remove();
		} catch (err) {}
		view.menu = null;
		document.removeEventListener('click', closeMenuOutside, true);
		document.removeEventListener('keydown', closeMenuOnEsc, true);
		window.removeEventListener('resize', closeMenu);
		window.removeEventListener('scroll', closeMenu, true);
	}
	function closeMenuOutside(evt) {
		if (view.menu && !view.menu.contains(evt.target)) closeMenu();
	}
	function closeMenuOnEsc(evt) {
		if (evt.key === 'Escape') {
			evt.stopPropagation();
			closeMenu();
		}
	}

	function openItemMenu(entry, anchor) {
		openMenuShell(anchor, function (menuEl) {
			drawMainMenu(entry, menuEl);
		});
	}
	function openGroupMenu(name, anchor) {
		openMenuShell(anchor, function (menuEl) {
			var size = currentList().filter(function (member) {
				return groupOf(member) === name;
			}).length;
			menuEl.innerHTML =
				`<div class="ws-menu-head">${escapeHtml(name)} · ${size}</div>` +
				menuButton('folder-open', t('ws.group_only'), 'chi') +
				menuButton('pencil', t('ws.group_rename'), 'ten') +
				menuButton('trash-2', t('ws.group_delete'), 'xoa');
			bindMenuActions(menuEl, {
				'chi': function () {
					setFilter(name);
				},
				'ten': function () {
					renameGroup(name);
				},
				'xoa': function () {
					deleteGroup(name);
				},
			});
		});
	}
	// Each data-act button closes the menu first, then runs its action.
	function bindMenuActions(menuEl, actions) {
		Object.keys(actions).forEach(function (act) {
			var btn = menuEl.querySelector(`[data-act="${act}"]`);
			if (!btn) return;
			btn.onclick = function () {
				closeMenu();
				actions[act]();
			};
		});
	}
	// Set `group` on every row of a list through /capability/meta; stops at the first failure.
	async function moveRows(rows, group) {
		for (var idx = 0; idx < rows.length; idx++) {
			var payload = { kind: view.loai, slug: rows[idx].slug, brain: brainKey(), group: group };
			var res = await getJson('/capability/meta', { method: 'POST', body: formOf(payload) });
			if (res && res.ok) continue;
			showError((res && res.error) || t('ws.err_meta'));
			return false;
		}
		return true;
	}
	// Reload the lists, then redraw the left column and the header if the page is still up.
	async function refreshAfterChange() {
		await fetchLists();
		if (!pageShown) return false;
		drawLeft();
		drawHeader(selectedItem());
		return true;
	}
	async function renameGroup(name) {
		var newName = window.prompt(t('ws.group_rename_ask', { ten: name }), name);
		if (newName == null) return;
		newName = String(newName).trim();
		if (!newName || newName === name) return;
		await moveRows(
			currentList().filter(function (member) {
				return groupOf(member) === name;
			}),
			newName,
		);
		var folded = view.thu[foldedKey()] || [];
		if (folded.indexOf(name) >= 0) {
			folded[folded.indexOf(name)] = newName;
			saveFolded();
		}
		var empties = readEmptyGroups();
		if (empties.indexOf(name) >= 0) {
			empties[empties.indexOf(name)] = newName;
			saveEmptyGroups(empties);
		}
		if (view.nhom === name) view.nhom = newName;
		await refreshAfterChange();
	}
	// Create an empty menu, fill it, place it, and listen for outside clicks a tick later.
	function openMenuShell(anchor, fill) {
		closeMenu();
		var menuEl = document.createElement('div');
		menuEl.className = 'ws-menu';
		menuEl.setAttribute('role', 'menu');
		view.menu = menuEl;
		document.body.appendChild(menuEl);
		fill(menuEl);
		placeMenu(menuEl, anchor);
		setTimeout(function () {
			if (!view.menu) return;
			document.addEventListener('click', closeMenuOutside, true);
			document.addEventListener('keydown', closeMenuOnEsc, true);
			window.addEventListener('resize', closeMenu);
			window.addEventListener('scroll', closeMenu, true);
		}, 0);
	}
	// Place the menu under its anchor, or above it when the bottom has no room.
	function placeMenu(menuEl, anchor) {
		var rect = anchor.getBoundingClientRect();
		var width = menuEl.offsetWidth || 220,
			height = menuEl.offsetHeight || 180;
		var left = Math.min(rect.right - width, window.innerWidth - width - 8);
		var top = rect.bottom + 4;
		if (top + height > window.innerHeight - 8) top = Math.max(8, rect.top - height - 4);
		menuEl.style.left = Math.max(8, left) + 'px';
		menuEl.style.top = top + 'px';
	}
	function menuButton(icon, text, action) {
		var cls = action ? ' ' + action : '';
		return (
			`<button type="button" role="menuitem" class="ws-menu-it${cls}" data-act="${action}">` +
			`${iconHtml(icon)}<span>${escapeHtml(text)}</span></button>`
		);
	}
	// Main row menu: Auto, pin, mute, tags or group, edit, delete.
	function drawMainMenu(entry, menuEl) {
		var pinned = !!entry.pinned,
			byTag = view.loai === 'agent';
		var autoRow = byTag ? view.rs[entry.slug] : null;
		var canAuto = !!(autoRow && autoRow.status !== 'missing' && autoRow.status !== 'retired');
		var isOn = !!(autoRow && autoRow.enabled && autoRow.status === 'active');
		var mutedTill = mutedUntil(view.un[entry.slug]);
		var items = [`<div class="ws-menu-head">${escapeHtml(entry.name)}</div>`];
		if (canAuto) {
			var autoText = t(isOn ? 'resonance.auto_menu_on' : 'resonance.auto_menu_off');
			if (view.rsSaving[entry.slug]) autoText += ' · ' + t('resonance.t0_saving');
			items.push(menuButton('zap', autoText, 'auto'));
		}
		items.push(menuButton('pin', pinned ? t('ws.unpin') : t('ws.pin'), 'ghim'));
		if (byTag && mutedTill) {
			var until = mutedTill > 0 ? ' · ' + t('ws.muted_until', { luc: clockOf(mutedTill) }) : '';
			items.push(menuButton('bell', t('ws.unmute') + until, 'tb'));
		} else if (byTag) items.push(menuButton('bell-off', t('ws.mute'), 'tb'));
		items.push(
			byTag
				? menuButton('tag', t('ws.tag_menu'), 'nhom')
				: menuButton('folder', t('ws.move_group'), 'nhom'),
		);
		items.push(menuButton('pencil', t('ws.edit'), 'sua'));
		items.push(menuButton('trash-2', t('common.delete'), 'xoa'));
		menuEl.innerHTML = items.join('');
		bindMenuActions(menuEl, {
			'ghim': function () {
				patchMeta(entry, { pinned: pinned ? '0' : '1' });
			},
			'sua': function () {
				editItem(entry);
			},
			'xoa': function () {
				deleteItem(entry);
			},
		});
		var autoItem = menuEl.querySelector('[data-act="auto"]');
		if (autoItem) {
			autoItem.setAttribute('role', 'menuitemcheckbox');
			autoItem.setAttribute('aria-checked', isOn ? 'true' : 'false');
			autoItem.title = t('resonance.auto_desc');
			autoItem.onclick = function () {
				closeMenu();
				flipAuto(entry.slug, !isOn);
			};
		}
		var muteItem = menuEl.querySelector('[data-act="tb"]');
		if (muteItem)
			muteItem.onclick = function () {
				// Muted: one click turns notifications back on. Not muted: show the lengths.
				if (!mutedUntil(view.un[entry.slug])) return drawMuteMenu(entry, menuEl);
				closeMenu();
				setMute(entry, 'off');
			};
		// Tags and groups open a second level inside the same menu, so it stays open.
		menuEl.querySelector('[data-act="nhom"]').onclick = function () {
			(byTag ? drawTagMenu : drawGroupMenu)(entry, menuEl);
		};
	}
	// "Back" row at the top of a second-level menu.
	function backRow(labelKey) {
		return (
			'<button type="button" class="ws-menu-it quay" data-act="quay">' +
			`${iconHtml('chevron-left')}<span>${escapeHtml(t(labelKey))}</span></button>`
		);
	}
	function clockOf(stamp) {
		try {
			return new Date(Number(stamp) * 1000).toLocaleTimeString([], {
				hour: '2-digit',
				minute: '2-digit',
			});
		} catch (err) {
			return '';
		}
	}
	// Mute lengths, drawn in place of the main menu.
	function drawMuteMenu(entry, menuEl) {
		var SPANS = [
			['1h', 'ws.mute_1h'],
			['4h', 'ws.mute_4h'],
			['8am', 'ws.mute_8am'],
			['forever', 'ws.mute_forever'],
		];
		var options = SPANS.map(function (pair) {
			return `<button type="button" role="menuitem" class="ws-menu-it" data-tat="${pair[0]}"><span>${escapeHtml(t(pair[1]))}</span></button>`;
		});
		menuEl.innerHTML = backRow('ws.mute') + options.join('');
		menuEl.querySelector('[data-act="quay"]').onclick = function () {
			drawMainMenu(entry, menuEl);
		};
		menuEl.querySelectorAll('[data-tat]').forEach(function (btn) {
			btn.onclick = function () {
				closeMenu();
				setMute(entry, btn.dataset.tat);
			};
		});
	}
	// Group picker drawn in place (two levels), including empty groups.
	function drawGroupMenu(entry, menuEl) {
		var groups = [];
		currentList().forEach(function (member) {
			var name = (member.group || 'Chung').trim();
			if (name && groups.indexOf(name) < 0) groups.push(name);
		});
		readEmptyGroups().forEach(function (name) {
			if (name && groups.indexOf(name) < 0) groups.push(name);
		});
		groups.sort(function (left, right) {
			return left.localeCompare(right, 'vi');
		});
		var currentGroup = (entry.group || 'Chung').trim();
		var rows = groups.map(function (name) {
			var here = name === currentGroup;
			return (
				`<button type="button" role="menuitem" class="ws-menu-it${here ? ' on' : ''}" data-nhom="${escapeHtml(name)}">` +
				`${iconHtml(here ? 'folder-open' : 'folder')}<span>${escapeHtml(name)}</span></button>`
			);
		});
		var addRow =
			'<button type="button" role="menuitem" class="ws-menu-it" data-act="moi">' +
			`${iconHtml('folder-plus')}<span>${escapeHtml(t('ws.group_new'))}</span></button>`;
		menuEl.innerHTML = backRow('ws.move_group') + rows.join('') + addRow;
		menuEl.querySelector('[data-act="quay"]').onclick = function () {
			drawMainMenu(entry, menuEl);
		};
		menuEl.querySelector('[data-act="moi"]').onclick = function () {
			var typed = window.prompt(t('ws.group_ask'), currentGroup);
			closeMenu();
			if (typed && typed.trim() && typed.trim() !== currentGroup)
				patchMeta(entry, { group: typed.trim() });
		};
		menuEl.querySelectorAll('[data-nhom]').forEach(function (btn) {
			btn.onclick = function () {
				closeMenu();
				if (btn.dataset.nhom !== currentGroup) patchMeta(entry, { group: btn.dataset.nhom });
			};
		});
	}

	// Picker rows: every tag in the list plus the row's own, ticked by host key.
	function pickerRows(entry, list) {
		var own = tagPairs(entry),
			ownKeys = new Set(
				own.map(function (pair) {
					return pair.key;
				}),
			);
		var all = countTags(list).tags.map(function (tag) {
			return { ten: tag.ten, key: tag.key };
		});
		var seen = new Set(
			all.map(function (tag) {
				return tag.key;
			}),
		);
		own.forEach(function (pair) {
			if (!seen.has(pair.key)) {
				seen.add(pair.key);
				all.push({ ten: pair.ten, key: pair.key });
			}
		});
		all = orderTags(all);
		return all.map(function (tag) {
			return { ten: tag.ten, key: tag.key, on: ownKeys.has(tag.key) };
		});
	}
	// Tag picker in the menu: each click adds or removes one tag and keeps the menu open.
	function drawTagMenu(entry, menuEl, focusKey) {
		var picker = window.NaotaTagPicker;
		menuEl.innerHTML = picker.pickerHtml(pickerRows(entry, currentList()));
		var busy = false;
		async function send(changes, keepFocus) {
			if (busy) return;
			busy = true;
			var payload = { kind: 'agent', slug: entry.slug, brain: brainKey() };
			Object.keys(changes).forEach(function (field) {
				payload[field] = changes[field];
			});
			var res;
			try {
				res = await getJson('/capability/meta', { method: 'POST', body: formOf(payload) });
			} catch (err) {
				res = { ok: false, error: String((err && err.message) || err) };
			}
			busy = false;
			if (!res || !res.ok) {
				view.tagNote = { loi: true, msg: (res && res.error) || t('ws.err_meta') };
			} else {
				view.tagNote = null;
				entry.tags = res.tags || [];
				entry.tag_keys = res.tag_keys;
			}
			await fetchLists();
			if (!pageShown) return;
			drawLeft();
			drawHeader(selectedItem());
			var latest =
				currentList().find(function (member) {
					return member.slug === entry.slug;
				}) || entry;
			if (view.menu === menuEl) drawTagMenu(latest, menuEl, keepFocus);
		}
		picker.bind(
			menuEl,
			{
				back: function () {
					drawMainMenu(entry, menuEl);
				},
				add: function (tagName) {
					send({ add_tags: JSON.stringify([tagName]) }, picker.FOCUS_INPUT);
				},
				toggle: function (name, on, key) {
					send(
						on ? { remove_tags: JSON.stringify([name]) } : { add_tags: JSON.stringify([name]) },
						key,
					);
				},
			},
			focusKey,
		);
	}

	// Patch pinned/group through /capability/meta; the right column is not rebuilt.
	async function patchMeta(entry, changes) {
		var payload = { kind: view.loai, slug: entry.slug, brain: brainKey() };
		Object.keys(changes).forEach(function (field) {
			payload[field] = changes[field];
		});
		var res = await getJson('/capability/meta', { method: 'POST', body: formOf(payload) });
		if (!res || !res.ok) {
			showError((res && res.error) || t('ws.err_meta'));
			return;
		}
		await fetchLists();
		if (!pageShown) return;
		drawLeft();
		drawHeader(selectedItem());
	}
	// Edit opens the Studio editor as a dialog (no host given).
	function editItem(entry) {
		if (!window.NaotaStudio) return;
		var done = {
			onSaved: async function () {
				await afterSave(entry, view.loai);
			},
		};
		if (view.loai === 'agent') window.NaotaStudio.editAgent(entry, done);
		else window.NaotaStudio.editWorkflow(entry, done);
	}
	async function deleteItem(entry) {
		var question =
			view.loai === 'agent'
				? t('studio.del_ag', { ten: entry.name })
				: t('studio.del_wf', { ten: entry.name });
		if (!confirm(question)) return;
		await getJson(view.loai === 'agent' ? '/agents/delete' : '/workflows/delete', {
			method: 'POST',
			body: formOf({ slug: entry.slug, brain: brainKey() }),
		});
		if (view.chon[view.loai] === entry.slug) view.chon[view.loai] = null;
		await fetchLists();
		if (!pageShown) return;
		reloadView();
	}
	// Settle the default choice before drawing, so the list is drawn once.
	function presetChoice() {
		var list = currentList();
		if (
			list.length &&
			!list.some(function (member) {
				return member.slug === view.chon[view.loai];
			})
		)
			view.chon[view.loai] = list[0].slug;
	}
	// Open the chosen (or first) row; an empty list locks the chat box.
	function openDefault() {
		var list = currentList();
		if (!list.length) {
			setChatUsable(false);
			drawHeader(null, t('ws.none_yet'));
			drawRight(null);
			return;
		}
		if (
			!list.some(function (member) {
				return member.slug === view.chon[view.loai];
			})
		)
			view.chon[view.loai] = list[0].slug;
		var spot = readSpot();
		var id =
			spot && spot.kind === view.loai && spot.slug === view.chon[view.loai] ? spot.sessionId : null;
		drawList();
		return openChat(selectedItem(), false, id);
	}

	function isPartnerChat(id) {
		return !!(id && view.sessionCuaPhien[id]);
	}
	// On leave, blank the borrowed chat and reopen the main brain's chat, so the next
	// message on the Chat page does not land in a partner's session.
	function restoreMainChat() {
		if (!window.NaotaSessions) return;
		var current = window.NaotaSessions.current();
		if (!current || (!isPartnerChat(current) && current === mainChatBefore)) return;
		window.NaotaSessions.new();
		if (mainChatBefore && mainChatBefore !== current && !isPartnerChat(mainChatBefore)) {
			try {
				window.NaotaSessions.open(mainChatBefore);
			} catch (err) {}
		}
	}
	// Remember the main brain's chat while the frame still shows it.
	function rememberMainChat() {
		try {
			var current = window.NaotaSessions && window.NaotaSessions.current();
			var spot = readSpot();
			if (spot && current === spot.sessionId) {
				mainChatBefore = spot.mainSessionId || null;
				return;
			}
			if (current && !isPartnerChat(current)) mainChatBefore = current;
		} catch (err) {}
	}

	// Open a partner's chat: the picked one, Naota Core's default, the remembered or newest,
	// or a fresh empty one on the right channel. Shows an error past OPEN_WAIT_MS.
	async function openChat(entry, forceNew, pickedSession) {
		var myTicket = ++openTicket;
		setChatUsable(false);
		drawHeader(entry);
		if (!entry) return false;
		var isCurrent = function () {
			return pageShown && myTicket === openTicket && stillViewing(entry);
		};
		// While fetch-gop.js is retrying, its reconnect band is already on screen: wait for it.
		var slowTimer;
		var checkSlow = function () {
			if (!isCurrent() || chatUsable) return;
			if (isReconnecting()) slowTimer = setTimeout(checkSlow, OPEN_RECHECK_MS);
			else showError(t('ws.err_session_slow'));
		};
		slowTimer = setTimeout(checkSlow, OPEN_WAIT_MS);
		try {
			// The right column belongs to the partner, not to one chat: keep it when only the chat changes.
			if (!rightDrawnFor(entry)) drawRight(entry);
			if (forceNew && window.NaotaSessions && window.NaotaSessions.blank)
				window.NaotaSessions.blank();
			// A picked chat or a forced new one needs no lookup; skipping the await keeps the
			// POST for a new chat in the same tick as the click.
			var found =
				pickedSession || forceNew
					? { id: pickedSession || null, early: null, remembered: null }
					: await findSession(entry, isCurrent);
			if (!found) return false;
			var id = found.id;
			var justMade = !id;
			if (justMade) {
				id = await makeSession(channelOf(entry), isCurrent);
				if (!id) return false;
			}
			view.sessionCuaPhien[id] = entry.slug;
			var sessions = window.NaotaSessions;
			if (found.early && id === found.remembered) await found.early;
			else if (sessions) await sessions.open(id, isCurrent, justMade ? { empty: true } : undefined);
			if (!isCurrent()) return false;
			if (!window.NaotaSessions || window.NaotaSessions.current() !== id)
				throw new Error(t('ws.err_session'));
			if (!entry.system) lastChatBy[lastChatKey(entry)] = id;
			setChatUsable(true);
			clearError();
			saveSpot(id);
			if (view.loai === 'workflow') drawSteps(entry, progressFor(entry));
			else mountAuto(entry, id);
			return true;
		} catch (err) {
			if (isCurrent()) {
				clearError();
				showError(t('ws.err_session'));
				if (window.NaotaSessions) window.NaotaSessions.new();
			}
			return false;
		} finally {
			clearTimeout(slowTimer);
		}
	}
	// Which existing chat to open: Naota Core's default chat, or the newest of the
	// channel (the remembered one opens meanwhile). Resolves null once the open went stale.
	async function findSession(entry, isCurrent) {
		var brainParam = encodeURIComponent(brainKey());
		var found = { id: null, early: null, remembered: null };
		if (entry.system) {
			var core = await getJson('/naota-core/session', {
				method: 'POST',
				body: formOf({ brain: brainKey() }),
				signal: timeoutSignal(CORE_SESSION_WAIT_MS),
			});
			if (!isCurrent()) return null;
			found.id = core && core.id;
			if (found.id) return found;
		}
		found.remembered = !entry.system ? lastChatBy[lastChatKey(entry)] : null;
		if (found.remembered && window.NaotaSessions) {
			view.sessionCuaPhien[found.remembered] = entry.slug;
			found.early = window.NaotaSessions.open(found.remembered, isCurrent);
		}
		var channel = encodeURIComponent(channelOf(entry));
		var latest = await getJson(`/sessions?brain=${brainParam}&channel=${channel}&limit=1`);
		if (!isCurrent()) return null;
		if (latest.sessions && latest.sessions[0]) found.id = latest.sessions[0].id;
		return found;
	}
	// A new empty chat on the channel, born in the project picked in the history column
	// (null when the open went stale meanwhile).
	// The server's own error text goes to the console; the screen gets a translated message.
	async function makeSession(channel, isCurrent) {
		var projects = window.NaotaProjects;
		var projectId = projects && projects.forChannel ? projects.forChannel(channel) : '';
		var made = await getJson('/sessions/new', {
			method: 'POST',
			body: formOf({ brain: brainKey(), channel: channel, project_id: projectId || '' }),
		});
		if (!isCurrent()) return null;
		if (made.id) return made.id;
		try {
			console.warn('POST /sessions/new:', made.error);
		} catch (warnErr) {}
		throw new Error(t('ws.err_session'));
	}
	// Several batched reads in a row can each wait 4 s; 12 s flagged slow but healthy opens.
	var OPEN_WAIT_MS = 16000;
	var OPEN_RECHECK_MS = 2000;
	// The Naota Core POST is never retried, so it gets its own time limit.
	var CORE_SESSION_WAIT_MS = 15000;
	function isReconnecting() {
		try {
			return !!(
				window.NaotaFetchGop &&
				window.NaotaFetchGop.retrying &&
				window.NaotaFetchGop.retrying()
			);
		} catch (err) {
			return false;
		}
	}
	function timeoutSignal(ms) {
		if (typeof AbortController !== 'function') return undefined;
		var ctrl = new AbortController();
		setTimeout(function () {
			try {
				ctrl.abort();
			} catch (err) {}
		}, ms);
		return ctrl.signal;
	}
	function clearError() {
		var root = view.el && view.el.querySelector('#wsIdentity');
		if (!root) return;
		root.querySelectorAll('.ws-err, #wsRetry').forEach(function (node) {
			node.remove();
		});
	}
	// Run button: the click itself states the intent (wfRun), the input text is optional.
	async function runWorkflow() {
		var entry = selectedItem();
		if (!chatUsable || view.loai !== 'workflow' || !entry || !window.NaotaSend) return;
		var progress = progressFor(entry);
		if (progress.trang_thai === 'dang' || progress.cho_duyet) return;
		var inputEl = document.getElementById('chatInput');
		window.NaotaSend((inputEl && inputEl.value.trim()) || t('ws.run_default'), { wfRun: true });
	}
	// Append an error line and a Retry button under the partner's name.
	function showError(text) {
		var root = view.el && view.el.querySelector('#wsIdentity');
		if (!root) return;
		root.innerHTML +=
			`<small class="ws-err">${escapeHtml(text)}</small>` +
			`<button type="button" class="ws-btn" id="wsRetry">${escapeHtml(t('ws.retry_session'))}</button>`;
		root.querySelector('#wsRetry').onclick = retryAll;
	}
	// Retry reloads the list first; a failed list leaves nothing to reopen.
	async function retryAll() {
		try {
			await fetchLists();
		} catch (err) {
			if (pageShown) {
				drawHeader(selectedItem());
				showError(t('ws.err_list'));
			}
			return;
		}
		if (!pageShown) return;
		reloadView();
	}
	// Header of the middle column; `hint` replaces the pick prompt on an empty list.
	function drawHeader(entry, hint) {
		var root = view.el && view.el.querySelector('#wsIdentity');
		if (!root) return;
		drawOnboard(!entry && listLoaded && !currentList().length);
		if (!entry) {
			root.innerHTML = `<strong>${escapeHtml(hint || t('ws.pick_one'))}</strong>`;
			if (hint) {
				var promptBox = document.getElementById('chatInput');
				if (promptBox) promptBox.placeholder = hint;
			}
			return;
		}
		var badge = view.loai === 'agent' ? avatarHtml(entry, 24) : iconHtml('workflow');
		root.innerHTML = `${badge}<div><strong>${escapeHtml(entry.name)}</strong></div>`;
		var inputEl = document.getElementById('chatInput');
		if (inputEl)
			inputEl.placeholder =
				view.loai === 'agent' ? t('ws.ph_agent', { ten: entry.name }) : t('ws.ph_workflow');
	}

	// Empty brain or tab: the chat area shows create buttons instead.
	function drawOnboard(visible) {
		var root = view.el;
		if (!root) return;
		var middle = root.querySelector('.ws-main'),
			box = root.querySelector('#wsOnboard');
		if (middle && middle.classList) middle.classList.toggle('onboard-on', !!visible);
		if (!box) return;
		box.hidden = !visible;
		if (!visible) {
			box.innerHTML = '';
			return;
		}
		var nothingYet = !view.agents.length && !view.workflows.length;
		var heading = nothingYet
			? t('ws.start_title')
			: t(view.loai === 'agent' ? 'ws.start_no_agent' : 'ws.start_no_workflow');
		var button = function (cls, id, icon, labelKey) {
			return `<button type="button" class="${cls}" id="${id}">${iconHtml(icon)} ${escapeHtml(t(labelKey))}</button>`;
		};
		box.innerHTML =
			iconHtml('bot', { cls: 'ws-ob-ic', size: '34px' }) +
			`<h3>${escapeHtml(heading)}${infoButton()}</h3>${infoPanel(escapeHtml(t('ws.start_desc')))}` +
			'<div class="ws-ob-acts">' +
			button('ws-btn primary', 'wsObAgent', 'plus', 'ws.new_agent') +
			button('ws-btn primary', 'wsObWf', 'plus', 'ws.new_workflow') +
			button('ws-btn', 'wsObStore', 'package', 'page.packs.label') +
			'</div>';
		var actions = {
			'#wsObAgent': function () {
				createNew('agent');
			},
			'#wsObWf': function () {
				createNew('workflow');
			},
			'#wsObStore': function () {
				lazyCall('packs', function () {
					if (window.NaotaPacks && window.NaotaPacks.moKho)
						window.NaotaPacks.moKho(view.loai, 'workspace', t('page.workspace.label'));
				});
			},
		};
		Object.keys(actions).forEach(function (selector) {
			var btn = box.querySelector(selector);
			if (btn) btn.onclick = actions[selector];
		});
	}

	// `right-open` means the opposite of the CSS default: hidden on wide screens, shown on narrow.
	function isWide() {
		return !window.matchMedia('(max-width: 1060px)').matches;
	}
	var widthHooked = false;
	// Re-apply the right column state when the screen crosses the breakpoint.
	function followWidth() {
		if (widthHooked || !window.matchMedia) return;
		var query = window.matchMedia('(max-width: 1060px)');
		var onChange = function () {
			var pageEl = pageShown && view.el && view.el.querySelector('#wsPage');
			if (!pageEl) return;
			pageEl.classList.toggle('right-open', isWide() ? !rightRemembered() : false);
		};
		if (query.addEventListener) query.addEventListener('change', onChange);
		else if (query.addListener) query.addListener(onChange);
		widthHooked = true;
	}
	function rightRemembered() {
		try {
			return localStorage.getItem('naota_ws_right') === '1';
		} catch (err) {
			return false;
		}
	}
	function rightVisible() {
		var pageEl = view.el && view.el.querySelector('#wsPage');
		if (!pageEl) return false;
		return isWide()
			? !pageEl.classList.contains('right-open')
			: pageEl.classList.contains('right-open');
	}
	// Show or hide the right column; `transient` does not overwrite the remembered choice.
	function setRight(visible, transient) {
		var pageEl = view.el && view.el.querySelector('#wsPage');
		if (!pageEl) return;
		pageEl.classList.toggle('right-open', isWide() ? !visible : !!visible);
		if (isWide() && !transient) {
			try {
				localStorage.setItem('naota_ws_right', visible ? '1' : '0');
			} catch (err) {}
		}
	}

	// Draggable column widths, stored in localStorage.
	var COLUMNS = {
		left: { bien: '--ws-left-w', khoa: 'naota_ws_left_w', min: 220, max: 560 },
		right: { bien: '--ws-right-w', khoa: 'naota_ws_right_w', min: 280, max: 640 },
	};
	var MIN_CHAT_PX = 360;
	var STRIP_PX = 72,
		STRIP_AT = 160;
	var FOLD_RIGHT_AT = 220;
	// Clamp a column width so the chat keeps MIN_CHAT_PX; a narrow left list snaps to the avatar strip.
	function clampWidth(side, width, pageEl) {
		if (side === 'left' && width < STRIP_AT) return STRIP_PX;
		var limits = COLUMNS[side],
			cap = limits.max;
		var total = pageEl && pageEl.clientWidth;
		if (total) {
			cap = Math.min(cap, Math.round(total * (side === 'left' ? 0.45 : 0.5)));
			var otherCol =
				pageEl.querySelector && pageEl.querySelector(side === 'left' ? '#wsRight' : '#wsLeft');
			var otherWidth = 0;
			try {
				otherWidth =
					otherCol &&
					getComputedStyle(otherCol).display !== 'none' &&
					getComputedStyle(otherCol).position !== 'absolute'
						? otherCol.getBoundingClientRect().width
						: 0;
			} catch (err) {
				otherWidth = 0;
			}
			cap = Math.min(cap, total - otherWidth - MIN_CHAT_PX);
		}
		return Math.max(limits.min, Math.min(cap, Math.round(width)));
	}
	function restoreWidths(pageEl) {
		Object.keys(COLUMNS).forEach(function (side) {
			var stored = 0;
			try {
				stored = parseInt(localStorage.getItem(COLUMNS[side].khoa) || '0', 10) || 0;
			} catch (err) {}
			if (stored) applyWidth(pageEl, side, clampWidth(side, stored, pageEl));
		});
	}
	function applyWidth(pageEl, side, width) {
		if (width) pageEl.style.setProperty(COLUMNS[side].bien, width + 'px');
		else pageEl.style.removeProperty(COLUMNS[side].bien);
		if (side === 'left') {
			pageEl.classList.toggle('ws-mini', width === STRIP_PX);
			if (width !== STRIP_PX) hideTip();
		}
	}
	function storeWidth(side, width, pageEl) {
		applyWidth(pageEl, side, width);
		try {
			localStorage.setItem(COLUMNS[side].khoa, String(width));
		} catch (err) {}
	}
	function hideTip() {
		var resizer = typeof window !== 'undefined' ? window.NaotaColResize : null;
		if (resizer && resizer.miniTip) resizer.miniTip.hide();
	}
	// Name card next to an avatar while the list is the narrow strip.
	function showTip(btn) {
		var pageEl = view.el && view.el.querySelector('#wsPage');
		if (!pageEl || !pageEl.classList.contains('ws-mini') || isDrawerWidth()) return;
		hideTip();
		var nameEl = btn.querySelector('.ws-item-top > strong'),
			subEl = btn.querySelector('.ws-item-text > small');
		var card = btn.closest('.ws-item-wrap'),
			timeEl = card && card.querySelector('.ws-item-time');
		var avatarEl = btn.querySelector('.ws-item-ic');
		var member = (view.agents || []).filter(function (agent) {
			return agent.slug === btn.dataset.slug;
		})[0];
		var jobText =
			view.loai === 'agent' &&
			member &&
			view.jc &&
			window.NaotaAgentJobs &&
			window.NaotaAgentJobs.statusText
				? window.NaotaAgentJobs.statusText(view.jc[member.slug])
				: '';
		var progress = jobText ? window.NaotaAgentJobs.statusOf(view.jc[member.slug]) : '';
		window.NaotaColResize.miniTip.show(btn, {
			ava: avatarEl ? avatarEl.innerHTML : '',
			name: nameEl ? nameEl.textContent : '',
			time: timeEl ? timeEl.textContent : '',
			sub: subEl ? subEl.textContent : (member && member.role) || '',
			stText: jobText,
			st: progress,
		});
	}
	// Pointer and keyboard resizing of both columns; dropping the right one narrow folds it.
	function wireResizers(pageEl) {
		pageEl.querySelectorAll('[data-resize]').forEach(function (handle) {
			var side = handle.dataset.resize;
			var column = pageEl.querySelector(side === 'left' ? '#wsLeft' : '#wsRight');
			var dragStart = null,
				rawWidth = 0;
			handle.addEventListener('pointerdown', function (evt) {
				if (evt.button !== 0 || !column) return;
				evt.preventDefault();
				dragStart = { x: evt.clientX, w: column.getBoundingClientRect().width };
				try {
					handle.setPointerCapture(evt.pointerId);
				} catch (warnErr) {}
				pageEl.classList.add('ws-resizing');
			});
			handle.addEventListener('pointermove', function (evt) {
				if (!dragStart) return;
				var delta = evt.clientX - dragStart.x;
				rawWidth = dragStart.w + (side === 'left' ? delta : -delta);
				applyWidth(pageEl, side, clampWidth(side, rawWidth, pageEl));
				if (side === 'right' && column.classList)
					column.classList.toggle('col-resize-folding', rawWidth < FOLD_RIGHT_AT);
			});
			var done = function () {
				if (!dragStart) return;
				var startWidth = dragStart.w;
				dragStart = null;
				pageEl.classList.remove('ws-resizing');
				if (column.classList) column.classList.remove('col-resize-folding');
				if (side === 'right' && rawWidth && rawWidth < FOLD_RIGHT_AT) {
					storeWidth(side, clampWidth(side, startWidth, pageEl), pageEl);
					rawWidth = 0;
					setRight(false);
					return;
				}
				rawWidth = 0;
				storeWidth(side, clampWidth(side, column.getBoundingClientRect().width, pageEl), pageEl);
			};
			handle.addEventListener('pointerup', done);
			handle.addEventListener('pointercancel', done);
			handle.addEventListener('keydown', function (evt) {
				if (evt.key !== 'ArrowLeft' && evt.key !== 'ArrowRight') return;
				evt.preventDefault();
				var steps = (evt.key === 'ArrowRight' ? 16 : -16) * (side === 'left' ? 1 : -1);
				storeWidth(
					side,
					clampWidth(side, column.getBoundingClientRect().width + steps, pageEl),
					pageEl,
				);
			});
			handle.addEventListener('dblclick', function () {
				applyWidth(pageEl, side, 0);
				try {
					localStorage.removeItem(COLUMNS[side].khoa);
				} catch (err) {}
			});
		});
	}

	function foldRight() {
		if (isWide() && rightRemembered()) return;
		var pageEl = view.el && view.el.querySelector('#wsPage');
		if (pageEl)
			pageEl.classList.toggle('right-open', !window.matchMedia('(max-width: 1060px)').matches);
	}
	// After a save: reload, redraw the header and list, retry the chat if it was not ready.
	async function afterSave(entry, kind) {
		await fetchLists();
		if (!pageShown || view.loai !== kind || view.chon[kind] !== entry.slug) return;
		drawLeft();
		drawHeader(selectedItem());
		if (!chatUsable && !(await openChat(selectedItem(), false))) return;
		foldRight();
		var inputEl = document.getElementById('chatInput');
		if (inputEl) inputEl.focus();
	}

	// Naota Core may rename itself during a turn: read its name back without a reload.
	async function refreshCoreName(partner) {
		var reply = null;
		try {
			reply = await getJson(
				'/agents?brain=' + encodeURIComponent(brainKey()) + '&prompt=0&system=1',
			);
		} catch (err) {
			return;
		}
		var latest =
			reply &&
			Array.isArray(reply.agents) &&
			reply.agents.filter(function (agent) {
				return agent.slug === partner.slug;
			})[0];
		if (!latest) return;
		if (latest.name === partner.name && (latest.style || '') === (partner.style || '')) return;
		partner.name = latest.name;
		partner.custom_name = latest.custom_name;
		partner.style = latest.style;
		if (!pageShown || view.loai !== 'agent') return;
		drawList();
		if (selectedItem() === partner) {
			drawHeader(partner);
			drawRight(partner);
		}
	}

	function rightTabForKind() {
		return (view.tabCua && view.tabCua[view.loai]) || view.tabPhai;
	}
	function rightKey(entry) {
		return entry ? view.loai + ':' + entry.slug + '|' + brainKey() : '';
	}
	function rightDrawnFor(entry) {
		var box = view.el && view.el.querySelector('#wsRightSet');
		return !!(
			entry &&
			box &&
			box.firstChild &&
			view.phaiCua === rightKey(entry) &&
			view.phaiEl === view.el
		);
	}
	// Right column: the Studio agent form plus Auto block, or the workflow run panel.
	function drawRight(entry) {
		var box = view.el && view.el.querySelector('#wsRightSet');
		if (!box) return;
		view.phaiCua = rightKey(entry);
		view.phaiEl = view.el;
		returnVaultTree();
		if (!entry) {
			box.innerHTML = '';
			drawHistory(null);
			pickRightTab(rightTabForKind());
			return;
		}
		if (view.loai === 'agent') drawAgentSettings(box, entry);
		else drawWorkflowPanel(box, entry);
		drawHistory(entry);
		pickRightTab(rightTabForKind());
	}
	// Export and Delete buttons under a partner's settings.
	function exportDeleteHtml() {
		return (
			`<button type="button" class="ws-btn" id="wsExport">${escapeHtml(t('studio.export'))}</button>` +
			`<button type="button" class="ws-btn danger" id="wsDel">${escapeHtml(t('common.delete'))}</button>`
		);
	}
	function wireExportDelete(box, entry, kind) {
		box.querySelector('#wsExport').onclick = function () {
			window.NaotaStudio && window.NaotaStudio.exportItem(kind, entry.slug);
		};
		box.querySelector('#wsDel').onclick = async function () {
			var askKey = kind === 'agent' ? 'studio.del_ag' : 'studio.del_wf';
			if (!confirm(t(askKey, { ten: entry.name }))) return;
			await getJson(kind === 'agent' ? '/agents/delete' : '/workflows/delete', {
				method: 'POST',
				body: formOf({ slug: entry.slug, brain: brainKey() }),
			});
			view.chon[kind] = null;
			await fetchLists();
			reloadView();
		};
	}
	// The Studio agent editor is borrowed in place (no second copy of the form), with the Auto
	// block below. Naota Core gets the same form without Export and Delete.
	function drawAgentSettings(box, entry) {
		var acts = entry.system ? '' : `<div class="ws-acts">${exportDeleteHtml()}</div>`;
		box.innerHTML =
			'<div class="ws-form" id="wsAgentForm"></div><div class="ws-auto-block" id="wsAuto"></div>' +
			acts;
		if (window.NaotaStudio && window.NaotaStudio.editAgent) {
			window.NaotaStudio.editAgent(entry, {
				host: box.querySelector('#wsAgentForm'),
				onSaved: async function () {
					await afterSave(entry, 'agent');
				},
			});
		}
		drawAuto(entry);
		if (!entry.system) wireExportDelete(box, entry, 'agent');
	}
	// Workflow panel: description (clamped, full text behind the (i)), Run, progress and steps.
	function drawWorkflowPanel(box, entry) {
		var progress = progressFor(entry);
		var about = entry.description || t('ws.wf_sub', { n: stepsOf(entry).length });
		var isLong = about.length > 100;
		var head =
			`${iconHtml('workflow')}<h3>${escapeHtml(entry.name)}${isLong ? infoButton() : ''}</h3>` +
			`<p${isLong ? ' class="j-clamp2"' : ''}>${escapeHtml(about)}</p>${isLong ? infoPanel(escapeHtml(about)) : ''}` +
			`<button type="button" class="ws-btn primary ws-run-button" id="wsRun">${iconHtml('play')} ${escapeHtml(t('ws.run'))}</button>`;
		box.innerHTML = [
			`<div class="ws-workflow-head">${head}</div>`,
			`<div class="ws-rtitle">${escapeHtml(t('ws.wf_progress'))}</div>`,
			`<div class="ws-prog"><div style="width:${percentDone(progress)}%"></div></div>`,
			`<div class="ws-status" id="wsWfStatus">${escapeHtml(progressLabel(progress))}</div>`,
			'<div class="ws-steps" id="wsSteps"></div>',
			`<div class="ws-acts"><button type="button" class="ws-btn" id="wsEditWf">${escapeHtml(t('ws.edit_steps'))}</button>${exportDeleteHtml()}</div>`,
		].join('');
		box.querySelector('#wsRun').onclick = runWorkflow;
		drawSteps(entry, progress);
		box.querySelector('#wsEditWf').onclick = function () {
			var current = selectedItem() || entry;
			window.NaotaStudio &&
				window.NaotaStudio.editWorkflow(current, {
					onSaved: async function () {
						await afterSave(current, 'workflow');
					},
				});
		};
		wireExportDelete(box, entry, 'workflow');
	}
	// Auto block (goals and pulse) while Auto is on, or while the assistant needs confirming.
	function drawAuto(entry) {
		var autoBox = view.el && view.el.querySelector('#wsAuto');
		if (!autoBox || !entry) return;
		var wanted =
			entry.system || autoIsOn(view.rs, entry.slug) || autoNeedsConfirm(view.rs, entry.slug);
		if (!window.NaotaResonanceAgent || !wanted) {
			autoBox.innerHTML = '';
			return;
		}
		if (autoBox.querySelector('#wsResonance')) return;
		autoBox.innerHTML =
			'<div class="rsa-panel" id="wsResonance"></div><div class="rsa-panel pulse-panel" id="wsPulse"></div>';
		mountAuto(entry);
	}
	function mountAuto(entry, sessionId) {
		var box = view.el && view.el.querySelector('#wsResonance');
		if (!box || !window.NaotaResonanceAgent || !entry) return;
		window.NaotaResonanceAgent.mount(box, {
			slug: entry.slug,
			sessionId:
				sessionId ||
				(window.NaotaSessions && window.NaotaSessions.current && window.NaotaSessions.current()) ||
				'',
			onNewSession: function () {
				var member = selectedItem();
				return member ? openChat(member, true) : false;
			},
		});
		var pulseBox = view.el && view.el.querySelector('#wsPulse');
		if (pulseBox && window.NaotaPulse)
			window.NaotaPulse.mount(pulseBox, { slug: entry.slug, brain: brainKey(), compact: true });
	}
	function agentName(slug) {
		var agent = view.agents.find(function (member) {
			return member.slug === slug;
		});
		return agent ? agent.name : slug || '';
	}
	// Progress shown: the live run of the open session, else an idle run from the steps.
	function progressFor(entry) {
		var sessionId = window.NaotaSessions ? window.NaotaSessions.current() : null;
		if (sessionId && view.tienDo[sessionId]) return view.tienDo[sessionId];
		var stepDefs = stepsOf(entry);
		var progress = freshProgress(stepDefs.length);
		progress.buoc.forEach(function (step, idx) {
			step.agent = agentName((stepDefs[idx] || {}).agent);
		});
		return progress;
	}
	function progressLabel(progress) {
		var state = progress.trang_thai;
		if (state === 'dang')
			return t('ws.running_step', { a: progress.hien_tai + 1, b: progress.buoc.length });
		var finished = { xong: 'ws.done', loi: 'ws.failed', dung: 'ws.stopped' }[state];
		if (finished) return t(finished);
		return t(progress.cho_duyet ? 'ws.waiting' : 'ws.ready');
	}
	var STEP_STATUS_KEYS = {
		cho: 'ws.step_wait',
		dang: 'ws.step_doing',
		xong: 'ws.step_done',
		loi: 'ws.step_err',
	};
	// One workflow step: number (a tick once done), title with placeholders spelled out,
	// status with any error, and the assistant doing it.
	function stepRowHtml(step, idx, def) {
		var stepTitle = (def.name || def.title || def.task || '')
			.replace(/\{\{input\}\}/g, t('ws.input_label'))
			.replace(/\{\{prev\}\}/g, t('ws.previous_result'));
		var worker = agentBySlug(def.agent || step.agent);
		var statusKey = STEP_STATUS_KEYS[step.trang_thai];
		var statusText = statusKey ? t(statusKey) : undefined;
		var badge = step.trang_thai === 'xong' ? iconHtml('check') : idx + 1;
		var title = stepTitle.slice(0, 80) || t('ws.step_n', { n: idx + 1 });
		var errorTail = step.loi ? ': ' + escapeHtml(step.loi) : '';
		var mood = step.trang_thai === 'dang' ? 'thinking' : 'idle';
		return (
			`<div class="ws-step ${step.trang_thai}"><span class="ws-num">${badge}</span>` +
			`<strong>${escapeHtml(title)}</strong><small>${escapeHtml(statusText)}${errorTail}</small>` +
			`<div class="ws-who">${avatarHtml(worker, 26, mood)} ${escapeHtml(worker.name || step.agent || def.agent)}</div></div>`
		);
	}
	// The run is paused at an approval node: say which, and offer the approve button with its code.
	function approvalHtml(wait) {
		var note = wait.prompt ? ': ' + escapeHtml(wait.prompt) : '';
		return (
			`<div class="ws-wait">${escapeHtml(t('studio.wait1'))} "${escapeHtml(wait.node)}"${note}` +
			`<div><button type="button" class="ws-btn primary" id="wsApprove">${escapeHtml(t('studio.approve'))} ${escapeHtml(wait.code)}</button>` +
			`<small>${escapeHtml(t('studio.wait_warn'))}</small></div></div>`
		);
	}
	// Draw the workflow steps, the approval prompt and the run button state.
	function drawSteps(entry, progress) {
		var box = view.el && view.el.querySelector('#wsSteps');
		if (!box) return;
		var stepDefs = stepsOf(entry);
		var rows = progress.buoc.map(function (step, idx) {
			return stepRowHtml(step, idx, stepDefs[idx] || {});
		});
		box.innerHTML = rows.join('') + (progress.cho_duyet ? approvalHtml(progress.cho_duyet) : '');
		var approveBtn = box.querySelector('#wsApprove');
		if (approveBtn)
			approveBtn.onclick = function () {
				approveBtn.disabled = true;
				var sessionId = window.NaotaSessions ? window.NaotaSessions.current() : null;
				if (!sessionId || !window.NaotaWsSend) return;
				window.NaotaWsSend({
					action: 'wf_resume',
					session_id: sessionId,
					task_id: progress.cho_duyet.task_id,
					node: progress.cho_duyet.node,
					code: progress.cho_duyet.code,
					brain: brainKey(),
				});
				progress.cho_duyet = null;
				progress.trang_thai = 'dang';
				drawSteps(entry, progress);
			};
		var run = view.el.querySelector('#wsRun');
		if (run) {
			run.disabled = !chatUsable || progress.trang_thai === 'dang' || !!progress.cho_duyet;
			run.textContent = t(progress.trang_thai === 'dang' ? 'ws.running' : 'ws.run');
		}
		var statusEl = view.el.querySelector('#wsWfStatus');
		if (statusEl) statusEl.textContent = progressLabel(progress);
		var fillEl = view.el.querySelector('.ws-prog > div');
		if (fillEl) fillEl.style.width = percentDone(progress) + '%';
	}
	// History tab: the Chat page's history list, filtered to this partner's channel.
	function drawHistory(entry) {
		var box = view.el && view.el.querySelector('#wsRightHistory');
		if (!box) return;
		view.lanChay = {};
		if (!entry) {
			box.innerHTML = `<div class="ws-empty">${escapeHtml(t('ws.pick_one'))}</div>`;
			return;
		}
		box.innerHTML = '<div class="ws-chatside" id="wsSess"></div>';
		if (window.NaotaChatSide && window.NaotaChatSide.mount) {
			window.NaotaChatSide.mount(box.querySelector('#wsSess'), {
				kenh: channelOf(entry),
				chiHoiThoai: true,
				onNew: function () {
					var member = selectedItem();
					if (member) openChat(member, true);
				},
				trangTri: view.loai === 'workflow' ? decorateRow : null,
			});
		}
		if (view.loai === 'workflow') fetchRuns(entry);
	}
	// Decorate a history row with its run's helpers and status (no network here).
	function decorateRow(session) {
		var run = view.lanChay && view.lanChay[session && session.id];
		if (!run) return null;
		var helpers = Array.from(
			new Set(
				(run.steps || [])
					.map(function (step) {
						return step.agent;
					})
					.filter(Boolean),
			),
		).slice(0, 3);
		var statusText = run.nhan || run.status || '';
		var faces = helpers.map(function (slugName) {
			return avatarHtml(agentBySlug(slugName), 18);
		});
		var lead = helpers.length ? `<span class="ws-run-avatars">${faces.join('')}</span>` : '';
		var badge = statusText
			? `<span class="ci-badge ws-run-badge ${escapeHtml(run.status || '')}">${escapeHtml(statusText)}</span>`
			: '';
		return { dau: lead, meta: badge };
	}
	// Load the run register (session id -> run) for decorating; dropped if the row changed.
	async function fetchRuns(entry) {
		var query = `brain=${encodeURIComponent(brainKey())}&slug=${encodeURIComponent(entry.slug)}&limit=40`;
		var res = await getJson('/workflows/runs?' + query);
		if (!stillViewing(entry)) return;
		var bySession = {};
		(res.runs || []).forEach(function (run) {
			if (run.session_id) bySession[run.session_id] = run;
		});
		view.lanChay = bySession;
		if (window.NaotaChatSide && window.NaotaChatSide.refresh) window.NaotaChatSide.refresh();
	}
	// Every wf_event from app.js lands here, keyed by session so progress survives reopening.
	function takeWfEvent(frame) {
		var sessionId = frame.session_id,
			evt = frame.event || {};
		if (!sessionId) return;
		var entry = selectedItem();
		if (
			entry &&
			!view.sessionCuaPhien[sessionId] &&
			window.NaotaSessions &&
			window.NaotaSessions.current() === sessionId
		) {
			view.sessionCuaPhien[sessionId] = entry.slug;
		}
		if (!view.tienDo[sessionId]) {
			var stepCount =
				entry && view.loai === 'workflow' && view.sessionCuaPhien[sessionId] === entry.slug
					? stepsOf(entry).length
					: Number(evt.steps || 0);
			view.tienDo[sessionId] = freshProgress(stepCount);
		}
		applyEvent(view.tienDo[sessionId], evt);
		if (view.loai === 'workflow') drawList();
		var current = window.NaotaSessions ? window.NaotaSessions.current() : null;
		if (entry && view.loai === 'workflow' && current === sessionId) {
			drawSteps(entry, view.tienDo[sessionId]);
			if (evt.type === 'done' || evt.type === 'error' || evt.type === 'wait_user') {
				fetchRuns(entry);
				fetchLists().then(drawLeft);
			}
		}
	}

	// A turn ended: bump the partner's time, and close a run that never reported its end.
	function turnEnded(sessionId) {
		if (sessionId && view.loai === 'agent' && view.sessionCuaPhien[sessionId]) {
			var partner = view.agents.filter(function (agent) {
				return agent.slug === view.sessionCuaPhien[sessionId];
			})[0];
			if (partner) {
				partner.last_chat_at = Date.now() / 1000;
				view.agents = sortByRecent(view.agents, 'last_chat_at');
				if (pageShown) drawList();
				if (partner.system) refreshCoreName(partner);
			}
		}
		if (sessionId) scheduleUnread();
		if (!sessionId || !view.tienDo[sessionId] || view.tienDo[sessionId].trang_thai !== 'dang')
			return;
		applyEvent(view.tienDo[sessionId], { type: 'stopped' });
		if (view.loai === 'workflow') drawList();
		var entry = selectedItem();
		var current = window.NaotaSessions ? window.NaotaSessions.current() : null;
		if (entry && view.loai === 'workflow' && current === sessionId)
			drawSteps(entry, view.tienDo[sessionId]);
	}

	// Create an agent or a workflow in the Studio dialog, then switch to what was made.
	function createNew(kind) {
		if (!window.NaotaStudio) return;
		kind = kind === 'agent' || kind === 'workflow' ? kind : view.loai;
		var onSaved = async function (made) {
			await fetchLists();
			if (!pageShown) return;
			if (made && made.slug) {
				view.loai = kind;
				view.nhom = '';
				view.chon[kind] = made.slug;
			}
			if (view.loai !== kind) return;
			saveChoice();
			drawLeft();
			if (await openDefault()) {
				foldRight();
				var inputEl = document.getElementById('chatInput');
				if (inputEl) inputEl.focus();
			}
		};
		if (kind === 'agent') window.NaotaStudio.editAgent(null, { onSaved: onSaved });
		else window.NaotaStudio.editWorkflow(null, { onSaved: onSaved });
	}

	// Leaving the page: unlock and give back every borrowed node and clear the search.
	function leavePage() {
		pageShown = false;
		openTicket++;
		setChatUsable(true);
		hideTip();
		closeMenu();
		returnVaultTree();
		restoreMainChat();
		if (jobsPanel) {
			jobsPanel.destroy();
			jobsPanel = null;
		}
		view.q = '';
		var inputEl = document.getElementById('chatInput');
		if (inputEl) inputEl.placeholder = t('bar.input_ph');
	}

	window.NaotaMemStrip = function (mem) {
		if (!mem || (mem.mode !== 'recall' && mem.mode !== 'docs')) return '';
		var infoTip = window.NaotaInfo;
		var num = function (value) {
			return Number(value || 0).toLocaleString();
		};
		var summary =
			mem.mode === 'recall'
				? t('ags.mem_recall', {
						kb: num(Math.round((mem.chars || 0) / 102.4) / 10),
						n: num(mem.passages),
					})
				: t('ags.mem_docs', { n: num(mem.passages) });
		var infoParts = infoTip
			? infoTip.body(
					escapeHtml(
						t('ags.mem_info', {
							core: num(mem.core_max),
							e: num(mem.enriched),
							n: num(mem.passages),
							u: num(mem.used),
						}),
					),
				)
			: '';
		var warning =
			mem.overflow > 0
				? `<div class="pd-mem-row pd-mem-warn">${iconHtml('triangle-alert')}<span>${escapeHtml(t('ags.mem_overflow', { x: num(mem.overflow) }))}</span></div>`
				: '';
		var head =
			`<div class="pd-mem-row">${iconHtml('search')}<span class="pd-mem-txt">${escapeHtml(summary)}</span>` +
			`${infoTip ? infoTip.btn(t('info.more')) : ''}</div>`;
		return `<div class="pd-mem">${head}${infoParts}${warning}</div>`;
	};

	window.NaotaWorkspace = {
		gioNgan: shortTime,
		currentName: function () {
			var member = pageShown ? selectedItem() : null;
			return member ? String(member.name || member.slug || '') : '';
		},
		render: mountPage,
		roi: leavePage,
		openCommand: requestOpen,
		openTab: requestTab,
		onTurnDone: turnEnded,
		canSend: function () {
			return !pageShown || chatUsable;
		},
		dungKhiChuaCoTuDien: function () {
			return builtBeforeI18n;
		},
		onChatState: showChatState,
		chayQuyTrinh: runWorkflow,
		onWfEvent: takeWfEvent,
		sapXep: sortByRecent,
		loc: filterItems,
		tienDoMoi: freshProgress,
		apDung: applyEvent,
		phanTram: percentDone,
		dangChay: isRunning,
		tabPhai: pickRightTab,
		gomNhom: buildBlocks,
		nhomHtml: groupHeadHtml,
		chonNhom: setFilter,
		state: function () {
			return view;
		},
		tagsCua: tagNames,
		tagCap: tagPairs,
		laKhoa: resolveTagKey,
		demTag: countTags,
		coTag: hasTagKey,
		khoaTag: fallbackTagKey,
		dongChonTag: pickerRows,
		chipTagHtml: tagChipsHtml,
		TAG_NONE: UNTAGGED,
		TAG_AUTO: AUTO_ON,
		laLocGia: isPseudoFilter,
		autoBat: autoIsOn,
		autoBlocked: autoNeedsConfirm,
		resonanceMap: autoMapFrom,
		afterToggle: settleToggle,
		tinHtml: muteMarkHtml,
		soTinHtml: unreadPillHtml,
		tatDen: mutedUntil,
	};
	window.addEventListener('naota:sessions-changed', function () {
		if (pageShown && chatUsable && window.NaotaSessions) saveSpot(window.NaotaSessions.current());
	});
	window.addEventListener('naota:order-changed', function () {
		if (pageShown && chatUsable) drawList();
	});
	window.addEventListener('naota:resonance-agents-changed', function () {
		if (!pageShown) return;
		fetchAutoState().then(function (fresh) {
			if (fresh && pageShown && view.loai === 'agent') {
				repaintAuto();
				drawAuto(selectedItem());
			}
		});
		scheduleJobCounts();
	});
	function isPlainSwitch(evt) {
		return !!(evt && evt.detail && evt.detail.reason === 'open');
	}
	// Job badges and unread counts follow these events, but not a plain switch between chats.
	['naota:team-event', 'naota:sessions-changed', 'naota:agent-jobs-changed'].forEach(
		function (eventName) {
			window.addEventListener(eventName, function (evt) {
				if (!isPlainSwitch(evt)) scheduleJobCounts();
			});
		},
	);
	[
		'naota:sessions-changed',
		'naota:agent-read',
		'naota:session-read',
		'naota:chat-activity',
	].forEach(function (eventName) {
		window.addEventListener(eventName, function (evt) {
			if (!isPlainSwitch(evt)) scheduleUnread();
		});
	});
	if (typeof document !== 'undefined' && document.addEventListener)
		document.addEventListener('visibilitychange', function () {
			if (!document.hidden && pageShown) scheduleUnread();
		});
})();
