/*
 * The navbar bell keeps two feeds apart on purpose.
 *
 *   Mine (/inbox): private results such as background jobs and scheduled reports. Their read state is
 *   kept by the server, so phone and desktop show the same count, and a click goes back to the chat
 *   that asked, where the full answer lives.
 *   News (/notifications): releases and community posts, the same for everyone. Read state is on the
 *   server too (/notifications/read); localStorage is only a local copy, pushed up the first time.
 *
 * One merged list would bury a real job result under a pile of changelog lines.
 */
(function () {
	var READ_KEY = 'naota.notifications.read';
	var INIT_KEY = 'naota.notifications.initialized';
	// News closed with its X. The changelog feed cannot drop an entry, so this device remembers the id
	// and never lists it again, not even under "Show read".
	var HIDE_KEY = 'naota.notifications.hidden';
	var FILTER_KEY = 'naota.notifications.filter';
	// The feed only carries a few dozen entries, so the newest 300 ids are more than enough.
	var REMEMBERED_IDS = 300;
	// Time given to the pages to redraw after the brain picker changes.
	var BRAIN_SWITCH_WAIT_MS = 450;
	var FILTERS = ['need', 'done', 'remind', 'news'];
	// Inbox groups that wait on the owner (the "need" filter).
	var OWNER_GROUPS = { question: 1, chatbot: 1, connection: 1, incident: 1, cost: 1 };
	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	// Shared with bell-panel.js. f: the filter (all, need, done, remind, news). view: list, filtered
	// (what Naota Core kept quiet) or filter (its settings). menu: the filter menu is open. pop: the
	// notice whose "..." menu is open. xemDaDoc: the "Show N read" link, for this opening only.
	// an: news ids hidden on this device.
	var state = {
		items: [],
		read: new Set(),
		loadedAt: 0,
		loading: false,
		thu: [],
		thuChuaDoc: 0,
		f: 'all',
		view: 'list',
		menu: false,
		pop: null,
		note: {},
		policy: null,
		xemDaDoc: false,
		an: new Set(),
		flash: '',
	};

	function elementById(id) {
		return document.getElementById(id);
	}

	// Dates follow the language picked in the dashboard, not a fixed "vi-VN".
	function locale() {
		return (window.NaotaI18n && NaotaI18n.locale()) || 'vi-VN';
	}

	function escapeHtml(value) {
		var text = String(value == null ? '' : value);
		return text.replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
	}

	function httpLinkOnly(value) {
		var link = String(value || '').trim();
		return /^https?:\/\//i.test(link) ? link : '';
	}

	function postJson(url, body) {
		return fetch(url, {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body),
		});
	}

	// ---------- news read state ----------

	function readIdSet(key) {
		try {
			var saved = JSON.parse(localStorage.getItem(key) || '[]');
			return new Set(Array.isArray(saved) ? saved.map(String) : []);
		} catch (e) {
			return new Set();
		}
	}

	function writeIdSet(key, ids) {
		try {
			localStorage.setItem(key, JSON.stringify(Array.from(ids).slice(-REMEMBERED_IDS)));
		} catch (e) {}
	}

	function sendNewsRead(body) {
		try {
			return postJson('/notifications/read', body)
				.then((reply) => reply.json())
				.catch(function () {});
		} catch (e) {
			return Promise.resolve();
		}
	}

	// Save the read set here, and tell the server about `freshIds` so every device agrees.
	function persistRead(freshIds) {
		writeIdSet(READ_KEY, state.read);
		if (freshIds && freshIds.length) sendNewsRead({ ids: freshIds });
	}

	function mergeServerRead(data) {
		var remote = new Set(((data && data.read) || []).map(String));
		var localOnly = Array.from(state.read).filter((id) => !remote.has(id));
		remote.forEach((id) => state.read.add(id));
		state.serverInit = !!(data && data.initialized);
		var seededHereOnly = !state.serverInit && localStorage.getItem(INIT_KEY) === '1';
		if (localOnly.length || seededHereOnly) {
			state.serverInit = true;
			sendNewsRead({ ids: localOnly, initialized: true });
		}
	}

	// Fetched once per page: the account's read set, merged with what this browser held before.
	var serverReadSync = null;
	function syncNewsRead() {
		if (!serverReadSync) {
			serverReadSync = fetch('/notifications/read', { cache: 'no-store' })
				.then((reply) => reply.json())
				.then(mergeServerRead)
				.catch(function () {});
		}
		return serverReadSync;
	}

	// Only high priority news starts unread, and for releases only the current or a newer one.
	function startsUnread(item) {
		if (item.priority !== 'high') return false;
		return item.kind !== 'update' || item.is_current || item.update_available;
	}

	// The very first opening would otherwise turn the whole release history into hundreds of unread rows.
	function seedFirstRun(items) {
		try {
			if (state.serverInit || localStorage.getItem(INIT_KEY) === '1') return;
			items
				.filter((item) => !startsUnread(item))
				.forEach((item) => state.read.add(String(item.id)));
			localStorage.setItem(INIT_KEY, '1');
			state.serverInit = true;
			persistRead();
			sendNewsRead({ ids: Array.from(state.read), initialized: true });
		} catch (e) {}
	}

	// A release that is already installed is never unread. Releases can land between "Read all" and an
	// upgrade; the owner then installs exactly those, and a bell still nagging about them is noise.
	function isUnreadNews(item) {
		if (item.kind === 'update' && item.installed) return false;
		return !state.read.has(String(item.id));
	}

	function unreadNews() {
		return state.items.filter(isUnreadNews);
	}

	function markNewsRead(id) {
		var key = String(id);
		var fresh = !state.read.has(key);
		state.read.add(key);
		persistRead(fresh ? [key] : null);
		redraw();
	}

	// The X of a news card: counts as read and never shows on this device again.
	function hideNews(id) {
		var key = String(id);
		var fresh = !state.read.has(key);
		state.read.add(key);
		state.an.add(key);
		writeIdSet(HIDE_KEY, state.an);
		persistRead(fresh ? [key] : null);
		redraw();
	}

	// ---------- kinds and counts ----------

	function categoryOf(x) {
		if (x.source === 'mytask' || x.source === 'habit' || x.group === 'reminder') return 'remind';
		if (OWNER_GROUPS[x.group] || x.level === 'urgent') return 'need';
		if (x.channel === 'store:updates' || x.group === 'update') return 'news';
		return 'done';
	}

	function countsIn(x, filter) {
		return !x.read && !x.filtered && categoryOf(x) === filter;
	}

	// Unread notices of one kind; "all" is the number on the bell.
	function unreadOf(filter) {
		var newsCount = filter === 'all' || filter === 'news' ? unreadNews().length : 0;
		if (filter === 'all') return newsCount + state.thuChuaDoc;
		var inboxCount = state.thu.filter((x) => countsIn(x, filter)).length;
		return newsCount + inboxCount;
	}

	function dropInboxUnread(count) {
		state.thuChuaDoc = Math.max(0, state.thuChuaDoc - count);
	}

	// "Read all" reads what the current filter shows: everything, or just the chosen kind.
	function readAllShown() {
		state.xemDaDoc = false;
		var filter = state.f;
		var before = unreadOf(filter);
		if (filter === 'all') {
			var inboxHasUnread = state.thuChuaDoc || state.thu.some((x) => !x.read);
			if (inboxHasUnread) {
				state.thu.forEach(function (x) {
					x.read = true;
				});
				state.thuChuaDoc = 0;
				sendInboxRead({ all: true }).then(redraw);
			}
		} else {
			var ids = [];
			state.thu.forEach(function (x) {
				if (countsIn(x, filter)) {
					x.read = true;
					ids.push(x.id);
				}
			});
			if (ids.length) {
				dropInboxUnread(ids.length);
				sendInboxRead({ ids: ids }).then(redraw);
			}
		}
		if ((filter === 'all' || filter === 'news') && unreadNews().length) {
			state.items.forEach((item) => state.read.add(String(item.id)));
			persistRead();
			sendNewsRead({ all: true });
		}
		state.flash = window.t('noti.read_done', { count: before });
		redraw();
	}

	function markInboxRead(item) {
		if (!item.read) {
			item.read = true;
			dropInboxUnread(1);
		}
		sendInboxRead({ id: item.id }).then(redraw);
		redraw();
	}

	function showChangelog() {
		hidePanel();
		try {
			if (window.Alpine && Alpine.store('nav')) Alpine.store('nav').go('logs');
		} catch (e) {}
	}

	function openNewsItem(item) {
		markNewsRead(item.id);
		var cta = item.cta;
		var action = item.action || (cta && cta.action);
		var link = httpLinkOnly(cta && cta.url);
		if (link) {
			window.open(link, '_blank', 'noopener');
			return;
		}
		if (item.kind === 'update' || action === 'changelog') showChangelog();
	}

	// ---------- the private inbox ----------

	function timeLabel(ts) {
		var when = new Date((Number(ts) || 0) * 1000);
		if (!ts || isNaN(when.getTime())) return '';
		var seconds = (Date.now() - when.getTime()) / 1000;
		if (seconds < 60) return window.t('noti.ago_now');
		if (seconds < 3600) return window.t('noti.ago_min', { count: Math.floor(seconds / 60) });
		if (seconds < 86400) return window.t('noti.ago_hour', { count: Math.floor(seconds / 3600) });
		var day = when.toLocaleDateString(locale(), { day: '2-digit', month: '2-digit' });
		var clock = when.toLocaleTimeString(locale(), { hour: '2-digit', minute: '2-digit' });
		return day + ' ' + clock;
	}

	// False only when we know for sure: the inbox has loaded and either nothing is unread, or all unread
	// items are in the list we hold and none belongs to this chat.
	function mayHaveUnreadFor(sid) {
		if (!state.thuTai) return true;
		if (!state.thuChuaDoc) return false;
		var pending = (state.thu || []).filter((x) => x && !x.read);
		if (pending.length < state.thuChuaDoc) return true;
		return pending.some((x) => x.session_id === sid);
	}

	async function sendInboxRead(body) {
		try {
			var reply = await (await postJson('/inbox/read', body)).json();
			if (typeof reply.unread === 'number') state.thuChuaDoc = reply.unread;
		} catch (e) {}
	}

	// The chat a notice belongs to, written by the server as "agent:<slug>" or "workflow:<slug>". Older
	// notices have no such channel, give null and open the way they always did.
	function partnerOf(item) {
		var channel = String((item && item.channel) || '');
		var found = /^(agent|workflow):(.+)$/.exec(channel);
		if (!found) return null;
		return { kind: found[1], slug: found[2] };
	}

	// A notice of another brain moves the dashboard to that brain first (on this click only, never when
	// a report arrives), so the chat opens where it belongs. True when the picker changed.
	function switchBrainFor(item) {
		var canLook = typeof document !== 'undefined' && document.getElementById;
		var picker = canLook ? document.getElementById('graphSource') : null;
		var wanted = item && item.brain_ui;
		if (!picker || !wanted || picker.value === wanted) return false;
		var known = Array.prototype.some.call(
			picker.options || [],
			(option) => option.value === wanted,
		);
		if (!known) return false;
		picker.value = wanted;
		picker.dispatchEvent(new Event('change'));
		return true;
	}

	function afterBrainSwitch(item, fn) {
		if (switchBrainFor(item)) setTimeout(fn, BRAIN_SWITCH_WAIT_MS);
		else fn();
	}

	// Run `fn` once the lazy group is there (nap-cham.js), or straight away when there is no loader.
	function whenLoaded(group, fn) {
		if (window.NaotaNapCham) window.NaotaNapCham.goi(group, fn);
		else fn();
	}

	// A click goes back to the chat that asked: its whole context is there, and opening a new chat would
	// mean telling the story again. Notices with no chat of their own are copied into Naota Core.
	function openInboxItem(item) {
		item.read = true;
		sendInboxRead({ id: item.id }).then(redraw);
		// "Store has updates" opens the Store on the group of packs that can be updated.
		if (item.channel === 'store:updates' && (window.NaotaPacks || window.NaotaNapCham)) {
			hidePanel();
			whenLoaded('packs', function () {
				if (window.NaotaPacks && window.NaotaPacks.moKho) {
					window.NaotaPacks.moKho('all', '', '', '', true);
				}
			});
			return;
		}
		// A bot asking for a human opens that customer's chat.
		var customer = /^chatbot-chat:([1-9][0-9]{0,11})$/.exec(String(item.channel || ''));
		if (customer && window.NaotaOpenConv) {
			hidePanel();
			window.NaotaOpenConv(+customer[1]);
			return;
		}
		// A reminder from the Tasks page's "Mine" opens that task, in its own brain.
		var task = taskRefOf(item);
		if (task) {
			hidePanel();
			afterBrainSwitch(item, () => openOwnerTask(task));
			return;
		}
		hidePanel();
		if (!item.session_id) {
			askCore('inbox', item.id);
			return;
		}
		afterBrainSwitch(item, () => openInboxChat(item));
	}

	// `dedup` looks like "appt|task|habit:<task id>:<day>" (my_tasks.py). The morning list has no id and
	// just opens the page.
	function taskRefOf(item) {
		if (!item || (item.source !== 'mytask' && item.source !== 'habit')) return null;
		var match = /^(?:appt|task|habit):([\w.-]{1,80}):/.exec(String(item.dedup || ''));
		return { id: match ? 'm:' + match[1] : '' };
	}

	// Call `attempt` until it returns true, at most `limit` times, `delayMs` apart.
	function keepTrying(attempt, limit, delayMs) {
		var made = 0;
		(function tick() {
			if (attempt()) return;
			made += 1;
			if (made < limit) setTimeout(tick, delayMs);
		})();
	}

	function openOwnerTask(ref) {
		try {
			Alpine.store('nav').go('tasks');
		} catch (e) {
			return;
		}
		if (!ref || !ref.id) return;
		// tasks.js loads lazily, so wait until it says its data is in.
		keepTrying(
			function () {
				var tasks = window.NaotaTasks;
				var ready = tasks && typeof tasks.ready === 'function' && tasks.ready();
				if (!ready || typeof tasks.openItem !== 'function') return false;
				try {
					tasks.openItem(ref.id);
				} catch (e) {}
				return true;
			},
			150,
			100,
		);
	}

	function openInboxChat(item) {
		// A team notice ("team:<id>", e.g. a blocked team job) opens that team on the Teams page, where the
		// fix is. In the main chat, the next message would land in the team chat with no author.
		var team = /^team:(.+)$/.exec(String(item.channel || ''));
		if (team && !window.NaotaTeams && window.NaotaNapCham) {
			var waitingTeam = team[1];
			window.NaotaNapCham.goi(['congviec', 'teams'], function () {
				if (window.NaotaTeams && window.NaotaTeams.open) window.NaotaTeams.open(waitingTeam);
			});
			return;
		}
		if (team && window.NaotaTeams && window.NaotaTeams.open) {
			var teamId = team[1];
			try {
				window.NaotaTeams.open(teamId);
				return;
			} catch (e) {}
		}
		var showInChat = function () {
			try {
				var nav = window.Alpine && Alpine.store('nav');
				if (nav && nav.active !== 'home' && nav.active !== 'chat') nav.go('home');
			} catch (e) {}
			try {
				if (window.NaotaSessions) window.NaotaSessions.open(item.session_id);
			} catch (e) {}
		};
		// An agent or workflow chat belongs on the partners page. Dropped into the main chat, the owner sees
		// a chat they cannot place and their next message goes to that partner.
		var partner = partnerOf(item);
		if (partner && (window.NaotaWorkspace || window.NaotaNapCham)) {
			whenLoaded('congviec', function () {
				try {
					if (window.NaotaWorkspace && window.NaotaWorkspace.openCommand) {
						window.NaotaWorkspace.openCommand(partner.kind, partner.slug, item.session_id);
						return;
					}
				} catch (e) {}
				showInChat();
			});
			return;
		}
		showInChat();
	}

	// The notice is copied, with its source and time, into this person's Naota Core chat, which then
	// opens. The shared notice itself is left untouched.
	async function askCore(src, id) {
		var brain = 'brain';
		try {
			if (window.NaotaSessions && window.NaotaSessions.brain) {
				brain = window.NaotaSessions.brain() || 'brain';
			}
		} catch (e) {}
		try {
			var reply = await postJson('/naota-core/cite', { source: src, id: id, brain: brain });
			var cited = await reply.json();
			if (!cited || !cited.id) return;
			hidePanel();
			whenLoaded('congviec', function () {
				if (window.NaotaWorkspace && window.NaotaWorkspace.openCommand) {
					window.NaotaWorkspace.openCommand('agent', 'naota-core', cited.id);
				}
			});
		} catch (e) {}
	}

	async function sendReaction(item, axis) {
		var current = item.reaction || {};
		// Pressing the lit button again takes the reaction back.
		var body = { id: item.id, value: '', axis: current.axis === axis ? '' : axis };
		try {
			var reply = await (await postJson('/inbox/react', body)).json();
			if (!reply || !reply.ok) {
				state.note[item.id] = (reply && reply.error) || window.t('noti.react_err');
				redraw();
				return;
			}
			item.reaction = reply.reaction || null;
			state.note[item.id] = [window.t('noti.react_saved')].concat(reply.messages || []).join(' ');
			state.policy = null;
			// "Not needed" also reads the notice, so its card leaves the list now, and what Naota Core
			// learned is shown above the list instead.
			if (body.axis === 'not_needed') {
				state.flash = state.note[item.id];
				delete state.note[item.id];
				if (!item.read) {
					item.read = true;
					dropInboxUnread(1);
					sendInboxRead({ id: item.id }).then(redraw);
				}
			}
			redraw();
		} catch (e) {
			state.note[item.id] = window.t('noti.react_err');
			redraw();
		}
	}

	// A markdown link keeps only its words ("[Naota K8](https://...)" becomes "Naota K8"), an image its
	// alt text. The server strips links from new notices; this covers older ones, including titles cut at
	// 120 characters in the middle of a URL, where the closing bracket is missing.
	function linkWords(s) {
		return String(s || '').replace(/!?\[([^\]\n]+)\]\((?:[^)\s]*\)|[^)\s]*$)/g, '$1');
	}

	// The line under a card's title: the server's one-line summary, or else the text minus the title it
	// opens with. A line that only repeats the title gives "" so the card shows one line, not two.
	function secondLine(item) {
		// Letters and digits only, lower case, so "- **Check ...**" still matches the title "Check ...".
		function squash(text) {
			return linkWords(text)
				.toLowerCase()
				.replace(/[^\p{L}\p{N}]+/gu, '');
		}
		var title = squash(item.title);
		function repeatsTitle(line) {
			var bare = squash(line);
			if (!bare || !title) return false;
			return bare.indexOf(title) === 0 || title.indexOf(bare) === 0;
		}
		if (item.summary) return repeatsTitle(item.summary) ? '' : linkWords(item.summary);
		var text = String(item.body || '').trim();
		// The title is the first line cut at 120 characters: drop that whole line, so its cut-off tail never
		// stands as a line of its own.
		var cut = text.indexOf('\n');
		var firstLine = cut < 0 ? text : text.slice(0, cut);
		if (repeatsTitle(firstLine)) text = cut < 0 ? '' : text.slice(cut + 1).trim();
		return linkWords(text.replace(/\*\*|__|`/g, ''));
	}

	// X on an inbox card removes it from the queue on every device (/inbox/delete). The card goes at once;
	// if the delete fails, the next load brings it back.
	async function deleteInboxItem(item) {
		state.thu = state.thu.filter((x) => x !== item);
		if (!item.read) dropInboxUnread(1);
		redraw();
		try {
			var reply = await (await postJson('/inbox/delete', { id: item.id })).json();
			if (reply && typeof reply.unread === 'number') {
				state.thuChuaDoc = reply.unread;
				redraw();
			}
		} catch (e) {
			loadInbox();
		}
	}

	function closeExtras() {
		state.menu = false;
		state.pop = null;
		state.xemDaDoc = false;
		state.limit = 0;
	}

	function chooseFilter(f) {
		state.f = FILTERS.indexOf(f) >= 0 ? f : 'all';
		state.view = 'list';
		closeExtras();
		state.flash = '';
		try {
			localStorage.setItem(FILTER_KEY, state.f);
		} catch (e) {}
		redraw();
	}

	function chooseView(view) {
		state.view = view;
		closeExtras();
		redraw();
	}

	// What bell-panel.js draws with. It loads lazily (nap-cham.js group "bellpanel").
	var PANEL = {
		state: state,
		esc: escapeHtml,
		thoiGian: timeLabel,
		plainLinks: linkWords,
		dongPhu: secondLine,
		chuaDoc: isUnreadNews,
		catOf: categoryOf,
		unreadOf: unreadOf,
		moThu: openInboxItem,
		openItem: openNewsItem,
		readInboxItem: markInboxRead,
		markRead: markNewsRead,
		anTin: hideNews,
		xoaThu: deleteInboxItem,
		guiPhanHoi: sendReaction,
		setFilter: chooseFilter,
		setView: chooseView,
		render: () => redraw(),
	};

	function redraw() {
		var trigger = elementById('notificationTrigger');
		var badge = elementById('notificationBadge');
		if (!trigger || !badge) return;
		// The red dot counts both feeds: unread private notices plus unread news.
		var total = unreadNews().length + state.thuChuaDoc;
		var label = total > 99 ? '99+' : String(total);
		trigger.classList.toggle('has-unread', total > 0);
		badge.hidden = total === 0;
		badge.textContent = label;
		var count = elementById('notificationCount');
		if (count) {
			count.hidden = total === 0;
			count.textContent = label;
		}
		var panel = elementById('notificationPanel');
		if (!panel || panel.hidden) return;
		if (window.NaotaBellPanel) {
			window.NaotaBellPanel.draw(PANEL);
			return;
		}
		if (!window.NaotaNapCham) return;
		window.NaotaNapCham.cho('bellpanel').then(function () {
			if (window.NaotaBellPanel) {
				redraw();
				return;
			}
			// bell-panel.js failed to load: say so rather than "Loading" forever.
			var list = elementById('notificationList');
			if (list) {
				list.innerHTML =
					'<div class="noti-empty">' + escapeHtml(window.t('noti.load_fail')) + '</div>';
			}
		});
	}

	// The inbox loads on its own and more often than the news: a notice is something that just happened,
	// while the changelog changes every half hour or so. One shared rhythm would either delay notices or
	// ask GitHub far too often.
	async function loadInbox() {
		try {
			var data = await (await fetch('/inbox?limit=40', { cache: 'no-store' })).json();
			state.thu = Array.isArray(data.items) ? data.items : [];
			state.thuChuaDoc = Number(data.unread) || 0;
			state.thuTai = true;
			redraw();
			// The header status line (status-line.js) is lazy: ask for it now that there is something to show.
			if (window.NaotaNapCham) window.NaotaNapCham.cho('statusline');
			try {
				window.dispatchEvent(new CustomEvent('naota:inbox', { detail: { items: state.thu } }));
			} catch (e) {}
		} catch (e) {}
	}

	async function loadAll(force) {
		loadInbox();
		if (state.loading) return;
		if (!force && Date.now() - state.loadedAt < 300000) return;
		state.loading = true;
		try {
			var response = await fetch('/notifications', { cache: 'no-store' });
			if (!response.ok) throw new Error('HTTP ' + response.status);
			var feed = await response.json();
			state.items = Array.isArray(feed.items) ? feed.items : [];
			state.loadedAt = Date.now();
			await syncNewsRead();
			seedFirstRun(state.items);
			redraw();
		} catch (e) {
			// The news did not load. The inbox still shows, and the next opening tries again.
		} finally {
			state.loading = false;
		}
	}

	function showPanel() {
		var panel = elementById('notificationPanel');
		var shade = elementById('notificationShade');
		var trigger = elementById('notificationTrigger');
		if (!panel || !trigger) return;
		panel.hidden = false;
		panel.setAttribute('aria-hidden', 'false');
		if (shade) shade.hidden = false;
		trigger.setAttribute('aria-expanded', 'true');
		redraw();
		loadAll(false);
		drawPushBox();
	}

	function hidePanel() {
		state.flash = '';
		closeExtras();
		var panel = elementById('notificationPanel');
		var shade = elementById('notificationShade');
		var trigger = elementById('notificationTrigger');
		if (panel) {
			panel.hidden = true;
			panel.setAttribute('aria-hidden', 'true');
		}
		if (shade) shade.hidden = true;
		if (trigger) trigger.setAttribute('aria-expanded', 'false');
	}

	// ---------- push notification switch ----------

	// One per-account push setting behind a checkbox: shown only while push is on, wired once.
	async function wirePushSetting(rowId, boxId, visible, isChecked, toData) {
		var row = elementById(rowId);
		var box = elementById(boxId);
		if (!row || !box) return;
		row.hidden = !visible;
		if (box.dataset.wired) return;
		box.dataset.wired = '1';
		try {
			// Shares the start-up read of /settings (fetch-gop.js); a save clears it.
			var settings = await (await fetch('/settings')).json();
			box.checked = !!(settings.push && isChecked(settings.push));
		} catch (e) {}
		box.addEventListener('change', function () {
			var form = new FormData();
			form.append('section', 'push');
			form.append('data', JSON.stringify(toData(box.checked)));
			fetch('/settings', { method: 'POST', body: form }).catch(function () {});
		});
	}

	// `errorText`: when switching just failed, the reason stays on screen. Redrawing the default note
	// over it made a failed "Turn on" look exactly like a click that never happened.
	async function drawPushBox(errorText) {
		var box = elementById('notificationPush');
		var toggle = elementById('notificationPushToggle');
		var note = elementById('notificationPushNote');
		var testButton = elementById('notificationPushTest');
		if (!box || !toggle || !window.NaotaPush) return;
		box.hidden = false;
		if (!NaotaPush.batDuoc()) {
			// Push cannot work here: hide the button and say why, rather than a button that never works.
			toggle.hidden = true;
			if (testButton) testButton.hidden = true;
			if (note) note.textContent = errorText || NaotaPush.lyDo();
			return;
		}
		toggle.hidden = false;
		var on = await NaotaPush.dangBat();
		// Hide the message text in the push preview.
		await wirePushSetting(
			'notificationPushHideRow',
			'notificationPushHide',
			on,
			(push) => push.preview === 'hidden',
			(checked) => ({ preview: checked ? 'hidden' : 'full' }),
		);
		// Ring for every dashboard answer while the owner is not looking at that chat.
		await wirePushSetting(
			'notificationPushEveryRow',
			'notificationPushEvery',
			on,
			(push) => push.turn_done === 'all',
			(checked) => ({ turn_done: checked ? 'all' : 'long' }),
		);
		toggle.textContent = on ? window.t('noti.push_off') : window.t('noti.push_on');
		toggle.classList.toggle('primary', !on);
		if (testButton) testButton.hidden = !on;
		if (note) {
			note.textContent =
				errorText || (on ? window.t('noti.push_on_here') : window.t('noti.push_note'));
			note.classList.toggle('loi', !!errorText);
		}
		if (errorText || !on) return;
		// The switch is per device, so "on here" says nothing about the phone. Name how many devices the
		// server pushes to, and which one is failing.
		var devices = await NaotaPush.thietBi();
		if (!note || !devices.length) return;
		var failing = devices.filter((device) => device.lan_cuoi && !device.ok_lan_cuoi);
		if (failing.length) {
			note.textContent = window.t('noti.push_dev_err', {
				count: devices.length,
				dv: failing[0].dich_vu,
				loi: String(failing[0].loi_lan_cuoi || '').slice(0, 80),
			});
			note.classList.add('loi');
		} else {
			note.textContent = window.t('noti.push_dev_ok', { count: devices.length });
			note.classList.remove('loi');
		}
	}

	function wirePushButtons() {
		var toggle = elementById('notificationPushToggle');
		var note = elementById('notificationPushNote');
		var testButton = elementById('notificationPushTest');
		if (toggle) {
			toggle.addEventListener('click', async function () {
				if (!window.NaotaPush) return;
				toggle.disabled = true;
				var wasOn = await NaotaPush.dangBat();
				var result = wasOn ? await NaotaPush.tat() : await NaotaPush.bat();
				toggle.disabled = false;
				await drawPushBox(result.ok ? '' : result.error || window.t('noti.push_err'));
			});
		}
		if (testButton) {
			testButton.addEventListener('click', async function () {
				testButton.disabled = true;
				var result = await NaotaPush.thu();
				testButton.disabled = false;
				if (!note) return;
				// Say how many devices got it: "sent" is true but useless when only the desktop rang.
				note.textContent = result.ok
					? window.t('noti.push_test_ok', { count: result.so || 1 })
					: result.error || window.t('noti.push_test_err');
				note.classList.toggle('loi', !result.ok);
			});
		}
	}

	// ---------- start-up and links from push ----------

	// Links from a push: /?mo_phien=<chat id> opens that chat, /?mo_thu=<id> opens that notice. The
	// parameters are dropped from the address so a reload does not open them again.
	function openFromAddress() {
		try {
			var params = new URLSearchParams(location.search);
			var sid = params.get('mo_phien');
			if (sid) {
				history.replaceState(null, '', location.pathname);
				setTimeout(() => openChatById(sid), 1200);
			}
			var noticeId = params.get('mo_thu');
			if (noticeId) {
				history.replaceState(null, '', location.pathname);
				setTimeout(() => openNoticeById(noticeId), 1200);
			}
		} catch (e) {}
	}

	function start() {
		var trigger = elementById('notificationTrigger');
		if (!trigger) return;
		state.read = readIdSet(READ_KEY);
		state.an = readIdSet(HIDE_KEY);
		syncNewsRead().then(redraw);
		try {
			state.f = localStorage.getItem(FILTER_KEY) || 'all';
		} catch (e) {}
		trigger.addEventListener('click', function () {
			if (elementById('notificationPanel').hidden) showPanel();
			else hidePanel();
		});
		var clicks = [
			['notificationClose', hidePanel],
			['notificationShade', hidePanel],
			['notificationReadAll', readAllShown],
			['notificationRefresh', () => loadAll(true)],
			['notificationOpenUpdates', showChangelog],
		];
		clicks.forEach((pair) => elementById(pair[0]).addEventListener('click', pair[1]));
		wirePushButtons();
		drawPushBox();
		document.addEventListener('keydown', function (event) {
			if (event.key === 'Escape') hidePanel();
		});
		document.addEventListener('visibilitychange', function () {
			if (!document.hidden) loadAll(false);
		});
		loadAll(true);
		openFromAddress();
	}

	// A "Naota has answered" push opens its chat; on a cold start the chat code may still be loading.
	function openChatById(sid) {
		keepTrying(
			function () {
				if (!window.NaotaSessions || !window.NaotaSessions.open) return false;
				try {
					window.NaotaSessions.open(sid);
				} catch (e) {}
				return true;
			},
			40,
			250,
		);
	}

	async function openNoticeById(id) {
		await loadInbox();
		var wanted = String(id);
		var found = state.thu.find((x) => String(x.id) === wanted);
		if (found) openInboxItem(found);
		else showPanel();
	}

	function linkParam(url, name) {
		try {
			return new URL(url, location.origin).searchParams.get(name) || '';
		} catch (e) {
			return '';
		}
	}

	// For the rest of the app: app.js calls refresh() when the WebSocket reports a new notice, push.js
	// calls moTu() when the owner taps a system notification.
	window.NaotaInbox = {
		refresh() {
			loadInbox();
		},
		// The notices of the open chat count as read, or one result would be counted twice. Skipped when the
		// list we hold says this chat has nothing unread: a chat switch used to cost two round trips.
		docPhien(sid) {
			if (!sid) return;
			if (!mayHaveUnreadFor(sid)) return;
			sendInboxRead({ session_id: sid }).then(() => loadInbox());
		},
		// Used by the header status line (status-line.js).
		open() {
			state.f = 'all';
			state.view = 'list';
			showPanel();
		},
		items: () => (state.thuTai ? state.thu : null),
		isOpen() {
			var panel = elementById('notificationPanel');
			return !!(panel && !panel.hidden);
		},
		openItem(id) {
			openNoticeById(id);
		},
		openTask(id, brainUi) {
			var ref = { id: id ? 'm:' + id : '' };
			afterBrainSwitch({ brain_ui: brainUi }, () => openOwnerTask(ref));
		},
		lines(item) {
			return {
				title: linkWords(item && item.title) || window.t('noti.msg_title'),
				sub: item ? secondLine(item) : '',
			};
		},
		moTu(url) {
			var sid = linkParam(url, 'mo_phien');
			if (sid) {
				openChatById(sid);
				return;
			}
			var id = linkParam(url, 'mo_thu');
			if (id && id !== 'test') openNoticeById(id);
			else showPanel();
		},
	};

	// The dictionary arrives later (i18n/index.js fires "naota:i18n" once loaded), and the language can
	// change at any time: redraw the cards, and the push box when it shows.
	window.addEventListener('naota:i18n', function () {
		redraw();
		var box = elementById('notificationPush');
		if (box && !box.hidden) drawPushBox();
	});

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
	else start();
})();
