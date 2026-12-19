// Conversations page: the customer inbox, the channel accounts and the A.I. staff in one place.
// Tabs: Conversations (every customer chat from every channel, read, take over and answer here
// when the channel can send), Bot (bots from chatbots.js plus the accounts that still have no bot),
// Channels and Stats (drawn by inbox-channels.js and inbox-stats.js from the context given below).
// Channel accounts are filtered by the open brain; a switch shows every brain to find a misplaced one.
// Rule: nothing here branches on a channel id. Logos, labels and abilities come from the server's
// channel list, so a channel added server side draws here with no change.
// This is not the owner's bell (notifications.js): that is background results, this is customer talk.
// Own prefixes: .ht-*, ht.* keys, window.NaotaConversations.
(function () {
	'use strict';
	// Secret inputs are plain text masked by CSS ([data-secret] in style.css), not type=password.
	var SECRET = 'type="text" data-secret autocomplete="off" autocapitalize="off" spellcheck="false"';

	// The brain on screen, read the same way chatbots.js reads it so both tabs agree.
	function brain() {
		try {
			return (window.currentBrainPath && window.currentBrainPath()) || 'brain';
		} catch (err) {
			return 'brain';
		}
	}

	// Brains as listed by the app's own brain picker (#graphSource). The key comes from that picker,
	// so asking /brains instead could give keys that match no brain anyone can open.
	function listBrains() {
		var picker = document.getElementById('graphSource');
		var brains = [];
		if (!picker) return brains;
		[].forEach.call(picker.options, function (option) {
			var key = option.value.indexOf('path:') === 0 ? option.value.slice(5) : 'brain';
			// Prefer data-brain-name (the bare folder name); the visible label carries a note count suffix.
			var label =
				(option.dataset && (option.dataset.brainLabel || option.dataset.brainName)) ||
				(option.textContent || '').trim().replace(/\s*·\s*\d+\+?$/, '');
			if (
				!brains.some(function (known) {
					return known.v === key;
				})
			)
				brains.push({ v: key, ten: label || key });
		});
		return brains;
	}

	// Turn a brain key (a path, or the legacy "brain") into a readable name: picker label first,
	// then the last path segment, then the raw key.
	function brainLabel(key) {
		if (!key) return '';
		var found = listBrains().filter(function (entry) {
			return entry.v === key;
		})[0];
		if (found) return found.ten;
		var parts = String(key)
			.replace(/[\\/]+$/, '')
			.split(/[\\/]/);
		return parts[parts.length - 1] || String(key);
	}

	var TICK_MS = 5000; // fires often; a reload only runs when an event waits or the safety time is due
	// The list and the open chat reload when the server pushes conversations_changed
	// (server/inbox_live.py). The tick adds a slow safety refresh for time based changes and
	// falls back to plain polling while the socket is down.
	var SAFETY_MS = 60000; // safety refresh period while the socket is connected
	var MERGE_WINDOW_MS = 1500; // events inside this window share one reload
	var HUNG_RELOAD_MS = 30000; // after this a reload counts as hung and stops blocking the next
	var LIST_PAGE = 40; // chats per list page; scrolling to the end fetches the next page
	var MAX_TICK_ROWS = 200; // the tick refreshes at most this many top rows; rows loaded deeper stay as they are
	var MSG_PAGE = 40; // messages per fetch: newest page on open, one older page per scroll to the top
	// Four tabs; the retired id "chatbot" (console.js, notices, bookmarks) maps to "bot".
	var TABS = ['inbox', 'bot', 'kenh', 'thongke'];
	var LEGACY_TABS = { chatbot: 'bot' };
	function normalizeTab(raw) {
		return LEGACY_TABS[raw] || raw;
	}
	var _host = null,
		_timer = null,
		_tab = 'inbox';
	var _items = [],
		_stats = {},
		_listSig = '';
	var _channelFilter = '',
		_botFilter = '',
		_q = '';
	var _pendingByConv = {}; // chat id -> files queued with the + button, not sent yet
	var MAX_FILE = 25 * 1024 * 1024; // upload cap, same as MAX_SENT_FILE in routes/conversations.py
	// Comment threads. _privFor: the comment whose private first message is being written;
	// _cmtReply: the comment a public reply will sit under. Both {conv, mid, cid, name, text}, one at a time.
	var _privFor = null;
	var _cmtReply = null;
	// Unsent words of boxes not on screen, keyed "<chat>:pub" or "<chat>:priv:<comment>".
	var _boxText = {};
	function boxKeyOf(conv) {
		var priv = privOn(conv);
		return (conv && conv.id) + (priv ? ':priv:' + priv.cid : ':pub');
	}
	// After a send, clear the words from wherever that box lives now, but only if they are
	// still exactly what went out, so anything typed meanwhile survives.
	function clearSent(boxKey, sentText) {
		var sentTrim = String(sentText || '').trim();
		if (!boxKey || !sentTrim) return;
		if (String(_boxText[boxKey] || '').trim() === sentTrim) delete _boxText[boxKey];
		var area = _host && _host.querySelector('.ht-thread .ib-cin textarea');
		if (area && area.getAttribute('data-box') === boxKey && area.value.trim() === sentTrim)
			area.value = '';
	}
	// Save the visible box before it is swapped for a loading line.
	function stashBox() {
		var area = _host && _host.querySelector('.ht-thread .ib-cin textarea');
		var boxAttr = area && area.getAttribute('data-box');
		if (boxAttr && area.value) _boxText[boxAttr] = area.value;
	}
	// Voice typing in the reply box. dictate.js listens; the state sits here because the box is
	// rebuilt on every redraw.
	var _dict = null,
		_dictState = 'idle',
		_dictBase = '',
		_dictLastHeard = '',
		_dictConv = 0,
		_dictSend = false;
	var _statusLoc = '',
		_typeLoc = ''; // status and type filters, persisted by NaotaConvFilters
	var _contactLoc = ''; // "1" keeps only chats with a phone number or email
	// Quick "who handles it" filter, ticked channel accounts and tag any/none sets; persisted
	// together with the other filters.
	var _who = 'you',
		_accs = [],
		_tagsAny = [],
		_tagsNone = [],
		_whoCounts = null;
	var _when = null,
		_lastBy = '',
		_pinned = ''; // Filter menu: last message time, last author, pinned only
	var _pick = false,
		_pickerQuery = '',
		_fm = false,
		_filterMenuTab = 'time'; // picker open, picker search, filter menu open, filter menu section
	var _wm = false; // "who" dropdown open
	// Info panel open state, remembered per browser; closed by default to give the chat room.
	var INFO_KEY = 'naota_ib_info';
	var _info = (function () {
		try {
			return localStorage.getItem(INFO_KEY) === '1';
		} catch (err) {
			return false;
		}
	})();
	// Right panel tab: "info" or "agent" (talk to the bot's agent about this customer,
	// inbox-agent-chat.js). Lives for the visit only.
	var _infoTab = 'info';
	var _msheet = false; // phone sheet for choosing who replies
	var _aiBusy = ''; // ask | redo | send | now while the A.I. drafts or a draft is going out
	// Progress of an A.I. draft and the one second timer that moves the stage line and the
	// seconds without a full redraw.
	var _aiWork = null; // {stage, start, order, conv}
	var _aiTimer = null;
	var _draftEdit = null; // {ts, text}: edits to the waiting draft, survive redraws
	var _draftLearn = null; // {ts, on}: the "learn this reply" tick, survives redraws
	var _noteEdit = null; // {id, text}: Info panel note being typed
	var _ctEdit = null; // {id, f, text, busy}: phone or email being edited
	var _toastTimer = null;
	var _tags = []; // owner's tags [{id, name, color, count}] from the list response
	var _tagPop = false,
		_tagEdit = 0,
		_newTagColor = 'green',
		_tagErr = ''; // tag picker: open, tag in edit, colour for a new tag, last error
	var _facets = null,
		_botList = []; // counts for the dropdowns and the bots with chats, whole inbox
	var _chon = null; // id of the open chat
	var _msgs = [],
		_conv = null,
		_threadSig = '',
		_silence = null; // _silence: why the bot stayed quiet on the last customer message
	var _running = false; // whether the open chat's bot is running
	// Pins of the open chat (pin-bar.js): server list, full list open, open "..." menu, last drawn signature.
	var _pins = [],
		_pinsOpen = false,
		_pinMenu = '',
		_pinSig = null;
	var _listPages = 1,
		_listHasMore = false,
		_listLoading = false; // list paging: pages loaded, more available, page in flight
	var _olderLeft = false,
		_olderLoading = false,
		_headSig = ''; // thread: older messages left, older page in flight, head signature
	var _actNote = null; // {text, err}: result line of the last action, survives redraws
	// Recently opened chats, so reopening is instant and only asks for newer messages.
	// id -> {conv, msgs, conCu, silence, running}; _cacheOrder holds ids oldest first.
	var _threadCache = {},
		_cacheOrder = [];
	var _rowIds = null,
		_rowHtml = [],
		_rowFoot = ''; // last drawn list: row ids, row markup, footer
	var CACHE_CHAT = 30,
		CACHE_TIN = 60;
	var _channels = []; // channel types from the server (id, nhan, logo, kind, nang_luc...)
	var _accounts = []; // every channel account, one shape
	var _accountsSig = '';
	var _allBrains = false; // show accounts of every brain, not just the open one
	var _pendingOpen = null; // filter or tab to apply once the page opens from elsewhere
	var _sending = false;

	// Pass options such as {cls: "ic-spin"} through so spinners actually spin.
	var ic = function (name, options) {
		return window.ic ? window.ic(name, options) : '';
	};
	var spin = function () {
		return ic('loader', { cls: 'ic-spin' });
	};
	var locale = function () {
		return (window.NaotaI18n && NaotaI18n.locale()) || 'vi-VN';
	};

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch];
		});
	}
	function el(markup) {
		var holder = document.createElement('div');
		holder.innerHTML = markup.trim();
		return holder.firstChild;
	}
	// Info tip button (info-tip.js); without it (Node tests) the text renders inline.
	function infoBtn() {
		var info = typeof window !== 'undefined' && window.NaotaInfo;
		return info ? info.btn(window.t('info.more')) : '';
	}
	function infoBody(markup) {
		var info = typeof window !== 'undefined' && window.NaotaInfo;
		return info ? info.body(markup) : '<div class="info-body">' + markup + '</div>';
	}
	async function api(path, init) {
		var resp = await fetch(path, init || {});
		var body = null;
		try {
			body = await resp.json();
		} catch (err) {
			body = {};
		}
		if (!resp.ok || body.ok === false)
			throw new Error((body && body.error) || window.t('cb.loi_ma', { ma: resp.status }));
		return body;
	}
	function fd(fields) {
		var form = new FormData();
		Object.keys(fields || {}).forEach(function (field) {
			if (fields[field] != null) form.append(field, fields[field]);
		});
		return form;
	}
	// Cache Intl formatters per locale and shape; building one per call was the main cost of a redraw.
	var _timeFormatters = {};
	function timeFormatter(sameDay) {
		var cacheKey = locale() + (sameDay ? '|t' : '|d');
		return (
			_timeFormatters[cacheKey] ||
			(_timeFormatters[cacheKey] = new Intl.DateTimeFormat(
				locale(),
				sameDay
					? { hour: '2-digit', minute: '2-digit' }
					: { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' },
			))
		);
	}
	function timeLabel(stamp) {
		if (!stamp) return '';
		try {
			var when = new Date(stamp * 1000),
				now = new Date();
			var sameDay =
				when.getDate() === now.getDate() &&
				when.getMonth() === now.getMonth() &&
				when.getFullYear() === now.getFullYear();
			return timeFormatter(sameDay).format(when);
		} catch (err) {
			return '';
		}
	}

	// ---- channel types, read only from the server
	function channelOf(channelId) {
		for (var idx = 0; idx < _channels.length; idx++)
			if (_channels[idx].id === channelId) return _channels[idx];
		return { id: channelId || '', nhan: channelId || '', logo: '', kind: '', nang_luc: {} };
	}
	function channelLabel(channelId) {
		return channelOf(channelId).nhan || channelId || '';
	}
	function channelLogo(channelId, px) {
		var channel = channelOf(channelId);
		return window.Icons && Icons.kenh && channel.logo
			? Icons.kenh(channel.logo, { size: px || '13px' })
			: '';
	}
	function channelChip(channelId) {
		return (
			'<span class="ht-chip">' +
			channelLogo(channelId) +
			' ' +
			esc(channelLabel(channelId)) +
			'</span>'
		);
	}
	// Facebook comment threads use ids "cmt:<comment>" on the Messenger channel and get a square
	// comment badge so they never look private. Instagram: "ig:" is a DM, "igc:" a comment thread.
	// Every Threads chat is a public reply thread ("thc").
	function chatKind(conv) {
		if (conv && conv.channel === 'threads') return 'thc';
		if (!conv || conv.channel !== 'messenger') return '';
		var extId = String(conv.external_chat_id || '');
		return extId.indexOf('cmt:') === 0
			? 'fbc'
			: extId.indexOf('igc:') === 0
				? 'igc'
				: extId.indexOf('ig:') === 0
					? 'ig'
					: '';
	}
	function isComment(conv) {
		var kind = chatKind(conv);
		return kind === 'fbc' || kind === 'igc' || kind === 'thc';
	}
	// Card for the post a comment thread belongs to (metadata.post): picture and opening words,
	// linking to the post.
	function postPreviewHtml(conv) {
		var post = isComment(conv) && conv.metadata && conv.metadata.post;
		if (!post) return adPreviewHtml(conv);
		if (!(post.url || post.text || post.image)) return '';
		var link = /^https:\/\//.test(String(post.url || '')) ? String(post.url) : '';
		var image = /^https:\/\//.test(String(post.image || '')) ? String(post.image) : '';
		var cardBody =
			'<span class="ib-post-img">' +
			ic('file-text') +
			(image
				? '<img src="' + esc(image) + '" alt="" loading="lazy" referrerpolicy="no-referrer">'
				: '') +
			'</span>' +
			'<span class="ib-post-t"><small>' +
			esc(window.t('ht.post_under')) +
			'</small>' +
			'<span class="ib-post-x">' +
			esc(post.text || window.t('ht.post_open')) +
			'</span></span>' +
			(link ? '<span class="ib-post-go">' + ic('external-link') + '</span>' : '');
		return link
			? '<a class="ib-post" href="' +
					esc(link) +
					'" target="_blank" rel="noopener noreferrer" title="' +
					esc(window.t('ht.post_open')) +
					'">' +
					cardBody +
					'</a>'
			: '<div class="ib-post">' + cardBody + '</div>';
	}
	// Card for the ad that started a Messenger chat (metadata.ad): picture and post text link to
	// the post; the comment button lists that post's comment threads here.
	function adPreviewHtml(conv) {
		var ad = !isComment(conv) && conv.metadata && conv.metadata.ad;
		if (!ad || !(ad.url || ad.text || ad.image || ad.title)) return '';
		var link = /^https:\/\//.test(String(ad.url || '')) ? String(ad.url) : '';
		var image = /^https:\/\//.test(String(ad.image || '')) ? String(ad.image) : '';
		var adPostId = /^\d+_\d+$/.test(String(ad.id || '')) ? String(ad.id) : '';
		var heading = window.t('ht.ad_from') + (ad.title ? ' · ' + ad.title : '');
		var cardBody =
			'<span class="ib-post-img">' +
			ic('image') +
			(image
				? '<img src="' + esc(image) + '" alt="" loading="lazy" referrerpolicy="no-referrer">'
				: '') +
			'</span>' +
			'<span class="ib-post-t"><small>' +
			esc(heading) +
			'</small>' +
			'<span class="ib-post-x">' +
			esc(ad.text || ad.title || window.t('ht.ad_open')) +
			'</span></span>';
		return (
			'<div class="ib-post ib-ad">' +
			(link
				? '<a class="ib-post-a" href="' +
					esc(link) +
					'" target="_blank" rel="noopener noreferrer" title="' +
					esc(window.t('ht.ad_open')) +
					'">' +
					cardBody +
					'</a>'
				: '<span class="ib-post-a">' + cardBody + '</span>') +
			(adPostId
				? '<button type="button" class="ib-post-go ib-ad-cmt" data-post="' +
					esc(adPostId) +
					'" aria-label="' +
					esc(window.t('ht.ad_comments')) +
					'" title="' +
					esc(window.t('ht.ad_comments')) +
					'">' +
					ic('message-circle') +
					'</button>'
				: '') +
			(link
				? '<a class="ib-post-go" href="' +
					esc(link) +
					'" target="_blank" rel="noopener noreferrer" aria-label="' +
					esc(window.t('ht.ad_open')) +
					'" title="' +
					esc(window.t('ht.ad_open')) +
					'">' +
					ic('external-link') +
					'</a>'
				: '') +
			'</div>'
		);
	}
	// List the chats tied to one post by putting its id in the search box; clearing it goes back.
	function filterToPost(adPostId) {
		_q = adPostId;
		var search = _host && _host.querySelector('.ht-search');
		if (search) search.value = _q;
		if (window.matchMedia && window.matchMedia('(max-width: 860px)').matches) closeThread();
		onFilterChange();
	}
	// Only a one to one chat has a customer profile; the server flags it as profile_chat.
	function hasProfile(conv) {
		return !!(conv && conv.profile_chat);
	}
	// Private replies to comments exist on Facebook and Instagram only, not Threads.
	function allowsPrivateReply(conv) {
		var kind = chatKind(conv);
		return kind === 'fbc' || kind === 'igc';
	}
	function onInstagram(conv) {
		var kind = chatKind(conv);
		return kind === 'ig' || kind === 'igc';
	}
	function commentBadge(px, conv) {
		var kind = chatKind(conv);
		return window.Icons && Icons.kenh
			? Icons.kenh(kind === 'igc' ? 'igcomment' : kind === 'thc' ? 'thcomment' : 'fbcomment', {
					size: px || '13px',
				})
			: '';
	}
	// Avatar badge: comment box for comment threads, Instagram mark for Instagram DMs.
	function badgeOf(conv, px) {
		if (isComment(conv)) return commentBadge(px, conv);
		if (onInstagram(conv))
			return window.Icons && Icons.kenh ? Icons.kenh('instagram', { size: px }) : '';
		return channelLogo(conv.channel, px);
	}
	function chipOf(conv) {
		var kind = chatKind(conv);
		if (kind === 'fbc' || kind === 'igc' || kind === 'thc')
			return (
				'<span class="ht-chip">' +
				commentBadge('13px', conv) +
				' ' +
				esc(
					window.t(
						kind === 'igc' ? 'ht.ig_comment' : kind === 'thc' ? 'ht.th_comment' : 'ht.fb_comment',
					),
				) +
				'</span>'
			);
		if (kind === 'ig')
			return '<span class="ht-chip">' + badgeOf(conv, '13px') + ' Instagram</span>';
		return channelChip(conv.channel);
	}
	function canDo(channelId, capKey) {
		return !!(channelOf(channelId).nang_luc || {})[capKey];
	}

	// ---- page frame and tabs
	function render(mount) {
		_host = mount;
		if (_pendingOpen && _pendingOpen.tab && TABS.indexOf(normalizeTab(_pendingOpen.tab)) >= 0)
			_tab = normalizeTab(_pendingOpen.tab);
		mount.innerHTML =
			'<div class="cview-section ht-page">' +
			// Hide the shared page header here; the title sits in the tab row.
			'<div class="ht-top">' +
			'<div class="ht-title">' +
			ic('messages-square') +
			' <span>' +
			esc(window.t('page.conversations.label')) +
			'</span></div>' +
			'<div class="ht-tabs"></div>' +
			'</div>' +
			'<div class="ht-tab-body"></div>' +
			'</div>';
		drawTabs();
		drawTab();
		heartbeat();
		watchTagPicker();
	}

	function drawTabs() {
		var bar = _host && _host.querySelector('.ht-tabs');
		if (!bar) return;
		var LABELS = {
			inbox: ['ib.tab_inbox', 'messages-square'],
			bot: ['ht.tab_bot', 'headset'],
			kenh: ['ib.tab_kenh', 'plug'],
			thongke: ['ib.tab_stats', 'chart-column'],
		};
		bar.innerHTML = TABS.map(function (tab) {
			// Conversations badge: chats that need the owner, not unread ones.
			var needsWork =
				tab === 'inbox' && _whoCounts
					? _whoCounts.you_total != null
						? _whoCounts.you_total
						: _whoCounts.you
					: 0;
			// Channels badge: accounts with an error, or without a bot that was not declined.
			if (tab === 'kenh' && window.NaotaInboxChannels)
				needsWork = window.NaotaInboxChannels.jobs(_accounts);
			var unread = needsWork
				? '<span class="ht-badge" title="' +
					esc(window.t(tab === 'kenh' ? 'ib.kn_jobs' : 'ib.who_you')) +
					'">' +
					needsWork +
					'</span>'
				: '';
			// Icons only on phones, so the label doubles as tooltip and aria label.
			var caption = window.t(LABELS[tab][0]);
			return (
				'<button type="button" class="ht-tab' +
				(tab === _tab ? ' on' : '') +
				'" data-t="' +
				tab +
				'"' +
				(tab === _tab ? ' aria-current="page"' : '') +
				' title="' +
				esc(caption) +
				'">' +
				ic(LABELS[tab][1]) +
				' <span class="ht-tab-t">' +
				esc(caption) +
				'</span>' +
				unread +
				'</button>'
			);
		}).join('');
		bar.querySelectorAll('.ht-tab').forEach(function (tabEl) {
			tabEl.onclick = function () {
				selectTab(tabEl.dataset.t);
			};
		});
	}

	// remember the tab for the next render only (console.js calls this when it redirects the old
	// "chatbots" page id before the page exists)
	function selectTab(tabId, onlyPreset) {
		tabId = normalizeTab(tabId);
		if (TABS.indexOf(tabId) < 0) return;
		_tab = tabId;
		if (onlyPreset && !(_host && document.body.contains(_host))) return;
		if (!_host) return;
		drawTabs();
		drawTab();
	}

	function drawTab() {
		var pane = _host && _host.querySelector('.ht-tab-body');
		if (!pane) return;
		closeRowMenu(false);
		pane.innerHTML = '';
		if (_tab === 'bot') return renderBot(pane);
		if (_tab === 'kenh') return renderSub(pane, window.NaotaInboxChannels, 'inbox-channels.js');
		if (_tab === 'thongke') return renderSub(pane, window.NaotaInboxStats, 'inbox-stats.js');
		return renderInbox(pane);
	}

	function heartbeat() {
		if (_timer) clearInterval(_timer);
		_safetyAt = Date.now();
		_timer = setInterval(function () {
			if (!_host || !document.body.contains(_host)) {
				clearInterval(_timer);
				_timer = null;
				closeRowMenu(false);
				dropMic();
				return;
			}
			if (document.hidden || document.querySelector('.ht-modal')) return;
			if (_tab === 'inbox') {
				// No socket: reload every tick. Socket up: only the slow safety refresh.
				if (Date.now() - _safetyAt >= (socketUp() ? SAFETY_MS : TICK_MS)) {
					_safetyAt = Date.now();
					_pendingWork.list = true;
					if (_chon) _pendingWork.thread = true;
				}
				flushReloads();
			} else if (_tab === 'kenh') {
				loadAccounts(true);
			}
		}, TICK_MS);
	}

	// ---- live updates pushed by the server
	var _pendingWork = { list: false, thread: false }; // pending reloads: list, open chat
	var _reloadDelay = null,
		_reloadStartedAt = 0, // start time of the reload in progress
		_reloadEndedAt = 0,
		_safetyAt = 0; // time of the last safety refresh
	function socketUp() {
		return !!(window.NaotaWsOpen && window.NaotaWsOpen());
	}

	function onConversationsChanged(evt) {
		if (!_host || !document.body.contains(_host)) return;
		var detail = (evt && evt.detail) || {};
		var changedIds = (detail.ids || []).map(String);
		_pendingWork.list = true;
		if (_chon && (detail.all || changedIds.indexOf(String(_chon)) >= 0)) _pendingWork.thread = true;
		queueReload();
	}

	// Merge a burst of events into one reload, at most one per MERGE_WINDOW_MS.
	function queueReload() {
		if (_reloadDelay) return;
		_reloadDelay = setTimeout(
			function () {
				_reloadDelay = null;
				flushReloads();
			},
			Math.max(0, _reloadEndedAt + MERGE_WINDOW_MS - Date.now()),
		);
	}

	// Run pending reloads one at a time. A hidden tab, an open dialog or another tab keeps them
	// pending until the tick or the tab returning picks them up.
	function flushReloads() {
		if (
			(_reloadStartedAt && Date.now() - _reloadStartedAt < HUNG_RELOAD_MS) ||
			!_host ||
			!document.body.contains(_host)
		)
			return;
		if (document.hidden || document.querySelector('.ht-modal') || _tab !== 'inbox') return;
		var needList = _pendingWork.list,
			needThread = _pendingWork.thread && !!_chon;
		_pendingWork.list = false;
		_pendingWork.thread = false;
		if (!needList && !needThread) return;
		_reloadStartedAt = _reloadEndedAt = Date.now();
		var tasks = [];
		if (needList) tasks.push(load(true));
		if (needThread) tasks.push(loadThread(true));
		var current = _reloadStartedAt;
		Promise.all(tasks)
			.catch(function () {})
			.then(function () {
				if (_reloadStartedAt === current) _reloadStartedAt = 0;
				if (_pendingWork.list || _pendingWork.thread) queueReload();
			});
	}

	// Registered at load time; the guard lets the module load where there is no event target.
	if (window.addEventListener)
		window.addEventListener('naota:conversations-changed', onConversationsChanged);
	if (document.addEventListener)
		document.addEventListener('visibilitychange', function () {
			if (!document.hidden) flushReloads();
		});

	// Bot tab: chatbots.js draws the bot list with its own tick and stops when unmounted.
	// Accounts without a bot moved to the Channels tab.
	function renderBot(pane) {
		pane.innerHTML = '<div class="ht-tab-bot"><div class="ht-bot-ds"></div></div>';
		var slot = pane.querySelector('.ht-bot-ds');
		var draw = window.NaotaChatbots && window.NaotaChatbots.render;
		if (draw) {
			try {
				draw(slot);
			} catch (err) {
				slot.innerHTML = '<div class="ht-empty">' + esc(err.message) + '</div>';
			}
		} else
			slot.innerHTML =
				'<div class="ht-empty">' +
				esc(window.t('cs.mod_not_ready', { ten: 'chatbots.js' })) +
				'</div>';
	}

	// Channels and Stats tabs render from this context, so accounts are listed, edited and
	// deleted through one code path.
	function renderSub(pane, moduleName, scriptFile) {
		if (!moduleName) {
			pane.innerHTML =
				'<div class="ht-empty">' +
				esc(window.t('cs.mod_not_ready', { ten: scriptFile })) +
				'</div>';
			return;
		}
		try {
			moduleName.render(pane, subPageContext());
		} catch (err) {
			pane.innerHTML = '<div class="ht-empty">' + esc(err.message) + '</div>';
		}
	}

	function subPageContext() {
		return {
			api: api,
			fd: fd,
			esc: esc,
			ic: ic,
			brain: brain,
			toast: toast,
			brainName: function () {
				return brainLabel(brain());
			},
			logo: channelLogo,
			channel: channelOf,
			channelName: channelLabel,
			avatar: avatarMarkup,
			accounts: function () {
				return _accounts;
			},
			youByAcc: youByAcc,
			allBrains: function () {
				return _allBrains;
			},
			setAllBrains: function (enabled) {
				_allBrains = !!enabled;
				_accountsSig = '';
				return loadAccounts(false);
			},
			reloadAccounts: function () {
				_accountsSig = '';
				return Promise.all([loadAccounts(false), loadWhoCounts()]).then(function () {
					drawTabs();
				});
			},
			accountCard: function (account) {
				return accountCard(account);
			},
			addAccount: function () {
				openAddAccount();
			},
			openBot: function (botId) {
				selectTab('bot');
				try {
					document.dispatchEvent(
						new CustomEvent('naota:chatbot-open', { detail: { bot_id: botId } }),
					);
				} catch (err) {
					// no AbortController
				}
			},
			// Show one chat in the inbox with every filter cleared so it is sure to appear.
			openChat: function (convId) {
				_pendingOpen = {};
				_chon = convId;
				_msgs = [];
				_conv = null;
				_threadSig = '';
				_headSig = '';
				selectTab('inbox');
			},
			goWho: function (whoKey) {
				_who = whoKey || '';
				saveFilters();
				selectTab('inbox');
			},
		};
	}

	// Refresh the "needs you" counts without redrawing the list.
	async function loadWhoCounts() {
		try {
			var probe = await api('/conversations?limit=1' + brainParam());
			if (probe.who_counts) _whoCounts = probe.who_counts;
		} catch (err) {
			// leave the previous counts
		}
	}

	// ---- channel accounts (shared)
	async function loadAccounts(quiet) {
		try {
			var data = await api(
				'/channels/accounts?brain=' + encodeURIComponent(brain()) + (_allBrains ? '&tat_ca=1' : ''),
			);
			_accounts = data.accounts || [];
			if (data.channels) _channels = data.channels;
			if (window.Icons && Icons.learnChannels) Icons.learnChannels(_channels);
			var before = JSON.stringify(_accounts);
			if (quiet && before === _accountsSig) return false;
			_accountsSig = before;
		} catch (err) {
			if (!quiet) throw err;
			return false;
		}
		if (_tab === 'kenh' && window.NaotaInboxChannels) window.NaotaInboxChannels.paint();
		drawTabs();
		return true;
	}

	// ---- inbox layout: list | chat | info
	// The list head has the channel picker, the search box with the Filter menu, the quick
	// "who" filters and chips for active filters. Markup builders are in inbox-v5.js.
	function renderInbox(pane) {
		var filters = window.NaotaConvFilters;
		if (_pendingOpen) {
			// Opened from a bot or account card: show what was asked for and set saved filters aside.
			_botFilter = _pendingOpen.bot_id || '';
			_channelFilter = _pendingOpen.channel || '';
			_accs = _pendingOpen.account_key ? [_pendingOpen.account_key] : [];
			_who = '';
			_statusLoc = '';
			_typeLoc = '';
			_tagsAny = [];
			_tagsNone = [];
			_contactLoc = '';
			_q = '';
			_when = null;
			_lastBy = '';
			_pinned = '';
			_pendingOpen = null;
			saveFilters();
		} else if (filters) {
			var stored = filters.load();
			_botFilter = stored.bot;
			_statusLoc = stored.status;
			_typeLoc = stored.type;
			_channelFilter = stored.channel;
			_contactLoc = stored.contact;
			_who = stored.who;
			_accs = stored.accs;
			_tagsAny = stored.tagsAny;
			_tagsNone = stored.tagsNone;
			_when = stored.when;
			_lastBy = stored.lastBy;
			_pinned = stored.pinned;
		}
		_pick = false;
		_fm = false;
		_wm = false;
		pane.innerHTML =
			'<div class="ht-wrap ib-v5">' +
			'<div class="ht-body">' +
			'<div class="ht-listcol">' +
			// Search box with the Filter button, then the "who" and channel dropdowns on one row.
			'<div class="ib-lhead">' +
			'<div class="ib-srow"><span class="ib-swrap">' +
			ic('search') +
			'<input class="ht-search" type="search" placeholder="' +
			esc(window.t('ib.search_ph')) +
			'" aria-label="' +
			esc(window.t('ib.search_ph')) +
			'">' +
			'<button type="button" class="ib-fbtn" aria-haspopup="dialog" aria-expanded="false" aria-label="' +
			esc(window.t('ib.f_aria')) +
			'" title="' +
			esc(window.t('ib.f_aria')) +
			'">' +
			ic('sliders-horizontal') +
			'<span class="ib-fbtn-n" hidden></span></button></span></div>' +
			'<div class="ib-lrow">' +
			'<button type="button" class="ib-whobtn" aria-haspopup="menu" aria-expanded="false" aria-label="' +
			esc(window.t('ib.quick_aria')) +
			'"></button>' +
			'<button type="button" class="ib-picker" aria-haspopup="dialog" aria-expanded="false"></button>' +
			'</div>' +
			'<div class="ib-activef"></div>' +
			'<div class="ib-pop ib-wm" role="menu" aria-label="' +
			esc(window.t('ib.quick_aria')) +
			'" hidden></div>' +
			'<div class="ib-pop ib-pk" role="dialog" aria-label="' +
			esc(window.t('ib.pk_aria')) +
			'" hidden></div>' +
			'<div class="ib-pop ib-fm" role="dialog" aria-label="' +
			esc(window.t('ib.f_title')) +
			'" hidden></div>' +
			'</div>' +
			'<div class="ht-sdt" role="status" hidden></div>' +
			'<div class="ht-list"><div class="ht-empty">' +
			esc(window.t('common.loading')) +
			'</div></div>' +
			'</div>' +
			'<div class="ht-thread"><div class="ht-empty ht-thread-empty">' +
			ic('messages-square') +
			'<div>' +
			esc(window.t('ht.chon_mot')) +
			'</div></div></div>' +
			'<div class="ht-info" hidden></div>' +
			'</div>' +
			'</div>';
		if (_chon) pane.querySelector('.ht-wrap').classList.add('thread-on'); // chat requested by another tab
		var search = pane.querySelector('.ht-search');
		// The search text sits in _q and outlives this input (the inbox is rebuilt on each tab
		// switch); restore it, or the list stays filtered by an invisible query.
		search.value = _q;
		search.oninput = function () {
			_q = search.value.trim();
			load();
		};
		pane.querySelector('.ib-picker').onclick = function () {
			setPop(_pick ? '' : 'pick');
		};
		pane.querySelector('.ib-fbtn').onclick = function () {
			setPop(_fm ? '' : 'fm');
		};
		pane.querySelector('.ib-whobtn').onclick = function () {
			setPop(_wm ? '' : 'who');
		};
		pane.querySelector('.ib-wm').onclick = function (evt) {
			var option = evt.target.closest && evt.target.closest('.ib-wm-o');
			if (!option) return;
			_who = option.dataset.who || '';
			setPop('');
			onFilterChange();
			focusOpener('.ib-whobtn');
		};
		pane.querySelector('.ib-activef').onclick = function (evt) {
			var chipBtn = evt.target.closest && evt.target.closest('button[data-k]');
			if (!chipBtn) return;
			dropFilter(chipBtn.dataset.k, chipBtn.dataset.v);
			onFilterChange();
		};
		var pickerEl = pane.querySelector('.ib-pk'),
			filterMenu = pane.querySelector('.ib-fm');
		pickerEl.addEventListener('input', pickerTyped);
		pickerEl.addEventListener('change', pickerToggled);
		pickerEl.addEventListener('click', pickerClicked);
		filterMenu.addEventListener('change', filterMenuChanged);
		filterMenu.addEventListener('click', filterMenuClicked);
		attachListResize(pane);
		watchPopOutside();
		paintHead();
		// Accounts and list load in parallel; the list only waits for accounts before drawing, since
		// rows and head show account names.
		var accountsReady = loadAccounts(false)
			.catch(function () {})
			.then(function () {
				paintHead();
			});
		load(false, accountsReady);
		if (_chon) loadThread(false, false, accountsReady);
	}

	function filterState() {
		return {
			bot: _botFilter,
			status: _statusLoc,
			type: _typeLoc,
			channel: _channelFilter,
			contact: _contactLoc,
			who: _who,
			accs: _accs,
			tagsAny: _tagsAny,
			tagsNone: _tagsNone,
			when: _when,
			lastBy: _lastBy,
			pinned: _pinned,
		};
	}
	function saveFilters() {
		if (window.NaotaConvFilters) window.NaotaConvFilters.save(filterState());
	}
	function onFilterChange() {
		saveFilters();
		paintHead();
		load();
	}

	// Only chats of the open brain are listed, matching the Channels tab and its "every brain" switch.
	function brainParam() {
		return _allBrains ? '' : '&brain=' + encodeURIComponent(brain());
	}
	function listUrl(count, skip) {
		return (
			'/conversations?limit=' +
			count +
			(skip ? '&offset=' + skip : '') +
			'&q=' +
			encodeURIComponent(_q) +
			brainParam() +
			(window.NaotaConvFilters ? window.NaotaConvFilters.query(filterState()) : '')
		);
	}

	// Accounts offered by the channel picker: those of the open brain, each with its key.
	function accList() {
		return _accounts.filter(function (account) {
			return account && account.account_key;
		});
	}
	function youByAcc() {
		return (_whoCounts && _whoCounts.you_by_account) || {};
	}
	function pickerLogo(channelId) {
		return channelLogo(channelId, '20px');
	}

	// List head: picker summary, quick filters with counts, active filter chips, Filter count.
	function paintHead() {
		var view = window.NaotaInboxV5,
			filters = window.NaotaConvFilters;
		if (!_host || !view) return;
		var accounts = accList();
		var summary = view.pickerSummary(accounts, _accs);
		var pickBtn = _host.querySelector('.ib-picker');
		if (pickBtn) {
			var channelIds = summary.channels.length ? summary.channels : [];
			if (!channelIds.length)
				accounts.forEach(function (account) {
					if (channelIds.indexOf(account.channel) < 0) channelIds.push(account.channel);
				});
			var subtitle = summary.one ? channelLabel(summary.one.channel) : summary.sub;
			// Single line; the full set of picked names goes in the tooltip.
			var placeholderHtml =
				'<span class="ib-stack">' +
				channelIds
					.slice(0, 3)
					.map(function (channelId) {
						return channelLogo(channelId, '18px');
					})
					.join('') +
				'</span>' +
				'<span class="ib-pk-tt"><b>' +
				esc(summary.title) +
				'</b></span>' +
				ic('chevron-down');
			if (pickBtn.dataset.sig !== placeholderHtml) {
				pickBtn.innerHTML = placeholderHtml;
				pickBtn.dataset.sig = placeholderHtml;
			}
			pickBtn.title = subtitle ? summary.title + ': ' + subtitle : summary.title;
		}
		var whoBtn = _host.querySelector('.ib-whobtn');
		if (whoBtn) {
			var whoHtml = view.whoButtonHtml(_who, _whoCounts, ic);
			if (whoBtn.dataset.sig !== whoHtml) {
				whoBtn.innerHTML = whoHtml;
				whoBtn.dataset.sig = whoHtml;
			}
			whoBtn.classList.toggle('w-you', _who === 'you');
		}
		var state = filterState();
		var chipList = view.activeChips(state, _tags, _botList);
		if (_channelFilter)
			chipList.unshift({ k: 'channel', v: '', text: channelLabel(_channelFilter) });
		var activeBar = _host.querySelector('.ib-activef');
		if (activeBar)
			activeBar.innerHTML = chipList
				.map(function (chip) {
					return (
						'<span class="ib-fchip"><span>' +
						esc(chip.text) +
						'</span><button type="button" data-k="' +
						esc(chip.k) +
						'" data-v="' +
						esc(chip.v) +
						'" aria-label="' +
						esc(window.t('ib.fc_remove', { f: chip.text })) +
						'">' +
						ic('x') +
						'</button></span>'
					);
				})
				.join('');
		var activeCount = filters ? filters.activeCount(state) : 0;
		var filterBtn = _host.querySelector('.ib-fbtn');
		if (filterBtn) {
			filterBtn.classList.toggle('on', activeCount > 0);
			var countEl = filterBtn.querySelector('.ib-fbtn-n');
			if (countEl) {
				countEl.textContent = String(activeCount);
				countEl.hidden = !activeCount;
			}
		}
	}

	function dropFilter(kind, value) {
		if (kind === 'tagsAny')
			_tagsAny = _tagsAny.filter(function (tag) {
				return tag !== value;
			});
		else if (kind === 'tagsNone')
			_tagsNone = _tagsNone.filter(function (tag) {
				return tag !== value;
			});
		else if (kind === 'type') _typeLoc = '';
		else if (kind === 'bot') _botFilter = '';
		else if (kind === 'status') _statusLoc = '';
		else if (kind === 'contact') _contactLoc = '';
		else if (kind === 'channel') _channelFilter = '';
		else if (kind === 'when') _when = null;
		else if (kind === 'lastBy') _lastBy = '';
		else if (kind === 'pinned') _pinned = '';
	}

	// ---- popovers: channel picker and Filter menu
	// Only one is open at a time and they redraw on the owner's actions only, never on the tick,
	// so nothing is lost under the cursor.
	function setPop(name) {
		if (!_host) return;
		_pick = name === 'pick';
		_fm = name === 'fm';
		_wm = name === 'who';
		if (_pick) _pickerQuery = '';
		paintPops();
		var focusSel = _pick
			? _host.querySelector('.ib-pk .ib-pk-q')
			: _fm
				? _host.querySelector('.ib-fm .ib-fm-cat.on')
				: _wm
					? _host.querySelector('.ib-wm .ib-wm-o.on')
					: null;
		if (focusSel) focusSel.focus();
	}

	function paintPops() {
		var view = window.NaotaInboxV5,
			filters = window.NaotaConvFilters;
		if (!_host || !view) return;
		var pickerEl = _host.querySelector('.ib-pk'),
			filterMenu = _host.querySelector('.ib-fm'),
			whoMenu = _host.querySelector('.ib-wm');
		var pickBtn = _host.querySelector('.ib-picker'),
			filterBtn = _host.querySelector('.ib-fbtn'),
			whoBtn = _host.querySelector('.ib-whobtn');
		if (pickBtn) pickBtn.setAttribute('aria-expanded', String(_pick));
		if (filterBtn) filterBtn.setAttribute('aria-expanded', String(_fm));
		if (whoBtn) whoBtn.setAttribute('aria-expanded', String(_wm));
		if (whoMenu) {
			whoMenu.hidden = !_wm;
			whoMenu.innerHTML = _wm ? view.whoMenuHtml(_who, _whoCounts, ic) : '';
		}
		if (pickerEl) {
			pickerEl.hidden = !_pick;
			pickerEl.innerHTML = _pick
				? view.pickerHtml(accList(), _accs, youByAcc(), _pickerQuery, pickerLogo, channelLabel, ic)
				: '';
			pickerEl.querySelectorAll('input[data-half]').forEach(function (box) {
				box.indeterminate = true;
			});
		}
		if (filterMenu) {
			filterMenu.hidden = !_fm;
			filterMenu.innerHTML = _fm
				? view.filterMenuHtml(
						filterState(),
						_filterMenuTab,
						_tags,
						_facets,
						_botList,
						ic,
						filters ? filters.tagChip : null,
					)
				: '';
		}
	}

	function pickerTyped(evt) {
		if (!evt.target.classList.contains('ib-pk-q')) return;
		_pickerQuery = evt.target.value;
		var caret = evt.target.selectionStart;
		paintPops();
		var queryEl = _host && _host.querySelector('.ib-pk .ib-pk-q');
		if (queryEl) {
			queryEl.focus();
			try {
				queryEl.setSelectionRange(caret, caret);
			} catch (problem) {
				// some browsers reject type=search
			}
		}
	}

	function pickerToggled(evt) {
		var target = evt.target;
		if (target.classList.contains('ib-pk-all')) _accs = [];
		else if (target.classList.contains('ib-pk-ch')) {
			// A channel tick covers all its accounts, not only those matching the search.
			var accountKeys = accList()
				.filter(function (account) {
					return account.channel === target.dataset.ch;
				})
				.map(function (account) {
					return account.account_key;
				});
			_accs = _accs.filter(function (key) {
				return accountKeys.indexOf(key) < 0;
			});
			if (target.checked) _accs = _accs.concat(accountKeys);
		} else if (target.classList.contains('ib-pk-acc')) {
			var accountKey = target.dataset.k;
			_accs = _accs.filter(function (key) {
				return key !== accountKey;
			});
			if (target.checked) _accs.push(accountKey);
		} else return;
		onFilterChange();
		paintPops();
		var refocusEl =
			_host &&
			_host.querySelector(
				target.classList.contains('ib-pk-acc')
					? '.ib-pk-acc[data-k="' + target.dataset.k + '"]'
					: target.classList.contains('ib-pk-ch')
						? '.ib-pk-ch[data-ch="' + target.dataset.ch + '"]'
						: '.ib-pk-all',
			);
		if (refocusEl) refocusEl.focus();
	}

	function pickerClicked(evt) {
		var btn = evt.target.closest && evt.target.closest('button');
		if (!btn) return;
		if (btn.classList.contains('ib-pk-clear')) {
			_accs = [];
			onFilterChange();
			paintPops();
		} else if (btn.classList.contains('ib-pk-done')) {
			setPop('');
			focusOpener('.ib-picker');
		} else if (btn.classList.contains('ib-pk-manage')) {
			setPop('');
			selectTab('bot');
		}
	}

	function filterMenuChanged(evt) {
		var target = evt.target;
		if (target.dataset.tag != null) {
			var excludeMode = _filterMenuTab === 'tagsNone';
			var picked = (excludeMode ? _tagsNone : _tagsAny).filter(function (tag) {
				return tag !== target.dataset.tag;
			});
			if (target.checked) picked.push(target.dataset.tag);
			if (excludeMode) _tagsNone = picked;
			else _tagsAny = picked;
		} else if (target.name === 'ib-type') _typeLoc = target.dataset.v;
		else if (target.name === 'ib-bot') _botFilter = target.dataset.v;
		else if (target.name === 'ib-st') _statusLoc = target.dataset.v;
		else if (target.classList.contains('ib-fm-contact')) _contactLoc = target.checked ? '1' : '';
		else if (target.classList.contains('ib-fm-pinned')) _pinned = target.checked ? '1' : '';
		else if (target.name === 'ib-time')
			_when = target.dataset.v ? { preset: target.dataset.v } : null;
		else if (target.name === 'ib-last') _lastBy = target.dataset.v;
		else return;
		onFilterChange();
		var refocusSel =
			target.dataset.tag != null
				? 'input[data-tag="' + target.dataset.tag + '"]'
				: target.name
					? 'input[name="' + target.name + '"][data-v="' + target.dataset.v + '"]'
					: target.classList.contains('ib-fm-pinned')
						? '.ib-fm-pinned'
						: '.ib-fm-contact';
		paintPops();
		var refocusEl = _host && _host.querySelector('.ib-fm ' + refocusSel);
		if (refocusEl) refocusEl.focus();
	}

	function filterMenuClicked(evt) {
		var btn = evt.target.closest && evt.target.closest('button');
		if (!btn) return;
		if (btn.classList.contains('ib-fm-cat')) {
			_filterMenuTab = btn.dataset.cat;
			paintPops();
			var activeCat = _host.querySelector('.ib-fm-cat[data-cat="' + _filterMenuTab + '"]');
			if (activeCat) activeCat.focus();
		} else if (btn.classList.contains('ib-fm-cal')) {
			// Custom day range (date-range.js) opens on top of the Filter menu.
			if (window.NaotaDateRange)
				window.NaotaDateRange.open(
					btn,
					_when,
					function (bucket) {
						_when = bucket;
						onFilterChange();
						paintPops();
					},
					{ all: true },
				);
		} else if (btn.classList.contains('ib-fm-clear')) {
			clearMenuFilters();
			paintPops();
		} else if (btn.classList.contains('ib-fm-done')) {
			setPop('');
			focusOpener('.ib-fbtn');
		}
	}

	// "Clear" in the Filter menu and on a list the filters emptied.
	function clearMenuFilters() {
		_tagsAny = [];
		_tagsNone = [];
		_typeLoc = _botFilter = _statusLoc = _contactLoc = _lastBy = _pinned = '';
		_when = null;
		onFilterChange();
	}

	function focusOpener(selector) {
		var opener = _host && _host.querySelector(selector);
		if (opener) opener.focus();
	}

	var _popWatchOn = false;
	function watchPopOutside() {
		if (_popWatchOn) return;
		_popWatchOn = true;
		// When the width crosses 1200px the Info panel takes the state saved for that width.
		try {
			var narrowQuery = window.matchMedia('(max-width: 1200px)');
			var applyNarrow = function () {
				if (_host && document.body.contains(_host)) paintInfo();
			};
			if (narrowQuery.addEventListener) narrowQuery.addEventListener('change', applyNarrow);
			else if (narrowQuery.addListener) narrowQuery.addListener(applyNarrow);
		} catch (err) {
			// no change listener support: keep the state
		}
		document.addEventListener('mousedown', function (evt) {
			if ((!_pick && !_fm && !_wm) || !_host || !document.body.contains(_host)) return;
			var target = evt.target;
			if (
				target.closest &&
				(target.closest('.ib-pop') ||
					target.closest('.ib-picker') ||
					target.closest('.ib-fbtn') ||
					target.closest('.ib-whobtn') ||
					target.closest('.dr-pop'))
			)
				return;
			setPop('');
		});
		document.addEventListener('keydown', function (evt) {
			if (evt.key !== 'Escape' || !_host || document.querySelector('.dr-pop')) return;
			if (_msheet) {
				setSheet(false);
				return;
			}
			if (!_pick && !_fm && !_wm) return;
			var openerSel = _pick ? '.ib-picker' : _wm ? '.ib-whobtn' : '.ib-fbtn';
			setPop('');
			focusOpener(openerSel);
		});
	}

	// Full Vietnamese mobile number in any common spelling; mirrors conversations.chuan_hoa_sdt,
	// the only case where the server looks the number up on Zalo.
	function looksLikePhone(query) {
		var digits = String(query || '').replace(/[\s.\-()]/g, '');
		return /^\+?(84[35789]\d{8}|0[35789]\d{8})$/.test(digits);
	}

	// Hint under the search box when it holds a phone number: whose Zalo it is, no chat yet, or
	// Zalo did not answer. Nothing when the matching chat is already in the list.
	function drawPhoneHint(payload, searching) {
		var slot = _host && _host.querySelector('.ht-sdt');
		if (!slot) return;
		var lines = [];
		if (searching) {
			lines.push(window.t('ht.sdt_dang_tim', { so: _q }));
		} else if (payload && payload.results && payload.results.length) {
			var matched = payload.results.filter(function (hit) {
				return hit.uid;
			});
			matched.forEach(function (hit) {
				if (hit.shown) return;
				lines.push(
					window.t(hit.has_chat ? 'ht.sdt_bi_loc' : 'ht.sdt_chua_chat', {
						so: payload.phone,
						ten: hit.name || window.t('ht.sdt_nguoi'),
						tk: hit.account_label,
					}),
				);
			});
			payload.results.forEach(function (hit) {
				if (hit.error)
					lines.push(window.t('ht.sdt_loi', { tk: hit.account_label, loi: hit.error }));
			});
			if (
				!matched.length &&
				!payload.results.some(function (hit) {
					return hit.error;
				})
			) {
				lines.push(window.t('ht.sdt_khong_co', { so: payload.phone }));
			}
		}
		slot.hidden = !lines.length;
		slot.innerHTML = lines
			.map(function (line) {
				return '<div>' + ic('search') + ' ' + esc(line) + '</div>';
			})
			.join('');
	}

	// quiet = automatic tick: keep the list on screen and survive a failed request.
	// A non tick load goes back to page one; a tick asks for the rows already loaded (capped).
	// waitFor (optional): promise to await before drawing so other requests run alongside.
	async function load(quiet, waitFor) {
		var listEl = _host && _host.querySelector('.ht-list');
		if (!listEl) return;
		if (!quiet) {
			_listPages = 1;
			listEl.scrollTop = 0;
		}
		var rowCount = quiet ? Math.min(MAX_TICK_ROWS, LIST_PAGE * _listPages) : LIST_PAGE;
		// The tick skips the channel catalogue: it only changes on pack install and is the heaviest
		// part of the answer.
		var reqUrl = listUrl(rowCount, 0) + (quiet && _channels.length ? '&channels=0' : '');
		var askedQuery = _q;
		if (!quiet) drawPhoneHint(null, looksLikePhone(askedQuery));
		try {
			var data = await api(reqUrl);
			if (waitFor) await waitFor;
			// A Zalo lookup can take seconds; drop this answer if the query changed in the meantime.
			if (askedQuery !== _q) return;
			if (!quiet || data.phone_lookup) drawPhoneHint(data.phone_lookup, false);
			var head = (data.items || []).filter(function (item) {
				return !_gone[item.id];
			});
			var tail = quiet ? _items.slice(rowCount) : []; // rows loaded beyond the tick window stay
			_items = head.concat(tail);
			if (!tail.length) _listHasMore = head.length >= rowCount;
			_stats = data.stats || {};
			_facets = data.facets || null;
			_botList = data.bots || [];
			if (data.who_counts) _whoCounts = data.who_counts;
			if (data.tags) _tags = data.tags;
			if (data.channels) _channels = data.channels;
			if (window.Icons && Icons.learnChannels) Icons.learnChannels(_channels);
			var before = JSON.stringify([
				_items,
				_stats,
				_facets,
				_botList,
				_listHasMore,
				_tags,
				_whoCounts,
			]);
			if (quiet && before === _listSig) return;
			_listSig = before;
		} catch (err) {
			if (askedQuery !== _q) return;
			if (!quiet) drawPhoneHint(null, false);
			if (!quiet)
				listEl.innerHTML =
					'<div class="ht-empty">' +
					esc(window.t('ht.loi_tai')) +
					' ' +
					esc(err.message) +
					'</div>';
			return;
		}
		paintHead();
		drawList();
		drawTabs();
	}

	// Next page of the list (scroll to the end or "More"); later pages carry rows only, no counts.
	async function loadMore() {
		if (_listLoading || !_listHasMore || !_host) return;
		_listLoading = true;
		var moreBtn = _host.querySelector('.ht-more-b');
		if (moreBtn) {
			moreBtn.disabled = true;
			moreBtn.textContent = window.t('common.loading');
		}
		try {
			var data = await api(listUrl(LIST_PAGE, _items.length));
			var added = data.items || [];
			var seen = {};
			_items.forEach(function (conv) {
				seen[conv.id] = true;
			});
			_items = _items.concat(
				added.filter(function (conv) {
					return !seen[conv.id];
				}),
			); // a new chat on top pushes rows across a page boundary; skip duplicates
			_listPages++;
			_listHasMore = added.length >= LIST_PAGE;
			_listSig = '';
		} catch (err) {
			if (moreBtn) {
				moreBtn.disabled = false;
				moreBtn.textContent = window.t('ht.xem_them');
			}
			_listLoading = false;
			return;
		}
		_listLoading = false;
		drawList();
	}

	// Account a chat came through: its own name, else its label on the Channels list.
	function accLabel(conv) {
		if (conv.account_name) return conv.account_name;
		var account = _accounts.filter(function (entry) {
			return entry.account_key === conv.channel_account_id;
		})[0];
		return account ? account.label || '' : '';
	}

	var EMPTY_WHO = { you: 'ib.empty_you', ai: 'ib.empty_ai', owner: 'ib.empty_owner' }; // empty-list text per quick filter

	// Avatar: initial (group icon for groups) with the channel logo in the corner; in the folded
	// strip it stands alone with an unread dot.
	function avatarMarkup(conv, name) {
		var initial =
			String(name || '?')
				.trim()
				.charAt(0)
				.toUpperCase() || '?';
		var isGroup = conv.chat_type === 'group';
		return (
			'<span class="ht-item-ava' +
			(isGroup ? ' g' : '') +
			'" aria-hidden="true">' +
			(isGroup ? ic('users') : esc(initial)) +
			'<span class="ib-kl">' +
			badgeOf(conv, '21px') +
			'</span>' +
			(conv.unread_count ? '<span class="ht-item-ava-dot"></span>' : '') +
			'</span>'
		);
	}

	function drawList() {
		var listEl = _host.querySelector('.ht-list');
		if (!listEl) return;
		if (!_items.length) {
			_rowIds = null;
			closeRowMenu(false);
			var hasSource = _accounts.some(function (account) {
				return account.ghi;
			});
			var filtered = !!(
				_q ||
				_channelFilter ||
				_botFilter ||
				_accs.length ||
				_statusLoc ||
				_typeLoc ||
				_tagsAny.length ||
				_tagsNone.length ||
				_contactLoc ||
				_when ||
				_lastBy ||
				_pinned
			);
			// Only the "who" filter hides everything: say so gently, one tap shows all.
			if (
				_who &&
				!filtered &&
				(_whoCounts
					? ['you', 'ai', 'owner', 'log'].some(function (who) {
							return _whoCounts[who];
						})
					: hasSource)
			) {
				listEl.innerHTML =
					'<div class="ht-empty">' +
					ic(_who === 'you' ? 'circle-check' : 'messages-square') +
					'<b>' +
					esc(window.t(EMPTY_WHO[_who] || 'ib.empty_you')) +
					'</b>' +
					'<button type="button" class="s-btn-ghost ib-see-all">' +
					esc(window.t('ib.see_all')) +
					'</button></div>';
				listEl.querySelector('.ib-see-all').onclick = function () {
					_who = '';
					onFilterChange();
				};
				return;
			}
			// Filters emptied the list: offer to clear them.
			var menuFiltered =
				window.NaotaConvFilters.activeCount(Object.assign(filterState(), { channel: '' })) > 0;
			listEl.innerHTML =
				'<div class="ht-empty">' +
				ic('messages-square') +
				'<b>' +
				esc(filtered || _who ? window.t('ht.khong_khop') : window.t('ht.chua_co')) +
				(!hasSource && !menuFiltered ? infoBtn() : '') +
				'</b>' +
				(menuFiltered
					? '<button type="button" class="s-btn-ghost ib-empty-clear">' +
						esc(window.t('ib.f_clear')) +
						'</button>'
					: // channel help behind the (i); the add account button stays visible
						!hasSource
						? infoBody(esc(window.t('ht.chua_co_goi_y'))) +
							'<button class="s-btn ht-mo-kenh" type="button">' +
							ic('plug') +
							' ' +
							esc(window.t('ht.them_tk')) +
							'</button>'
						: '') +
				'</div>';
			var openChannelBtn = listEl.querySelector('.ht-mo-kenh');
			if (openChannelBtn)
				openChannelBtn.onclick = function () {
					selectTab('kenh');
				};
			var clearBtn = listEl.querySelector('.ib-empty-clear');
			if (clearBtn) clearBtn.onclick = clearMenuFilters;
			return;
		}
		var filters = window.NaotaConvFilters;
		// Keep keyboard focus across a redraw: remember the row and control, then restore it.
		var active = document.activeElement,
			focusKeep = null;
		if (active && listEl.contains(active) && active.closest) {
			var rowEl = active.closest('.ht-item');
			if (rowEl)
				focusKeep = {
					id: rowEl.dataset.id,
					sel: active.classList.contains('ht-rmore')
						? '.ht-rmore'
						: active.classList.contains('ht-pin')
							? '.ht-pin'
							: '',
				};
		}
		var view = window.NaotaInboxV5;
		var multiAccount = _accs.length !== 1; // more than one account shown: name the account on each row
		var rowHtml = _items.map(function (conv) {
			var name = conv.title || conv.customer_name || conv.external_chat_id;
			var prefix =
				conv.last_sender_type === 'ai'
					? window.t('ib.pre_ai')
					: conv.last_sender_type === 'human'
						? window.t('ib.pre_you')
						: '';
			var whoKey = view && view.WHO.indexOf(conv.who) >= 0 ? conv.who : 'log';
			// Coloured edge shows who handles the chat; the tooltip says it in words.
			var sentence = view ? view.whoLabel(whoKey) + ': ' + view.whoSentence(conv) : '';
			// Row extras are <span role=button> because the row is already a <button>. Only pinned rows
			// show the pin (click to unpin); pinning itself lives in the "..." menu. Tags show as two
			// chips plus "+N" on a third line when present. The account goes in the tooltip, the channel
			// in the avatar logo.
			var tagChips = filters && conv.tags && conv.tags.length ? filters.tagChips(conv.tags, 2) : '';
			var accountName = multiAccount ? accLabel(conv) : '';
			return (
				'<button type="button" class="ht-item w-' +
				whoKey +
				(conv.id === _chon ? ' on' : '') +
				(conv.unread_count ? ' unread' : '') +
				(conv.pinned ? ' ghim' : '') +
				(conv.hidden ? ' hid' : '') +
				(_rm && _rm.id === conv.id ? ' menu-on' : '') +
				'" data-id="' +
				conv.id +
				'" title="' +
				esc(accountName ? accountName + ' · ' + sentence : sentence) +
				'">' +
				avatarMarkup(conv, name) +
				'<span class="ht-item-text">' +
				'<span class="ht-item-top"><strong>' +
				esc(name) +
				'</strong>' +
				(conv.contact
					? '<span class="ht-has-contact" title="' +
						esc(window.t('ht.contact_left', { v: conv.contact })) +
						'">' +
						ic(conv.contact.indexOf('@') > 0 ? 'mail' : 'phone') +
						'</span>'
					: '') +
				(conv.hidden
					? '<span class="ht-hid-mark" title="' +
						esc(window.t('ht.rm_hidden_mark')) +
						'">' +
						ic('eye-off') +
						'</span>'
					: '') +
				(conv.pinned
					? '<span class="ht-pin on" role="button" tabindex="0" title="' +
						esc(window.t('proj.pin_off')) +
						'" aria-label="' +
						esc(window.t('proj.pin_off')) +
						'">' +
						ic('pin') +
						'</span>'
					: '') +
				'<small class="ht-item-time">' +
				esc(timeLabel(conv.last_message_at)) +
				'</small>' +
				'<span class="ht-rmore" role="button" tabindex="0" aria-haspopup="menu" aria-expanded="' +
				!!(_rm && _rm.id === conv.id) +
				'" aria-label="' +
				esc(window.t('ht.rm_more', { name: name })) +
				'" title="' +
				esc(window.t('ht.rm_more_short')) +
				'">' +
				ic('ellipsis') +
				'</span></span>' +
				'<span class="ht-item-sub">' +
				'<small>' +
				(prefix ? '<span class="ib-pre">' + esc(prefix) + ' </span>' : '') +
				esc(
					window.NaotaHtMedia
						? window.NaotaHtMedia.tomTat(conv.last_message || '', window.t)
						: conv.last_message || '',
				) +
				'</small>' +
				// Grey total of messages; the red number counts unread only.
				(conv.message_count
					? '<span class="ht-count" title="' +
						esc(window.t('ht.so_tin_title', { count: conv.message_count })) +
						'">' +
						esc(window.t('sess.msgs', { count: conv.message_count })) +
						'</span>'
					: '') +
				(conv.unread_count
					? '<span class="ht-badge" title="' +
						esc(window.t('ht.chua_doc_title', { count: conv.unread_count })) +
						'">' +
						conv.unread_count +
						'</span>'
					: '') +
				'</span>' +
				(tagChips ? '<span class="ht-item-utags">' + tagChips + '</span>' : '') +
				'</span></button>'
			);
		});
		var footer = _listHasMore
			? '<div class="ht-more"><button type="button" class="s-btn-ghost ht-more-b">' +
				esc(window.t('ht.xem_them')) +
				'</button></div>'
			: '';
		var rowIds = _items.map(function (conv) {
			return String(conv.id);
		});
		// Same ids in the same order: replace only rows whose markup changed instead of all of them.
		var existing = listEl.children || [];
		var sameRows =
			!!listEl.replaceChild &&
			_rowIds &&
			_rowFoot === footer &&
			_rowIds.length === rowIds.length &&
			existing.length === rowIds.length + (footer ? 1 : 0) &&
			rowIds.every(function (rowId, idx) {
				return (
					_rowIds[idx] === rowId && existing[idx].dataset && existing[idx].dataset.id === rowId
				);
			});
		if (sameRows) {
			for (var rowIdx = 0; rowIdx < rowHtml.length; rowIdx++) {
				if (rowHtml[rowIdx] === _rowHtml[rowIdx]) continue;
				var template = document.createElement('template');
				template.innerHTML = rowHtml[rowIdx];
				var fresh = template.content.firstElementChild;
				listEl.replaceChild(fresh, existing[rowIdx]);
				wireRow(fresh);
			}
		} else {
			listEl.innerHTML = rowHtml.join('') + footer;
			listEl.querySelectorAll('.ht-item').forEach(wireRow);
		}
		_rowIds = rowIds;
		_rowHtml = rowHtml;
		_rowFoot = footer;
		// More pages: a "More" button and auto loading near the bottom. Scroll events are used rather
		// than IntersectionObserver because they always fire and are testable.
		var moreEl = listEl.querySelector('.ht-more');
		if (moreEl) moreEl.querySelector('.ht-more-b').onclick = loadMore;
		listEl.onscroll = function () {
			if (_listHasMore && listEl.scrollHeight - listEl.scrollTop - listEl.clientHeight < 240)
				loadMore();
		};
		if (_listHasMore && listEl.clientHeight > 0 && listEl.scrollHeight <= listEl.clientHeight + 40)
			loadMore(); // first page too short to scroll: load more; height 0 means hidden, not measured yet
		if (focusKeep) {
			var keptRow = listEl.querySelector('.ht-item[data-id="' + focusKeep.id + '"]');
			var keptTarget = keptRow && (focusKeep.sel ? keptRow.querySelector(focusKeep.sel) : keptRow);
			if (keptTarget) {
				try {
					keptTarget.focus({ preventScroll: true });
				} catch (err) {
					keptTarget.focus();
				}
			}
		}
		// Keep an open row menu through the redraw; close it if its row is gone.
		if (_rm) {
			if (!rmAnchor()) closeRowMenu(false);
			else placeRowMenu();
		}
	}

	// Event handlers for one row, attached again whenever the row is rebuilt.
	function wireRow(row) {
		row.onclick = function (evt) {
			if (evt.target && evt.target.closest && evt.target.closest('.ht-pin')) {
				evt.stopPropagation();
				togglePin(row);
				return;
			}
			// "..." opens the menu, never the chat.
			if (evt.target && evt.target.closest && evt.target.closest('.ht-rmore')) {
				evt.stopPropagation();
				toggleRowMenu(row, false);
				return;
			}
			openConv(parseInt(row.dataset.id, 10));
		};
		var pinBtn = row.querySelector('.ht-pin');
		if (pinBtn)
			pinBtn.onkeydown = function (evt) {
				if (evt.key === 'Enter' || evt.key === ' ') {
					evt.preventDefault();
					evt.stopPropagation();
					togglePin(row);
				}
			};
		var moreBtn = row.querySelector('.ht-rmore');
		if (moreBtn)
			moreBtn.onkeydown = function (evt) {
				if (evt.key === 'Enter' || evt.key === ' ' || evt.key === 'ArrowDown') {
					evt.preventDefault();
					evt.stopPropagation();
					toggleRowMenu(row, true);
				}
			};
		// Right click, or a long press reported as contextmenu, opens the same menu.
		row.oncontextmenu = function (evt) {
			evt.preventDefault();
			openRowMenu(row, false);
		};
		// Context menu key or Shift+F10 on a focused row.
		row.onkeydown = function (evt) {
			if (
				evt.target === row &&
				(evt.key === 'ContextMenu' || (evt.shiftKey && evt.key === 'F10'))
			) {
				evt.preventDefault();
				openRowMenu(row, true);
			}
		};
	}

	// Pin or unpin a chat; the server sorts pinned first, so a reload is enough.
	async function togglePin(row) {
		var convId = parseInt(row.dataset.id, 10);
		var conv = _items.filter(function (item) {
			return item.id === convId;
		})[0];
		if (!conv) return;
		try {
			await api('/conversations/' + convId + '/pin', {
				method: 'POST',
				body: fd({ pinned: conv.pinned ? '0' : '1' }),
			});
		} catch (err) {
			return;
		}
		load(true);
	}

	// ---- row "..." menu
	// Mark read or unread, pin, tags, who replies, hide, copy phone or email, without opening the
	// chat. Desktop: small menu under the "..."; phones up to 640px: bottom sheet. It lives on
	// <body> so list scrolling cannot clip it and the tick cannot close it (the row keeps .menu-on).
	// Menu content comes from conversations-filters.js.
	var _rm = null; // {id, view: main|tags|copy, done, err, kb}
	var PHONE_MQ = '(max-width: 640px)';
	function isPhone() {
		try {
			return window.matchMedia(PHONE_MQ).matches;
		} catch (err) {
			return false;
		}
	}
	function menuConv(convId) {
		return (
			_items.filter(function (item) {
				return item.id === convId;
			})[0] || (_conv && _conv.id === convId ? _conv : null)
		);
	}
	function menuNode() {
		return document.getElementById('htRowMenu');
	}
	function rmAnchor() {
		var rowEl = _host && _rm && _host.querySelector('.ht-item[data-id="' + _rm.id + '"]');
		return rowEl ? rowEl.querySelector('.ht-rmore') || rowEl : null;
	}

	function toggleRowMenu(rowEl, byKeyboard) {
		var convId = parseInt(rowEl.dataset.id, 10);
		if (_rm && _rm.id === convId) return closeRowMenu(true);
		openRowMenu(rowEl, byKeyboard);
	}

	function openRowMenu(rowEl, byKeyboard) {
		var convId = parseInt(rowEl.dataset.id, 10);
		if (!menuConv(convId)) return;
		closeRowMenu(false);
		_rm = { id: convId, view: 'main', done: '', err: '', kb: !!byKeyboard };
		flagMenuRow();
		drawRowMenu(true);
		watchMenuOutside();
	}

	// restoreFocus: return focus to the row's "..." (Escape, or a second click on it)
	function closeRowMenu(restoreFocus) {
		var menu = menuNode(),
			backdrop = document.getElementById('htRowMenuBg');
		if (menu) menu.parentNode.removeChild(menu);
		if (backdrop) backdrop.parentNode.removeChild(backdrop);
		if (!_rm) return;
		var anchor = restoreFocus ? rmAnchor() : null;
		_rm = null;
		flagMenuRow();
		if (anchor && anchor.focus) anchor.focus();
	}

	// Keep the open row's "..." visible and its time hidden while the menu is up.
	function flagMenuRow() {
		if (!_host) return;
		_host.querySelectorAll('.ht-item').forEach(function (rowEl) {
			var isOpen = !!(_rm && String(_rm.id) === rowEl.dataset.id);
			rowEl.classList.toggle('menu-on', isOpen);
			var moreBtn = rowEl.querySelector('.ht-rmore');
			if (moreBtn) moreBtn.setAttribute('aria-expanded', String(isOpen));
		});
	}

	function drawRowMenu(focusFirstItem) {
		var filters = window.NaotaConvFilters,
			conv = _rm && menuConv(_rm.id);
		if (!filters || !conv) return closeRowMenu(false);
		var onPhone = isPhone();
		var menu = menuNode();
		if (!menu) {
			menu = document.createElement('div');
			menu.id = 'htRowMenu';
			menu.addEventListener('click', rowMenuClick);
			menu.addEventListener('keydown', rowMenuKeydown);
			document.body.appendChild(menu);
		}
		if (onPhone && !document.getElementById('htRowMenuBg')) {
			var backdrop = document.createElement('div');
			backdrop.id = 'htRowMenuBg';
			backdrop.className = 'ht-rsheet-bg';
			backdrop.onclick = function () {
				closeRowMenu(false);
			};
			document.body.insertBefore(backdrop, menu);
		}
		var name = conv.title || conv.customer_name || conv.external_chat_id || '';
		var items;
		if (_rm.view === 'tags') items = filters.tagMenuHtml(_tags, conv.tags || [], ic);
		else if (_rm.view === 'copy') {
			// No clipboard (plain http): show the value selected for manual copy.
			items =
				'<div class="ht-rm-copy"><div>' +
				esc(window.t('ht.rm_copy_manual')) +
				'</div>' +
				'<input class="ht-rm-copyval" readonly value="' +
				esc(conv.contact || '') +
				'" aria-label="' +
				esc(
					window.t(
						String(conv.contact || '').indexOf('@') > 0 ? 'ht.rm_copy_email' : 'ht.rm_copy_phone',
					),
				) +
				'"></div>';
		} else items = filters.rowMenuHtml(filters.rowMenuItems(conv), ic, _rm.done);
		menu.className = 'ht-rmenu' + (onPhone ? ' ht-rsheet' : '');
		menu.setAttribute('role', 'menu');
		menu.setAttribute('aria-label', window.t('ht.rm_menu', { name: name }));
		menu.innerHTML =
			(onPhone
				? '<div class="ht-rsheet-h"><span class="ht-rsheet-grip" aria-hidden="true"></span><b>' +
					esc(name) +
					'</b></div>'
				: '') +
			items +
			(_rm.err
				? '<div class="ht-rm-err" role="alert">' +
					ic('triangle-alert') +
					' <span>' +
					esc(_rm.err) +
					'</span></div>'
				: '');
		placeRowMenu();
		var copyEl = menu.querySelector('.ht-rm-copyval');
		if (copyEl) {
			copyEl.focus();
			copyEl.select();
			return;
		}
		if (focusFirstItem) {
			var firstItem = menu.querySelector('.ht-rm-it');
			// Mouse opens leave focus alone; keyboard and touch move focus into the menu.
			if (firstItem && (_rm.kb || onPhone)) firstItem.focus();
			else if (menu.focus) {
				menu.tabIndex = -1;
				menu.focus();
			}
		}
	}

	// Desktop placement: right aligned under the "...", above when there is no room, kept inside the window.
	function placeRowMenu() {
		var menu = menuNode();
		if (!menu || !_rm) return;
		if (menu.classList.contains('ht-rsheet')) {
			menu.style.left = menu.style.top = '';
			return;
		}
		var anchor = rmAnchor();
		if (!anchor) return;
		var rect = anchor.getBoundingClientRect(),
			viewW = window.innerWidth,
			viewH = window.innerHeight;
		var menuW = menu.offsetWidth,
			menuH = menu.offsetHeight;
		var x = Math.max(8, Math.min(rect.right - menuW, viewW - menuW - 8));
		var y = rect.bottom + 4;
		if (y + menuH > viewH - 8 && rect.top - menuH - 4 >= 8) y = rect.top - menuH - 4;
		y = Math.max(8, Math.min(y, viewH - menuH - 8));
		menu.style.left = x + 'px';
		menu.style.top = y + 'px';
	}

	var _menuWatchOn = false;
	function watchMenuOutside() {
		if (_menuWatchOn) return;
		_menuWatchOn = true;
		document.addEventListener(
			'mousedown',
			function (evt) {
				if (!_rm) return;
				var menu = menuNode();
				if (menu && menu.contains(evt.target)) return;
				// the row's own "..." closes it through its click handler
				var moreBtn = evt.target.closest && evt.target.closest('.ht-rmore');
				if (
					moreBtn &&
					moreBtn.closest('.ht-item') &&
					moreBtn.closest('.ht-item').dataset.id === String(_rm.id)
				)
					return;
				if (evt.target.id === 'htRowMenuBg') return;
				closeRowMenu(false);
			},
			true,
		);
		// Follow the row while the list scrolls; a resize may swap menu and sheet.
		document.addEventListener(
			'scroll',
			function () {
				if (_rm) placeRowMenu();
			},
			true,
		);
		window.addEventListener('resize', function () {
			if (_rm) drawRowMenu(false);
		});
	}

	function rowMenuKeydown(evt) {
		var menu = menuNode();
		if (!menu) return;
		if (evt.key === 'Escape') {
			evt.preventDefault();
			evt.stopPropagation();
			return closeRowMenu(true);
		}
		if (evt.key === 'Tab') {
			closeRowMenu(false);
			return;
		}
		var items = [].slice.call(menu.querySelectorAll('.ht-rm-it'));
		if (!items.length) return;
		var pos = items.indexOf(document.activeElement);
		if (evt.key === 'ArrowDown') {
			evt.preventDefault();
			items[(pos + 1) % items.length].focus();
		} else if (evt.key === 'ArrowUp') {
			evt.preventDefault();
			items[(pos - 1 + items.length) % items.length].focus();
		} else if (evt.key === 'Home') {
			evt.preventDefault();
			items[0].focus();
		} else if (evt.key === 'End') {
			evt.preventDefault();
			items[items.length - 1].focus();
		} else if (
			evt.key === 'ArrowRight' &&
			document.activeElement &&
			document.activeElement.dataset.act === 'tags'
		) {
			evt.preventDefault();
			document.activeElement.click();
		} else if (evt.key === 'ArrowLeft' && _rm && _rm.view === 'tags') {
			evt.preventDefault();
			_rm.view = 'main';
			_rm.kb = true;
			drawRowMenu(true);
		}
	}

	function rowMenuClick(evt) {
		var item = evt.target.closest && evt.target.closest('.ht-rm-it');
		if (!item || !_rm) return;
		evt.stopPropagation();
		var action = item.dataset.act,
			convId = _rm.id;
		_rm.err = '';
		if (action === 'tags') {
			_rm.view = 'tags';
			_rm.kb = true;
			return drawRowMenu(true);
		}
		if (action === 'back') {
			_rm.view = 'main';
			_rm.kb = true;
			return drawRowMenu(true);
		}
		if (action === 'tag') return menuToggleTag(convId, parseInt(item.dataset.tag, 10), item);
		if (action === 'tag_new') return menuAddTag(convId);
		if (action === 'copy') return menuCopyId(convId);
		if (action === 'profile') {
			closeRowMenu(false);
			return openProfileSheet(convId);
		}
		if (action === 'block') return menuBlock(convId);
		if (action === 'unblock') return menuUnblock(convId);
		if (action === 'leave') return menuLeave(convId);
		if (action === 'delete') return menuDelete(convId);
		if (action === 'rename') {
			closeRowMenu(false);
			return renameConv(convId);
		}
		runRowAction(convId, action);
	}

	function reportMenuError(convId, problem) {
		if (!_rm || _rm.id !== convId) return;
		_rm.err = window.t('ht.rm_err', { err: problem });
		drawRowMenu(false);
	}

	// Patch the row in place first, then reload quietly for order and counts.
	async function runRowAction(convId, action) {
		var conv = menuConv(convId);
		if (!conv) return closeRowMenu(false);
		try {
			if (action === 'read') {
				await api('/conversations/' + convId + '/read', { method: 'POST' });
				conv.unread_count = 0;
			} else if (action === 'unread') {
				await api('/conversations/' + convId + '/unread', { method: 'POST' });
				conv.unread_count = Math.max(1, conv.unread_count || 0);
			} else if (action === 'pin' || action === 'unpin') {
				await api('/conversations/' + convId + '/pin', {
					method: 'POST',
					body: fd({ pinned: action === 'pin' ? '1' : '0' }),
				});
				conv.pinned = action === 'pin' ? 1 : 0;
			} else if (action === 'hide' || action === 'unhide') {
				await api('/conversations/' + convId + '/hide', {
					method: 'POST',
					body: fd({ hidden: action === 'hide' ? '1' : '0' }),
				});
				conv.hidden = action === 'hide' ? 1 : 0;
				// Remove the row from a list it no longer fits (hidden vs normal); a search shows both, so
				// there only its hidden mark changes.
				if (!_q)
					_items = _items.filter(function (item) {
						return item.id !== convId || (_statusLoc === 'hidden') === !!item.hidden;
					});
			} else if (action === 'mode_ai' || action === 'mode_draft' || action === 'mode_human') {
				var nextMode = action.slice(5);
				if (modeOf(conv) === nextMode) return closeRowMenu(true);
				await api('/conversations/' + convId + '/mode', {
					method: 'POST',
					body: fd({ mode: nextMode }),
				});
				conv.mode = nextMode;
				if (_conv && _conv.id === convId) {
					_conv.mode = nextMode;
					_threadSig = '';
					loadThread(false);
				}
			} else return;
		} catch (err) {
			return reportMenuError(convId, err.message);
		}
		closeRowMenu(!!(_rm && _rm.kb)); // return keyboard users to the row's "..."
		_listSig = '';
		drawList();
		load(true);
	}

	// ---- profile, block, delete
	function displayNameOf(conv) {
		return (conv && (conv.title || conv.customer_name || conv.external_chat_id)) || '';
	}

	// The list row and the open chat are separate objects: copy block, unblock and leave flags
	// across and redraw the open chat's head and Info right away.
	function syncOpen(convId, conv) {
		if (!_conv || _conv.id !== convId) return;
		if (_conv !== conv) {
			_conv.metadata = conv.metadata;
			_conv.mode = conv.mode;
			_conv.hidden = conv.hidden;
		}
		forgetThread(convId);
		_threadSig = '';
		drawThread();
	}

	async function openProfileSheet(convId) {
		var conv = menuConv(convId) || (_conv && _conv.id === convId ? _conv : null) || { id: convId };
		var sheet = el(
			'<div class="ht-modal"><div class="ht-form ht-prof" role="dialog" aria-label="' +
				esc(window.t('ht.rm_profile')) +
				'">' +
				'<div class="ht-prof-body">' +
				spin() +
				' ' +
				esc(window.t('ht.prof_loading')) +
				'</div>' +
				'<div class="ht-form-acts"><button class="s-btn-ghost ht-close" type="button">' +
				esc(window.t('common.close')) +
				'</button></div>' +
				'</div></div>',
		);
		document.body.appendChild(sheet);
		var close = function () {
			if (sheet.parentNode) sheet.parentNode.removeChild(sheet);
		};
		sheet.onmousedown = function (evt) {
			if (evt.target === sheet) close();
		};
		sheet.querySelector('.ht-close').onclick = close;
		var bodyEl = sheet.querySelector('.ht-prof-body');
		try {
			var profile = await api('/conversations/' + convId + '/profile');
			var displayName = profile.name || displayNameOf(conv);
			bodyEl.innerHTML =
				(profile.picture
					? '<img class="ht-prof-pic" alt="" src="' + esc(profile.picture) + '">'
					: '<span class="ht-prof-pic ht-prof-none">' +
						esc(
							String(displayName || '?')
								.charAt(0)
								.toUpperCase(),
						) +
						'</span>') +
				'<div class="ht-prof-name"><b>' +
				esc(displayName) +
				'</b>' +
				(profile.username
					? '<small>' +
						esc(profile.username.charAt(0) === '@' ? profile.username : '@' + profile.username) +
						'</small>'
					: '') +
				'</div>' +
				(profile.phone
					? '<div class="ht-prof-row">' + ic('phone') + ' ' + esc(profile.phone) + '</div>'
					: '') +
				(profile.url
					? '<a class="s-btn ht-prof-open" href="' +
						esc(profile.url) +
						'" target="_blank" rel="noopener">' +
						ic('external-link') +
						' ' +
						esc(window.t('ht.prof_open')) +
						'</a>'
					: '') +
				(profile.note ? '<div class="ht-prof-note">' + esc(profile.note) + '</div>' : '');
		} catch (err) {
			bodyEl.innerHTML =
				'<div class="ht-prof-note">' + ic('triangle-alert') + ' ' + esc(err.message) + '</div>';
		}
	}

	async function menuBlock(convId) {
		var conv = menuConv(convId);
		if (!conv) return closeRowMenu(false);
		closeRowMenu(false);
		var filters = window.NaotaConvFilters,
			kind = filters.chatKind(conv),
			blocksRemote = filters.platformActs(conv).indexOf('block') >= 0;
		var question = !blocksRemote
			? 'ht.block_q_local'
			: kind === 'zalo_private'
				? 'ht.block_q_zalo'
				: 'ht.block_q_fb';
		if (!confirm(window.t(question, { ten: displayNameOf(conv) }))) return;
		try {
			await api('/conversations/' + convId + '/block', { method: 'POST' });
			conv.metadata = Object.assign({}, conv.metadata || {}, { blocked: true });
			conv.mode = 'human';
			conv.hidden = 1;
			if (!_q)
				_items = _items.filter(function (item) {
					return item.id !== convId || _statusLoc === 'hidden';
				});
			syncOpen(convId, conv);
			alert(
				window.t(blocksRemote ? 'ht.blocked' : 'ht.blocked_local', { ten: displayNameOf(conv) }),
			);
		} catch (err) {
			alert(window.t('ht.rm_err', { err: err.message }));
		}
		_listSig = '';
		drawList();
		load(true);
	}

	async function menuUnblock(convId) {
		var conv = menuConv(convId);
		if (!conv) return closeRowMenu(false);
		closeRowMenu(false);
		if (!confirm(window.t('ht.unblock_q', { ten: displayNameOf(conv) }))) return;
		try {
			var resp = await api('/conversations/' + convId + '/unblock', { method: 'POST' });
			var meta = Object.assign({}, conv.metadata || {});
			delete meta.blocked;
			conv.metadata = meta;
			conv.hidden = 0;
			if (resp && resp.conversation) conv.mode = resp.conversation.mode;
			if (!_q && _statusLoc === 'hidden')
				_items = _items.filter(function (item) {
					return item.id !== convId;
				});
			syncOpen(convId, conv);
		} catch (err) {
			alert(window.t('ht.rm_err', { err: err.message }));
		}
		_listSig = '';
		drawList();
		load(true);
	}

	// Rename from the "..." menu or the Info pencil. The server renames on the platform where it
	// can and always in NAOSO; a platform refusal comes back as warning.
	async function renameConv(convId) {
		var conv = menuConv(convId);
		if (!conv) return;
		var filters = window.NaotaConvFilters,
			editor = window.NaotaTextEdit,
			currentName = displayNameOf(conv);
		if (!editor || !editor.open) return;
		var result = null;
		var done = await editor.open({
			title: window.t('ht.rename_t', { ten: currentName }),
			value: conv.title || currentName,
			max: 120,
			placeholder: window.t('ht.rename_ph'),
			hint: filters && filters.renameHint ? filters.renameHint(conv) : '',
			saveLabel: window.t('ht.rename_save'),
			singleLine: true,
			save: async function (typed) {
				try {
					result = await api('/conversations/' + convId + '/rename', {
						method: 'POST',
						body: fd({ name: typed }),
					});
					return '';
				} catch (err) {
					return err.message || String(err);
				}
			},
		});
		if (!done || !result) return;
		var updated = result.conversation || {};
		[conv, _conv && _conv.id === convId ? _conv : null]
			.concat(
				_items.filter(function (item) {
					return item.id === convId;
				}),
			)
			.forEach(function (other) {
				if (!other) return;
				other.title = updated.title || other.title;
				if (updated.customer_name != null) other.customer_name = updated.customer_name;
			});
		syncOpen(convId, conv);
		_headSig = '';
		_listSig = '';
		drawList();
		load(true);
		var chanName = conv.channel_label || conv.channel || '';
		if (result.warning) alert(result.warning);
		else if (!result.unchanged)
			toast(
				window.t(result.remote ? 'ht.renamed_remote' : 'ht.renamed', {
					ten: updated.title || '',
					kenh: chanName,
				}),
			);
	}

	// Drop a chat for good (delete, or leaving its group) from the list, the open view and the
	// cache. _gone filters a list answer that was already in flight when the delete landed.
	var _gone = {};
	function dropConv(convId) {
		_gone[convId] = true;
		_items = _items.filter(function (item) {
			return item.id !== convId;
		});
		if (_chon === convId) closeThread();
		forgetThread(convId);
		if (_conv && _conv.id === convId) _conv = null; // not the fallback of a later menu action
		_listSig = '';
		drawList();
		load(true);
	}

	// Leaving a group deletes its chat from NAOSO too; the confirmation says so.
	async function menuLeave(convId) {
		var conv = menuConv(convId);
		if (!conv) return closeRowMenu(false);
		closeRowMenu(false);
		var name = displayNameOf(conv);
		if (!confirm(window.t('ht.leave_q', { ten: name }))) return;
		try {
			await api('/conversations/' + convId + '/leave', { method: 'POST' });
		} catch (err) {
			return alert(window.t('ht.rm_err', { err: err.message }));
		}
		dropConv(convId);
		toast(window.t('ht.left', { ten: name }));
	}

	async function menuDelete(convId) {
		var conv = menuConv(convId);
		if (!conv) return closeRowMenu(false);
		closeRowMenu(false);
		var filters = window.NaotaConvFilters,
			kind = filters.chatKind(conv),
			deletesRemote = filters.platformActs(conv).indexOf('delete_remote') >= 0;
		var question =
			kind === 'fb_comment'
				? 'ht.del_q_fbc'
				: kind === 'ig_comment'
					? 'ht.del_q_igc'
					: kind === 'threads_comment'
						? 'ht.del_q_thc'
						: deletesRemote
							? 'ht.del_q_zalo'
							: kind === 'messenger_dm' || kind === 'ig_dm'
								? 'ht.del_q_meta'
								: 'ht.del_q_local';
		var name = displayNameOf(conv);
		if (!confirm(window.t(question, { ten: name }))) return;
		try {
			await api('/conversations/' + convId + '/delete', { method: 'POST' });
		} catch (err) {
			return alert(window.t('ht.rm_err', { err: err.message }));
		}
		dropConv(convId);
		toast(window.t('ht.deleted', { ten: name }));
	}

	async function menuToggleTag(targetId, tagNum, sourceBtn) {
		var conv = menuConv(targetId);
		if (!conv || !tagNum) return;
		var adding = !(conv.tags || []).some(function (existing) {
			return existing.id === tagNum;
		});
		try {
			var resp = await api('/conversations/' + targetId + '/tags', {
				method: 'POST',
				body: fd({ tag_id: tagNum, on: adding ? '1' : '0' }),
			});
			_items.forEach(function (item) {
				if (item.id === targetId) item.tags = resp.tags || [];
			});
			if (_conv && _conv.id === targetId) {
				_conv.tags = resp.tags || [];
				_headSig = metaSig();
				drawTagRow();
			}
		} catch (err) {
			return reportMenuError(targetId, err.message);
		}
		// Toggling tags keeps the menu open on the same row with focus.
		if (_rm && _rm.id === targetId) {
			var tagAttr = sourceBtn && sourceBtn.dataset.tag;
			drawRowMenu(false);
			var refocus =
				tagAttr && menuNode() && menuNode().querySelector('.ht-rm-tag[data-tag="' + tagAttr + '"]');
			if (refocus) refocus.focus();
		}
		_listSig = '';
		drawList();
		load(true);
	}

	// New tags are made in the chat's tag picker: open the chat with the picker shown.
	async function menuAddTag(targetId) {
		closeRowMenu(false);
		await openConv(targetId);
		_tagPop = true;
		_tagEdit = 0;
		_tagErr = '';
		if (!infoOpen() || _infoTab !== 'info') {
			_infoTab = 'info';
			setInfo(true);
		}
		drawTagRow();
		var nameInput = _host && _host.querySelector('.ht-tagpop-nname');
		if (nameInput) nameInput.focus();
	}

	// Try the Clipboard API (https or localhost), then select + execCommand, then show the value
	// selected for manual copy.
	async function copyText(value) {
		try {
			if (navigator.clipboard && window.isSecureContext) {
				await navigator.clipboard.writeText(value);
				return true;
			}
		} catch (err) {
			// next fallback
		}
		try {
			var area = document.createElement('textarea');
			area.value = value;
			area.setAttribute('readonly', '');
			area.style.cssText = 'position:fixed;top:0;left:0;opacity:0;font-size:16px;';
			document.body.appendChild(area);
			area.select();
			area.setSelectionRange(0, value.length);
			var copied = !!(document.execCommand && document.execCommand('copy'));
			document.body.removeChild(area);
			return copied;
		} catch (err) {
			return false;
		}
	}

	async function menuCopyId(convId) {
		var conv = menuConv(convId);
		if (!conv || !conv.contact) return;
		var copied = await copyText(String(conv.contact));
		if (!_rm || _rm.id !== convId) return;
		if (!copied) {
			_rm.view = 'copy';
			return drawRowMenu(false);
		}
		_rm.done = 'copy';
		drawRowMenu(false);
		var item = menuNode() && menuNode().querySelector('.ht-rm-it[data-act="copy"]');
		if (item) item.focus();
		setTimeout(function () {
			if (_rm && _rm.id === convId && _rm.done === 'copy') closeRowMenu(true);
		}, 1100);
	}

	// ---- one conversation
	async function openConv(convId) {
		closeRowMenu(false);
		if (convId !== _chon) {
			_pinsOpen = false;
			_pinMenu = '';
			_tagPop = false;
			_tagEdit = 0;
			_tagErr = '';
			_draftEdit = null;
			_noteEdit = null;
			_ctEdit = null;
			_privFor = null;
			_cmtReply = null;
			_msheet = false;
			dropMic();
		}
		rememberThread();
		_chon = convId;
		_threadSig = '';
		_actNote = null;
		_msgs = [];
		_olderLeft = false;
		_olderLoading = false;
		_headSig = ''; // other chat: start again from the newest messages
		_host.querySelector('.ht-wrap').classList.add('thread-on');
		// React at once: move the highlight instead of redrawing the list and show the cached copy
		// (or a loading line); only newer messages are fetched.
		markRow(convId);
		var cached = _threadCache[convId];
		if (cached) {
			_conv = cached.conv;
			_msgs = cached.msgs.slice();
			_olderLeft = cached.conCu;
			_silence = cached.silence;
			_running = cached.running;
			_pins = cached.pins || [];
			_headSig = metaSig();
			_threadSig = 'x';
			drawThread();
		} else {
			_pins = [];
			stashBox();
			var threadEl = _host.querySelector('.ht-thread');
			if (threadEl)
				threadEl.innerHTML =
					'<div class="ht-empty ht-thread-empty pg-loading">' +
					esc(window.t('common.loading')) +
					'</div>';
		}
		// read=1 marks it read in the same request, so it leaves "Needs you" without an extra call.
		await loadThread(false, true);
		load(true);
	}

	// Move the open highlight to row convId without a full redraw.
	function markRow(convId) {
		var listEl = _host && _host.querySelector('.ht-list');
		if (!listEl) return;
		var prevRow = listEl.querySelector('.ht-item.on');
		if (prevRow) prevRow.classList.remove('on');
		var rowEl = listEl.querySelector('.ht-item[data-id="' + convId + '"]');
		if (rowEl) rowEl.classList.add('on');
	}

	// Cache the chat being left (its last CACHE_TIN messages) for a fast return.
	function rememberThread() {
		if (!_chon || !_msgs.length || !_conv || _conv.id !== _chon) return;
		var trim = _msgs.length > CACHE_TIN;
		_threadCache[_chon] = {
			conv: _conv,
			msgs: trim ? _msgs.slice(-CACHE_TIN) : _msgs.slice(),
			conCu: _olderLeft || trim,
			silence: _silence,
			running: _running,
			pins: _pins,
		};
		_cacheOrder = _cacheOrder
			.filter(function (key) {
				return key !== _chon;
			})
			.concat([_chon]);
		while (_cacheOrder.length > CACHE_CHAT) delete _threadCache[_cacheOrder.shift()];
	}
	function forgetThread(convId) {
		delete _threadCache[convId];
		_cacheOrder = _cacheOrder.filter(function (key) {
			return key !== convId;
		});
	}

	function closeThread() {
		dropMic();
		rememberThread();
		_chon = null;
		_msgs = [];
		_infoN = false;
		_msheet = false;
		_privFor = null;
		_cmtReply = null;
		var wrap = _host.querySelector('.ht-wrap');
		if (wrap) wrap.classList.remove('thread-on');
		stashBox();
		var threadEl = _host.querySelector('.ht-thread');
		if (threadEl)
			threadEl.innerHTML =
				'<div class="ht-empty ht-thread-empty">' +
				ic('messages-square') +
				'<div>' +
				esc(window.t('ht.chon_mot')) +
				'</div></div>';
		paintInfo();
		drawList();
	}

	// waitFor (optional): promise to await before drawing, as in load().
	async function loadThread(quiet, markRead, waitFor) {
		if (!_chon) return;
		var convId = _chon;
		var threadEl = _host.querySelector('.ht-thread');
		if (!threadEl) return;
		// Empty thread: fetch the newest page. Otherwise ask only for messages after the last one,
		// so the reader is not pulled away and the thread is not redrawn.
		var firstLoad = !_msgs.length;
		var incoming = [];
		try {
			var data = await api(
				'/conversations/' +
					convId +
					'/messages?' +
					(firstLoad ? 'limit=' + MSG_PAGE : 'after=' + _msgs[_msgs.length - 1].id + '&limit=200') +
					(markRead ? '&read=1' : ''),
			);
			if (waitFor) await waitFor;
			if (_chon !== convId) return;
			_conv = data.conversation;
			_silence = data.bot_silence || null;
			_running = !!data.bot_running;
			_pins = data.pins || [];
			if (firstLoad) {
				_msgs = data.messages || [];
				_olderLeft = !!data.has_more;
			} else {
				// Overlapping requests may both return a message: keep only those newer than the real last one.
				var lastId = _msgs.length ? _msgs[_msgs.length - 1].id : 0;
				incoming = (data.messages || []).filter(function (msg) {
					return msg.id > lastId;
				});
				_msgs = _msgs.concat(incoming);
				// Zalo delivery metadata on recent A.I. messages changes after sending; after=id never returns
				// such edits, so re-read the last 30 while one is pending and repaint when the outcome lands.
				// Older ones must not keep this second request alive.
				if (
					_msgs.slice(-30).some(function (msg) {
						return (
							msg.metadata &&
							msg.metadata.zalo_delivery &&
							msg.metadata.zalo_delivery.state === 'sending'
						);
					})
				) {
					var recent = await api('/conversations/' + convId + '/messages?limit=30');
					if (_chon !== convId) return;
					var recentById = {};
					(recent.messages || []).forEach(function (msg) {
						recentById[msg.id] = msg;
					});
					var receiptChanged = false;
					_msgs = _msgs.map(function (msg) {
						var latest = recentById[msg.id];
						var prevState =
							msg.metadata && msg.metadata.zalo_delivery && msg.metadata.zalo_delivery.state;
						var nextState =
							latest &&
							latest.metadata &&
							latest.metadata.zalo_delivery &&
							latest.metadata.zalo_delivery.state;
						if (prevState === 'sending' && nextState && nextState !== prevState) {
							receiptChanged = true;
							return latest;
						}
						return msg;
					});
					if (receiptChanged) _threadSig = '';
				}
			}
		} catch (err) {
			// A cached chat that is gone on the server: forget it so the next open starts fresh.
			if (markRead) forgetThread(convId);
			if (!quiet && firstLoad)
				threadEl.innerHTML =
					'<div class="ht-empty">' +
					esc(window.t('ht.loi_tai')) +
					' ' +
					esc(err.message) +
					'</div>';
			return;
		}
		// Redraw the head (name, switches, status, actions, silence reason) only when its inputs
		// change or _threadSig is cleared; otherwise append new messages.
		var metaNow = metaSig();
		if (firstLoad || !_threadSig || metaNow !== _headSig || !threadEl.querySelector('.ht-msgs')) {
			_headSig = metaNow;
			_threadSig = 'x';
			drawThread();
			return;
		}
		// The private chat view hides the thread's comments; new ones wait in _msgs.
		if (incoming.length && !privOn(_conv)) appendMessages(incoming);
		if (pinSig() !== _pinSig) drawPins();
	}

	// Signature of everything the head depends on, including who wrote the last message (it
	// toggles "answer this one for me").
	function metaSig() {
		var conv = _conv || {},
			lastMsg = _msgs[_msgs.length - 1] || {};
		return JSON.stringify([
			conv.id,
			conv.mode,
			conv.bot_id,
			conv.bot_name,
			conv.title,
			conv.customer_name,
			conv.channel,
			conv.chat_type,
			conv.account_name,
			conv.tags || [],
			conv.contact || '',
			conv.email || '',
			conv.note || '',
			conv.profile_at || 0,
			conv.who,
			conv.who_code,
			conv.ai_allowed,
			conv.ai_pending,
			conv.draft || null,
			conv.reply_when,
			conv.reply_when_own || '',
			conv.reply_when_bot || '',
			conv.yield_min,
			!!(conv.metadata && conv.metadata.blocked),
			!!(conv.metadata && conv.metadata.left),
			_silence,
			_running,
			lastMsg.sender_type,
			(conv.metadata && conv.metadata.post) || null,
		]);
	}

	// Append messages before the silence line. Follow them down if at the bottom; stay put if reading.
	function appendMessages(incoming) {
		var msgsEl = _host && _host.querySelector('.ht-thread .ht-msgs');
		if (!msgsEl) return drawThread();
		var atBottom = msgsEl.scrollHeight - msgsEl.scrollTop - msgsEl.clientHeight < 80;
		var markup = incoming.map(renderMessage).join('');
		var silentLine = msgsEl.querySelector('.ht-silent');
		if (silentLine) silentLine.insertAdjacentHTML('beforebegin', markup);
		else msgsEl.insertAdjacentHTML('beforeend', markup);
		if (atBottom) msgsEl.scrollTop = msgsEl.scrollHeight;
	}

	function olderBtnHtml() {
		return _olderLeft
			? '<button type="button" class="ht-older">' + esc(window.t('ht.tin_cu')) + '</button>'
			: '';
	}

	// Near the top (or on click) load an older page and prepend it, keeping the reading spot by
	// measuring from the bottom.
	async function loadOlder() {
		if (_olderLoading || !_olderLeft || !_chon || !_msgs.length || !_host) return;
		var convId = _chon;
		var msgsEl = _host.querySelector('.ht-thread .ht-msgs');
		if (!msgsEl) return;
		_olderLoading = true;
		var olderBtn = msgsEl.querySelector('.ht-older');
		if (olderBtn) {
			olderBtn.disabled = true;
			olderBtn.classList.add('busy');
			olderBtn.textContent = window.t('common.loading');
		}
		var hasMore = false;
		try {
			var data = await api(
				'/conversations/' + convId + '/messages?before=' + _msgs[0].id + '&limit=' + MSG_PAGE,
			);
			// Chat switched or private view opened meanwhile: drop the older page.
			if (_chon !== convId || privOn(_conv)) {
				_olderLoading = false;
				return;
			}
			var older = data.messages || [];
			_olderLeft = !!data.has_more && older.length > 0;
			var msgsNow = _host.querySelector('.ht-thread .ht-msgs');
			if (older.length && msgsNow) {
				_msgs = older.concat(_msgs);
				var fromBottom = msgsNow.scrollHeight - msgsNow.scrollTop;
				var oldBtn = msgsNow.querySelector('.ht-older');
				if (oldBtn) oldBtn.parentNode.removeChild(oldBtn);
				msgsNow.insertAdjacentHTML(
					'afterbegin',
					olderBtnHtml() + older.map(renderMessage).join(''),
				);
				msgsNow.scrollTop = msgsNow.scrollHeight - fromBottom;
				wireOlderBtn(msgsNow);
				hasMore =
					_olderLeft &&
					msgsNow.clientHeight > 0 &&
					msgsNow.scrollHeight <= msgsNow.clientHeight + 40; // short page that cannot scroll yet: keep loading
			} else if (olderBtn) {
				olderBtn.disabled = false;
				olderBtn.classList.remove('busy');
				olderBtn.textContent = window.t('ht.tin_cu');
			}
		} catch (err) {
			if (olderBtn) {
				olderBtn.disabled = false;
				olderBtn.classList.remove('busy');
				olderBtn.textContent = window.t('ht.tin_cu');
			}
		}
		_olderLoading = false;
		if (hasMore) loadOlder();
	}

	function wireOlderBtn(msgsEl) {
		var olderBtn = msgsEl.querySelector('.ht-older');
		if (olderBtn) olderBtn.onclick = loadOlder;
	}

	function modeOf(conv) {
		return conv && conv.mode === 'human' ? 'human' : conv && conv.mode === 'draft' ? 'draft' : 'ai';
	}

	// Chat column: head with the Info button, the "who replies" bar coloured by handler (three
	// modes, or the allow/let A.I. actions) with one status sentence, the messages, the draft
	// box and the composer with an A.I. reply button next to Send.
	function drawThread() {
		var threadEl = _host.querySelector('.ht-thread');
		if (!threadEl) return;
		var view = window.NaotaInboxV5;
		var conv = _conv || {};
		var name = conv.title || conv.customer_name || conv.external_chat_id;
		var canSend = canDo(conv.channel, 'tra_loi_tu_naota');
		var scroller = threadEl.querySelector('.ht-msgs');
		var atBottom =
			!scroller || scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
		var fromBottom = scroller ? scroller.scrollHeight - scroller.scrollTop : 0; // redraw while reading mid thread: keep the spot, measured from the bottom
		// Keep half typed text and the caret through the redraw.
		var prevInput = threadEl.querySelector('.ib-cin textarea');
		var typedText = prevInput ? prevInput.value : '',
			wasTyping = !!(prevInput && document.activeElement === prevInput);
		// A different box (public reply, private message or another chat): typed words stay with
		// their own box so nothing lands in the wrong place.
		var prevKey = prevInput ? prevInput.getAttribute('data-box') || '' : '',
			nextKey = boxKeyOf(conv);
		if (prevKey !== nextKey) {
			// Coming from a loading line: only this box's saved words return.
			if (prevKey) {
				if (typedText) _boxText[prevKey] = typedText;
				else delete _boxText[prevKey];
			}
			typedText = _boxText[nextKey] || '';
			delete _boxText[nextKey];
		}
		var prevDraft = threadEl.querySelector('.ib-draft-t'),
			wasEditing = !!(prevDraft && document.activeElement === prevDraft);
		var whoKey = view && view.WHO.indexOf(conv.who) >= 0 ? conv.who : 'log';
		var modeBar = view ? view.modeBarHtml(conv, ic) : '';
		var hasThreeModes = !!(conv.bot_id && conv.ai_allowed);
		var sentence = view ? view.whoLabel(whoKey) + ': ' + view.whoSentence(conv) : '';
		// If the A.I. may answer here, the three modes sit in the head (a chip with a sheet in narrow
		// columns) and the bar shows only when the owner is needed; otherwise the bar holds the actions.
		var quietMode = hasThreeModes && whoKey !== 'you';
		var filters = window.NaotaConvFilters;
		var tagChips = filters && conv.tags && conv.tags.length ? filters.tagChips(conv.tags, 3) : '';
		var listed =
			_items.filter(function (item) {
				return item.id === conv.id;
			})[0] || {};
		var msgCount = Number(conv.message_count || listed.message_count) || 0;
		var priv = privOn(conv);
		threadEl.innerHTML = priv
			? privateViewHtml(conv, priv) + composeHtml(conv)
			: '<div class="ht-head">' +
				'<button type="button" class="s-btn-ghost ht-back" aria-label="' +
				esc(window.t('ib.back')) +
				'">' +
				ic('arrow-left') +
				'</button>' +
				avatarMarkup(conv, name) +
				'<div class="ht-head-text"><span class="ib-hname"><strong>' +
				esc(name) +
				'</strong>' +
				'<span class="ib-htags">' +
				tagChips +
				'<button type="button" class="ib-htag-add" aria-label="' +
				esc(window.t('ht.tag_title')) +
				'">' +
				ic('plus') +
				'<span>' +
				esc(window.t('ht.tag_btn')) +
				'</span></button></span></span>' +
				'<small>' +
				chipOf(conv) +
				(accLabel(conv) ? ' · ' + esc(accLabel(conv)) : '') +
				(conv.chat_type === 'group' ? ' · ' + esc(window.t('ht.nhom')) : '') +
				(msgCount ? ' · ' + esc(window.t('sess.msgs', { count: msgCount })) : '') +
				'</small></div>' +
				(hasThreeModes
					? '<span class="ib-hmode" title="' +
						esc(sentence) +
						'">' +
						modeBar +
						'</span>' +
						(view ? view.modeChipHtml(conv, ic) : '')
					: '') +
				(conv.bot_id
					? '<button type="button" class="s-btn-ghost ib-agent-btn" aria-expanded="' +
						(infoOpen() && _infoTab === 'agent') +
						'" aria-label="' +
						esc(window.t('ib.ag_open')) +
						'" title="' +
						esc(window.t('ib.ag_open')) +
						'">' +
						ic('messages-square') +
						'</button>'
					: '') +
				'<button type="button" class="s-btn-ghost ib-info-btn" aria-expanded="' +
				(infoOpen() && _infoTab !== 'agent') +
				'" aria-label="' +
				esc(window.t('ib.info_t')) +
				'" title="' +
				esc(window.t('ib.info_t')) +
				'">' +
				ic('info') +
				'</button>' +
				'</div>' +
				postPreviewHtml(conv) +
				'<div class="ib-aibar w-' +
				whoKey +
				'"' +
				(quietMode ? ' hidden' : '') +
				'>' +
				'<span class="ib-say"><span class="ib-dot w-' +
				whoKey +
				'"></span><span><b>' +
				esc(view ? view.whoLabel(whoKey) : '') +
				':</b> ' +
				esc(view ? view.whoSentence(conv) : '') +
				'</span></span>' +
				(hasThreeModes
					? conv.mode === 'human'
						? '<button type="button" class="ib-link ib-back-ai">' +
							esc(window.t('ib.back_ai')) +
							'</button>'
						: ''
					: modeBar) +
				'</div>' +
				pinBarSlot() +
				'<div class="ht-msgs">' +
				olderBtnHtml() +
				_msgs.map(renderMessage).join('') +
				renderSilenceLine(conv) +
				'</div>' +
				(canSend
					? composeHtml(conv)
					: '<div class="ht-foot">' +
						esc(window.t('ht.kenh_khong_gui', { kenh: channelLabel(conv.channel) })) +
						'</div>') +
				'<div class="ib-msheet"' +
				(_msheet && hasThreeModes ? '' : ' hidden') +
				'>' +
				(_msheet && hasThreeModes && view ? view.modeSheetHtml(conv, ic) : '') +
				'</div>';
		var postImage = threadEl.querySelector('.ib-post-img img');
		if (postImage)
			postImage.onerror = function () {
				postImage.remove();
			};
		var adCommentsBtn = threadEl.querySelector('.ib-ad-cmt');
		if (adCommentsBtn)
			adCommentsBtn.onclick = function () {
				filterToPost(adCommentsBtn.dataset.post);
			};
		// Back from the private view returns to the comment thread.
		threadEl.querySelector('.ht-back').onclick = priv ? closePrivate : closeThread;
		var infoBtn = threadEl.querySelector('.ib-info-btn');
		if (infoBtn)
			infoBtn.onclick = function () {
				openPanel('info');
			};
		var agentBtn = threadEl.querySelector('.ib-agent-btn');
		if (agentBtn)
			agentBtn.onclick = function () {
				openPanel('agent');
			};
		var tagAddBtn = threadEl.querySelector('.ib-htag-add');
		if (tagAddBtn)
			tagAddBtn.onclick = function () {
				_tagPop = true;
				_tagEdit = 0;
				_tagErr = '';
				_infoTab = 'info';
				setInfo(true);
			};
		var modeChip = threadEl.querySelector('.ib-mchip');
		if (modeChip)
			modeChip.onclick = function () {
				setSheet(true);
			};
		var modeSheet = threadEl.querySelector('.ib-msheet');
		if (modeSheet)
			modeSheet.onclick = function (evt) {
				var hit = evt.target.closest && evt.target.closest('[data-close], .ib-mso, .ib-mso-info');
				if (!hit) return;
				setSheet(false);
				if (hit.classList.contains('ib-mso')) setWho(conv, hit.dataset.m);
				else if (hit.classList.contains('ib-mso-info')) {
					_infoTab = 'info';
					setInfo(true);
				}
			};
		threadEl.querySelectorAll('.ib-m').forEach(function (modeBtn) {
			modeBtn.onclick = function () {
				setWho(conv, modeBtn.dataset.m);
			};
		});
		threadEl.querySelectorAll('.ib-allow').forEach(function (allowBtn) {
			allowBtn.onclick = function () {
				setWho(
					conv,
					allowBtn.dataset.on === '1' ? modeOf(conv) : 'off',
					allowBtn.dataset.on !== '1' && !!conv.ai_pending,
				);
			};
		});
		var backToAi = threadEl.querySelector('.ib-back-ai');
		if (backToAi)
			backToAi.onclick = function () {
				setWho(conv, 'ai');
			};
		var makeBotBtn = threadEl.querySelector('.ib-make-bot');
		if (makeBotBtn)
			makeBotBtn.onclick = function () {
				openBotMaker(conv);
			};
		var silentWhy = threadEl.querySelector('.ht-silent-why');
		if (silentWhy)
			silentWhy.onclick = function () {
				if (window.NaotaReplyPolicy)
					window.NaotaReplyPolicy.openPanel({ id: conv.bot_id, name: conv.bot_name || '' });
			};
		var askNowBtn = threadEl.querySelector('.ib-silent-ask');
		if (askNowBtn)
			askNowBtn.onclick = function () {
				askNow(conv);
			};
		var msgsEl = threadEl.querySelector('.ht-msgs');
		// Delegated comment actions so messages added later work too.
		msgsEl.onclick = function (evt) {
			var hit =
				evt.target &&
				evt.target.closest &&
				evt.target.closest('[data-cmt-reply], [data-cmt-priv], [data-cmt-open]');
			if (!hit) return;
			if (hit.hasAttribute('data-cmt-reply'))
				startCommentReply(conv, hit.getAttribute('data-cmt-reply'));
			else if (hit.hasAttribute('data-cmt-priv'))
				cmtPrivate(conv, hit.getAttribute('data-cmt-priv'));
			else openPrivateThread(conv, hit.getAttribute('data-cmt-open'));
		};
		if (priv) {
			// No older comments to load in the private view.
			msgsEl.onscroll = null;
		} else {
			if (atBottom) msgsEl.scrollTop = msgsEl.scrollHeight;
			else if (scroller) msgsEl.scrollTop = msgsEl.scrollHeight - fromBottom;
			wireOlderBtn(msgsEl);
			msgsEl.onscroll = function () {
				if (_olderLeft && msgsEl.scrollTop < 120) loadOlder();
			};
			if (_olderLeft && msgsEl.clientHeight > 0 && msgsEl.scrollHeight <= msgsEl.clientHeight + 40)
				loadOlder(); // short thread: keep loading older messages until it can scroll
		}
		var draftEl = threadEl.querySelector('.ib-draft-t');
		if (draftEl) {
			var draft = conv.draft || {};
			if (_draftEdit && _draftEdit.ts === draft.ts) draftEl.value = _draftEdit.text;
			// "Learn this reply" shows when a person shaped the draft (an order or an edit).
			var learnBox = threadEl.querySelector('.ib-dr-learn-c'),
				learnRow = threadEl.querySelector('.ib-dr-learn');
			var syncLearn = function () {
				if (learnRow)
					learnRow.hidden = !(
						String(draft.instruction || '').trim() ||
						draftEl.value.trim() !== String(draft.text || '').trim()
					);
			};
			if (learnBox) {
				if (_draftLearn && _draftLearn.ts === draft.ts) learnBox.checked = _draftLearn.on;
				learnBox.onchange = function () {
					_draftLearn = { ts: draft.ts, on: learnBox.checked };
				};
			}
			syncLearn();
			draftEl.oninput = function () {
				_draftEdit = { ts: draft.ts, text: draftEl.value };
				syncLearn();
			};
			if (wasEditing) draftEl.focus();
			threadEl.querySelector('.ib-dr-drop').onclick = function () {
				dropDraft(conv);
			};
			threadEl.querySelector('.ib-dr-redo').onclick = function () {
				aiReply(conv, draft.instruction || '', 'redo');
			};
			threadEl.querySelector('.ib-dr-send').onclick = function () {
				sendDraft(conv);
			};
		}
		var input = threadEl.querySelector('.ib-cin textarea');
		if (input) {
			input.value = typedText;
			if (wasTyping) {
				input.focus();
				try {
					input.setSelectionRange(typedText.length, typedText.length);
				} catch (err) {
					// ignore
				}
			}
			// Enter follows NaotaActs.enterSends: new line on phones, send on computers (Shift+Enter for
			// a new line), never during IME composition.
			var acts = window.NaotaActs,
				composeCtx = acts
					? acts.trackComposition(input)
					: function () {
							return false;
						};
			input.onkeydown = function (evt) {
				var shouldSend = acts
					? acts.enterSends(evt, composeCtx())
					: evt.key === 'Enter' && !evt.shiftKey && !evt.isComposing;
				if (shouldSend) {
					evt.preventDefault();
					sendReply(conv);
				}
			};
			// Single line box that grows with its content up to the CSS max height.
			var autoGrow = function () {
				input.style.height = 'auto';
				input.style.height = input.scrollHeight + 'px';
			};
			input.oninput = autoGrow;
			if (typedText) autoGrow();
			threadEl.querySelector('.ht-send').onclick = function () {
				sendReply(conv);
			};
			var plusBtn = threadEl.querySelector('.ib-plus'),
				fileInput = threadEl.querySelector('.ib-plus-in');
			if (plusBtn && fileInput) {
				plusBtn.onclick = function () {
					fileInput.click();
				};
				fileInput.onchange = function () {
					addFiles(conv, fileInput.files);
				};
				// Pasted or dropped files join the + button queue.
				wireFileDrop(conv, threadEl.querySelector('.ht-compose'));
			}
			threadEl.querySelectorAll('.ib-file-x').forEach(function (removeBtn) {
				removeBtn.onclick = function () {
					unqueueFile(conv, Number(removeBtn.getAttribute('data-i')) || 0);
				};
			});
			var cmtClose = threadEl.querySelector('.ht-cmt-x');
			if (cmtClose)
				cmtClose.onclick = function () {
					_privFor = null;
					_cmtReply = null;
					focusComposer();
				};
			var askBtn = threadEl.querySelector('.ib-ask');
			if (askBtn)
				askBtn.onclick = function () {
					aiReply(conv, input.value.trim(), 'ask');
				};
			var micBtn = threadEl.querySelector('.ib-mic');
			if (micBtn)
				micBtn.onclick = function () {
					toggleMic(conv);
				};
			// Read only while dictation fills the box; typing would be overwritten.
			input.readOnly = dictOn(conv);
		}
		wirePins(threadEl);
		paintInfo();
	}

	// Phone sheet for who replies, drawn inside the chat column so redraws keep it.
	function setSheet(open) {
		_msheet = !!open;
		var view = window.NaotaInboxV5,
			sheetEl = _host && _host.querySelector('.ht-thread .ib-msheet');
		if (!sheetEl || !view) return;
		sheetEl.hidden = !_msheet;
		sheetEl.innerHTML = _msheet ? view.modeSheetHtml(_conv || {}, ic) : '';
		var focusEl = _msheet ? sheetEl.querySelector('.ib-mso.on') : _host.querySelector('.ib-mchip');
		if (focusEl) focusEl.focus();
	}

	// ---- pinned messages
	// pin-bar.js builds the bar; this file keeps the list, draws it, saves changes through
	// POST /conversations/<id>/pins and jumps to a message. Pin from the icon under a bubble or
	// by long press on touch screens (msg-press.js).
	var MAX_PINS = 20; // server limit conversations.MAX_PINS
	function pinAuthor(pin) {
		var who = senderName(pin);
		if (!who && pin.sender_type === 'customer' && _conv && _conv.chat_type !== 'group')
			who = _conv.customer_name || _conv.title || '';
		return who;
	}
	function pinSig() {
		var pinBar = window.NaotaPinBar;
		return (pinBar ? pinBar.sig(_pins) : '') + '|' + (_pinsOpen ? 1 : 0) + '|' + _pinMenu;
	}
	function pinStripHtml() {
		var pinBar = window.NaotaPinBar;
		return pinBar
			? pinBar.barHtml(_pins, { open: _pinsOpen, menu: _pinMenu, ic: ic, who: pinAuthor })
			: '';
	}
	// Slot for the pin bar, drawn with the thread so measurements include it.
	function pinBarSlot() {
		var markup = pinStripHtml();
		_pinSig = pinSig();
		return (
			'<div class="ht-pinbar' +
			(_pinsOpen && _pins.length > 1 ? ' open' : '') +
			'"' +
			(markup ? '' : ' hidden') +
			'>' +
			markup +
			'</div>'
		);
	}
	function pinIdMap() {
		var map = {};
		_pins.forEach(function (pin) {
			map[pin.message_id] = true;
		});
		return map;
	}
	function pinButtonHtml(msgId, pinned) {
		var labelKey = pinned ? 'pin.unpin' : 'pin.pin';
		return (
			'<button type="button" class="ht-mpin" data-mpin="' +
			esc(msgId) +
			'" aria-pressed="' +
			(pinned ? 'true' : 'false') +
			'" aria-label="' +
			esc(window.t(labelKey)) +
			'" title="' +
			esc(window.t(labelKey)) +
			'">' +
			ic('pin') +
			'</button>'
		);
	}
	// Redraw only the bar and the pin marks that changed; a reader at the bottom stays there.
	function drawPins() {
		var barEl = _host && _host.querySelector('.ht-thread .ht-pinbar');
		if (!barEl) return;
		var msgsEl = _host.querySelector('.ht-thread .ht-msgs');
		var atBottom = !!(msgsEl && msgsEl.scrollHeight - msgsEl.scrollTop - msgsEl.clientHeight < 80);
		var markup = pinStripHtml();
		_pinSig = pinSig();
		barEl.innerHTML = markup;
		barEl.hidden = !markup;
		barEl.classList.toggle('open', _pinsOpen && _pins.length > 1);
		if (!msgsEl) return;
		var pinnedMap = pinIdMap();
		msgsEl.querySelectorAll('.ht-msg[data-mid]').forEach(function (msgEl) {
			var isPinned = !!pinnedMap[msgEl.dataset.mid];
			if (msgEl.classList.contains('pinned') === isPinned) return;
			msgEl.classList.toggle('pinned', isPinned);
			var pinBtn = msgEl.querySelector('.ht-mpin');
			if (pinBtn) pinBtn.outerHTML = pinButtonHtml(msgEl.dataset.mid, isPinned);
		});
		if (atBottom) msgsEl.scrollTop = msgsEl.scrollHeight;
	}

	async function pinAct(msgId, action, silent) {
		var convId = _chon;
		if (!convId || !msgId) return;
		_pinMenu = '';
		try {
			var data = await api('/conversations/' + convId + '/pins', {
				method: 'POST',
				body: fd({ message_id: msgId, action: action }),
			});
			if (_chon !== convId) return;
			_pins = data.pins || [];
			if (_pins.length < 2) _pinsOpen = false;
			drawPins();
			if (action === 'unpin' && !silent)
				toast(window.t('pin.unpinned'), function () {
					pinAct(msgId, 'pin', true);
				});
		} catch (err) {
			drawPins();
			toast(
				err.message === 'too_many'
					? window.t('pin.too_many', { n: MAX_PINS })
					: window.t('pin.err', { err: err.message }),
			);
		}
	}

	// Jump to a pinned message: load older pages until it is present, centre it, flash it.
	async function goToPin(msgId) {
		var convId = _chon;
		var pin = _pins.filter(function (entry) {
			return entry.message_id === msgId;
		})[0];
		if (pin && pin.gone) return toast(window.t('pin.gone'));
		var locate = function () {
			return _host && _host.querySelector('.ht-thread .ht-msgs .ht-msg[data-mid="' + msgId + '"]');
		};
		var target = locate();
		if (!target && _olderLeft) toast(window.t('pin.finding'));
		for (var tries = 0; !target && _olderLeft && _chon === convId && tries < 60; tries++) {
			if (_olderLoading)
				await new Promise(function (resolve) {
					setTimeout(resolve, 150);
				});
			else await loadOlder();
			target = locate();
		}
		if (_chon !== convId) return;
		if (!target) return toast(window.t('pin.gone'));
		var prevToast = document.getElementById('ibToast');
		if (prevToast && tries) prevToast.parentNode.removeChild(prevToast);
		target.scrollIntoView({ block: 'center', behavior: 'smooth' });
		target.classList.remove('pin-flash');
		void target.offsetWidth; // restart the flash on a repeated tap
		target.classList.add('pin-flash');
		setTimeout(function () {
			target.classList.remove('pin-flash');
		}, 2000);
	}

	function closePinMenus(restoreFocus) {
		if (!_pinMenu && !_pinsOpen) return;
		var menuId = restoreFocus && _pinMenu;
		_pinMenu = '';
		if (!menuId) _pinsOpen = false;
		drawPins();
		var focusEl =
			menuId && _host && _host.querySelector('.ht-pinbar [data-pin-menu="' + menuId + '"]');
		if (focusEl) focusEl.focus();
	}

	// One listener per thread column; the column survives content redraws.
	var _pinWatchOn = false;
	function wirePins(threadEl) {
		if (!threadEl || threadEl._pinsBound) return;
		threadEl._pinsBound = true;
		threadEl.addEventListener('click', function (evt) {
			var target =
				evt.target.closest &&
				evt.target.closest(
					'[data-pin-go],.pb-more,.pb-less,[data-pin-menu],[data-pin-act],[data-mpin]',
				);
			if (!target || !threadEl.contains(target)) return;
			evt.preventDefault();
			if (target.hasAttribute('data-pin-act'))
				return pinAct(Number(target.dataset.mid), target.dataset.pinAct);
			if (target.hasAttribute('data-mpin')) {
				var msgId = Number(target.dataset.mpin);
				return pinAct(msgId, pinIdMap()[msgId] ? 'unpin' : 'pin');
			}
			if (target.hasAttribute('data-pin-menu')) {
				_pinMenu = _pinMenu === target.dataset.pinMenu ? '' : target.dataset.pinMenu;
				drawPins();
				var firstItem = _pinMenu && threadEl.querySelector('.pb-menu .pb-mi');
				if (firstItem && evt.detail === 0) firstItem.focus(); // keyboard open: focus the menu
				return;
			}
			if (target.classList.contains('pb-more')) {
				_pinsOpen = !_pinsOpen;
				_pinMenu = '';
				drawPins();
				return;
			}
			if (target.classList.contains('pb-less')) {
				_pinsOpen = false;
				_pinMenu = '';
				drawPins();
				var moreBtn = threadEl.querySelector('.pb-more');
				if (moreBtn) moreBtn.focus();
				return;
			}
			var targetId = Number(target.dataset.pinGo);
			if (_pinsOpen || _pinMenu) {
				_pinsOpen = false;
				_pinMenu = '';
				drawPins();
			}
			goToPin(targetId);
		});
		threadEl.addEventListener('keydown', function (evt) {
			if (
				evt.key === 'Escape' &&
				(_pinMenu || _pinsOpen) &&
				evt.target.closest &&
				evt.target.closest('.ht-pinbar')
			) {
				evt.preventDefault();
				evt.stopPropagation();
				closePinMenus(true);
			}
		});
		if (!_pinWatchOn) {
			_pinWatchOn = true;
			document.addEventListener(
				'mousedown',
				function (evt) {
					if (!(_pinMenu || _pinsOpen) || !_host) return;
					var barEl = _host.querySelector('.ht-thread .ht-pinbar');
					if (barEl && barEl.contains(evt.target)) {
						if (
							_pinMenu &&
							!(evt.target.closest && evt.target.closest('.pb-menu, [data-pin-menu]'))
						) {
							_pinMenu = '';
							drawPins();
						}
						return;
					}
					closePinMenus(false);
				},
				true,
			);
		}
		// Touch screens: long press a message for pin, unpin and copy (msg-press.js).
		var press = window.NaotaMsgPress;
		if (press)
			press.bind(threadEl, {
				selector: '.ht-msg[data-mid]',
				bubble: '.ht-bubble',
				accept: function (node) {
					return !node.classList.contains('ht-react') && !node.classList.contains('hethong');
				},
				actions: function (node) {
					var msgId = Number(node.dataset.mid);
					var msg = _msgs.filter(function (entry) {
						return entry.id === msgId;
					})[0];
					if (!msg) return [];
					var pinned = !!pinIdMap()[msgId];
					var actions = [
						{
							icon: pinned ? 'pin-off' : 'pin',
							label: window.t(pinned ? 'pin.unpin' : 'pin.pin'),
							run: function () {
								pinAct(msgId, pinned ? 'unpin' : 'pin');
							},
						},
					];
					var copyLine =
						(window.NaotaHtMedia ? window.NaotaHtMedia.chuThich(msg.text || '') : msg.text) || '';
					if (copyLine)
						actions.push({
							icon: 'copy',
							label: window.t('pin.copy'),
							run: function () {
								copyText(copyLine);
							},
						});
					return actions;
				},
			});
	}

	// ---- Info panel
	// Customer (contact, tags, note), A.I. settings for this chat (who replies, when to speak in a
	// group, wait after the owner types) and the channel. Every change shows a toast with Undo.
	function narrow() {
		try {
			return window.matchMedia('(max-width: 1200px)').matches;
		} catch (err) {
			return false;
		}
	}
	// Wide screens remember the choice; narrow ones open the panel on request only and close it
	// with the chat.
	var _infoN = false;
	function infoOpen() {
		return narrow() ? _infoN : _info;
	}
	function setInfo(open) {
		if (narrow()) _infoN = !!open;
		else {
			_info = !!open;
			try {
				localStorage.setItem(INFO_KEY, _info ? '1' : '0');
			} catch (err) {
				// storage blocked: keep it for this visit
			}
		}
		var infoBtn = _host && _host.querySelector('.ib-info-btn');
		if (infoBtn) infoBtn.setAttribute('aria-expanded', String(infoOpen() && _infoTab !== 'agent'));
		var agentBtn = _host && _host.querySelector('.ib-agent-btn');
		if (agentBtn)
			agentBtn.setAttribute('aria-expanded', String(infoOpen() && _infoTab === 'agent'));
		paintInfo();
		if (infoOpen()) {
			var closeBtn = _host && _host.querySelector('.ht-info .ib-x');
			if (closeBtn && narrow()) closeBtn.focus();
		} else if (narrow()) {
			// On phones the Info button hides behind the mode chip; focus whichever is visible.
			var returnTo =
				infoBtn && infoBtn.offsetParent ? infoBtn : _host && _host.querySelector('.ib-mchip');
			if (returnTo) returnTo.focus();
		}
	}

	// Info opens the Info tab, the agent button the agent tab; the active tab's button closes the panel.
	function openPanel(tabId) {
		if (infoOpen() && _infoTab === tabId) {
			setInfo(false);
			return;
		}
		_infoTab = tabId;
		setInfo(true);
		if (tabId === 'agent') {
			var input = _host && _host.querySelector('.ht-info .ag-pane .ib-cin textarea');
			if (input && !narrow()) {
				try {
					input.focus();
				} catch (err) {
					// ignore
				}
			}
		}
	}
	function hasAgentTab(conv) {
		return !!(conv && conv.bot_id && _infoTab === 'agent' && window.NaotaInboxAgent);
	}
	function panelTabsMarkup(conv, active) {
		var t = window.t;
		var tabHtml = function (key, glyph, caption) {
			return (
				'<button type="button" class="ib-ptab" role="tab" data-tab="' +
				key +
				'" aria-selected="' +
				(active === key) +
				'">' +
				ic(glyph) +
				'<span>' +
				esc(caption) +
				'</span></button>'
			);
		};
		return (
			'<div class="ib-ih ib-ih-tabs">' +
			(conv && conv.bot_id
				? '<div class="ib-ptabs" role="tablist" aria-label="' +
					esc(t('ib.info_t')) +
					'">' +
					tabHtml('info', 'user-round', t('ib.info')) +
					tabHtml('agent', 'messages-square', t('ib.ag_tab')) +
					'</div>'
				: ic('user-round') + ' <span>' + esc(t('ib.info')) + '</span>') +
			'<button type="button" class="s-btn-ghost ib-x" aria-label="' +
			esc(t('common.close')) +
			'">' +
			ic('x') +
			'</button></div>'
		);
	}
	function wirePanelTabs(panel) {
		panel.querySelector('.ib-x').onclick = function () {
			setInfo(false);
		};
		panel.querySelectorAll('.ib-ptab').forEach(function (tabEl) {
			tabEl.onclick = function () {
				if (_infoTab === tabEl.dataset.tab) return;
				_infoTab = tabEl.dataset.tab;
				setInfo(true);
			};
		});
	}
	// Agent tab: built once per chat and kept across redraws (typed text, scroll, running turn);
	// only the agent module repaints it.
	function paintAgentTab(panel, conv) {
		var agentApi = window.NaotaInboxAgent;
		var existing = panel.querySelector('.ag-pane[data-conv="' + conv.id + '"]');
		if (existing) {
			agentApi.refresh(conv);
			return;
		}
		panel.innerHTML = panelTabsMarkup(conv, 'agent') + '<div class="ag-pane"></div>';
		wirePanelTabs(panel);
		agentApi.mount(panel.querySelector('.ag-pane'), conv, {
			host: function () {
				return _host;
			},
			esc: esc,
			ic: ic,
			api: api,
			fd: fd,
			readStream: readAiStream,
			toast: toast,
			time: function (stamp) {
				return timeLabel(stamp);
			},
			copyText: copyText,
			conv: function (convId) {
				return _conv && _conv.id === Number(convId) ? _conv : null;
			},
			onProfile: function () {
				refreshChat();
			},
			// A reply card was sent to the customer: refresh to show it.
			onSent: function () {
				refreshChat();
			},
			// In a comment thread a reply card posts a public answer under the comment.
			isPublic: function (entry) {
				return isComment(entry);
			},
		});
	}

	var YIELD_STEPS = [0, 5, 10, 30, 60];
	var GROUP_WHEN = ['mention', 'auto', 'always'];
	function groupWhenText(value) {
		return window.t(
			value === 'auto'
				? 'ib.i_when_auto'
				: value === 'always'
					? 'ib.i_when_always'
					: 'ib.i_when_mention',
		);
	}
	function paintInfo() {
		var panel = _host && _host.querySelector('.ht-info');
		if (!panel) return;
		var conv = _conv;
		var isOpen = !!(_chon && conv && conv.id === _chon && infoOpen());
		panel.hidden = !isOpen;
		panel.classList.toggle('ag-on', isOpen && hasAgentTab(conv));
		if (!isOpen) {
			panel.innerHTML = '';
			return;
		}
		if (hasAgentTab(conv)) {
			paintAgentTab(panel, conv);
			return;
		}
		var t = window.t,
			channel = channelOf(conv.channel);
		var name = conv.title || conv.customer_name || conv.external_chat_id;
		var noteEl = panel.querySelector('.ib-notebox'),
			noteHadFocus = !!(noteEl && document.activeElement === noteEl);
		var orderInput =
			document.activeElement &&
			panel.contains(document.activeElement) &&
			document.activeElement.getAttribute('data-od');
		var orderFocus = orderInput
			? [orderInput, document.activeElement.getAttribute('data-i') || '']
			: null;
		var contactInput = panel.querySelector('.ib-ct-in'),
			contactCaret =
				contactInput && document.activeElement === contactInput
					? [contactInput.selectionStart, contactInput.selectionEnd]
					: null;
		var selectHtml = function (setting, caption, choices, current, helpText) {
			return (
				'<div class="ib-fld"><label for="ibSet-' +
				setting +
				'">' +
				esc(caption) +
				'</label><select id="ibSet-' +
				setting +
				'" data-set="' +
				setting +
				'">' +
				choices
					.map(function (choice) {
						return (
							'<option value="' +
							esc(choice[0]) +
							'"' +
							(String(choice[0]) === String(current) ? ' selected' : '') +
							'>' +
							esc(choice[1]) +
							'</option>'
						);
					})
					.join('') +
				'</select>' +
				(helpText ? '<p class="ib-hint">' + esc(helpText) + '</p>' : '') +
				'</div>'
			);
		};
		var aiSec;
		if (conv.bot_id) {
			var botName = conv.bot_name || t('ht.bot');
			var yieldOptions = [['', t('ib.i_yield_def')]].concat(
				YIELD_STEPS.map(function (mins) {
					return [String(mins), mins ? t('ib.i_yield_n', { n: mins }) : t('ib.i_yield_0')];
				}),
			);
			if (conv.yield_min != null && YIELD_STEPS.indexOf(conv.yield_min) < 0)
				yieldOptions.push([String(conv.yield_min), t('ib.i_yield_n', { n: conv.yield_min })]);
			aiSec =
				'<div class="ib-sec"><h4>' +
				ic('sparkles') +
				' ' +
				esc(t('ib.i_ai')) +
				'</h4>' +
				selectHtml(
					'who',
					t('ib.i_who'),
					[
						['off', t('ib.i_off')],
						['ai', t('ib.m_ai')],
						['draft', t('ib.m_draft')],
						['human', t('ib.m_human')],
					],
					conv.ai_allowed ? modeOf(conv) : 'off',
				) +
				// Group only "when to speak": the first option follows the bot and names its value.
				(conv.chat_type === 'group' && conv.ai_allowed
					? selectHtml(
							'when',
							t('ib.i_when'),
							[
								[
									'',
									t('ib.i_when_bot', {
										mode: groupWhenText(conv.reply_when_bot || conv.reply_when),
									}),
								],
							].concat(
								GROUP_WHEN.map(function (when) {
									return [when, groupWhenText(when)];
								}),
							),
							conv.reply_when_own || '',
						)
					: '') +
				(conv.ai_allowed
					? selectHtml(
							'yield',
							t('ib.i_yield'),
							yieldOptions,
							conv.yield_min == null ? '' : String(conv.yield_min),
						) +
						'<p class="ib-hint">' +
						esc(t('ib.i_botwide', { bot: botName })) +
						'</p>'
					: '') +
				'<button type="button" class="ib-link ib-open-bot">' +
				ic('settings') +
				' ' +
				esc(t('ib.i_open_bot', { bot: botName })) +
				'</button></div>';
		} else {
			aiSec =
				'<div class="ib-sec"><h4>' +
				ic('sparkles') +
				' ' +
				esc(t('ib.i_ai')) +
				'</h4><p class="ib-muted">' +
				esc(t('ib.i_nobot')) +
				'</p>' +
				'<button type="button" class="s-btn ib-make-bot">' +
				ic('plus') +
				' ' +
				esc(t('ib.make_bot')) +
				'</button></div>';
		}
		// Phone and email on separate lines with pencils. The server keeps the phone in contact (the
		// email when there is no phone) and the email in email.
		var contact = String(conv.contact || ''),
			phoneNo = contact && contact.indexOf('@') < 0 ? contact : '',
			mail = String(conv.email || '') || (contact.indexOf('@') > 0 ? contact : '');
		// One to one chat: the note box is the customer profile, rewritten by the background model
		// after the chat goes quiet and read by the bot; the owner can still edit it. Groups and
		// comment threads keep a plain note and never show a single person's profile.
		var hasProf = hasProfile(conv),
			info = window.NaotaInfo,
			isGroup = conv.chat_type === 'group';
		var noteHtml =
			'<textarea class="ib-notebox"' +
			(hasProf ? ' data-profile="1" rows="8"' : ' rows="3"') +
			' maxlength="4000" placeholder="' +
			esc(t(hasProf ? 'ib.i_profile_ph' : isGroup ? 'ib.i_note_group_ph' : 'ib.i_note_ph')) +
			'" aria-label="' +
			esc(t(hasProf ? 'ib.i_profile' : isGroup ? 'ib.i_note_group' : 'ib.i_note')) +
			'"></textarea>';
		var profileHtml = !hasProf
			? ''
			: '<div class="ib-sec ib-prof"><h4>' +
				ic('brain') +
				' <span>' +
				esc(t('ib.i_profile')) +
				'</span>' +
				(info ? info.btn(t('info.more')) : '') +
				'</h4>' +
				(info ? info.body(esc(t('ib.i_profile_info'))) : '') +
				noteHtml +
				(conv.profile_at
					? '<p class="ib-hint ib-prof-at">' +
						esc(t('ib.i_profile_at', { time: timeLabel(conv.profile_at) })) +
						'</p>'
					: '') +
				'</div>';
		// Rules the owner taught for this chat only; the bot reads them every turn; X removes one.
		var taught = ((conv.metadata || {}).taught_rules || []).filter(function (rule) {
			return rule && rule.text;
		});
		var rulesHtml = !taught.length
			? ''
			: '<div class="ib-sec ib-rules"><h4>' +
				ic('lightbulb') +
				' <span>' +
				esc(t('ib.i_rules')) +
				'</span></h4>' +
				'<ul class="ib-rule-list">' +
				taught
					.map(function (rule, idx) {
						return (
							'<li><span>' +
							esc(rule.text) +
							'</span><button type="button" class="s-btn-ghost ib-rule-x" data-i="' +
							idx +
							'" title="' +
							esc(t('ib.i_rule_rm')) +
							'" aria-label="' +
							esc(t('ib.i_rule_rm')) +
							'">' +
							ic('x') +
							'</button></li>'
						);
					})
					.join('') +
				'</ul></div>';
		panel.innerHTML =
			panelTabsMarkup(conv, 'info') +
			'<div class="ib-sec"><div class="ib-kh">' +
			avatarMarkup(conv, name) +
			'<span><b>' +
			esc(name) +
			'</b><small>' +
			channelLogo(conv.channel) +
			' ' +
			esc(accLabel(conv) || channel.nhan) +
			'</small></span>' +
			'<button type="button" class="s-btn-ghost ib-rename" title="' +
			esc(t('ht.rm_rename')) +
			'" aria-label="' +
			esc(t('ht.rm_rename')) +
			'">' +
			ic('pencil') +
			'</button></div>' +
			// Groups have no single customer: show contact lines only when something was left.
			(conv.chat_type !== 'group' || phoneNo ? contactLine(conv, 'phone', phoneNo) : '') +
			(conv.chat_type !== 'group' || mail ? contactLine(conv, 'email', mail) : '') +
			'<div class="ht-tagrow"></div>' +
			(hasProf ? '' : noteHtml) +
			'</div>' +
			profileHtml +
			rulesHtml +
			orderSectionHtml(conv) +
			aiSec +
			'<div class="ib-sec"><h4>' +
			ic('plug') +
			' ' +
			esc(t('ib.i_channel')) +
			'</h4><div class="ib-line">' +
			channelLogo(conv.channel) +
			' <span>' +
			esc(channel.nhan) +
			(accLabel(conv) ? ' · ' + esc(accLabel(conv)) : '') +
			'</span></div></div>' +
			infoActsHtml(conv);
		drawTagRow();
		wireContact(panel, conv, contactCaret);
		wireOrderBox(panel, conv, orderFocus);
		var noteArea = panel.querySelector('.ib-notebox');
		noteArea.value = _noteEdit && _noteEdit.id === conv.id ? _noteEdit.text : conv.note || '';
		noteArea.oninput = function () {
			_noteEdit = { id: conv.id, text: noteArea.value };
		};
		noteArea.onblur = function () {
			saveNote(conv.id);
		};
		if (noteHadFocus) noteArea.focus();
		wirePanelTabs(panel);
		panel.querySelectorAll('select[data-set]').forEach(function (selectEl) {
			selectEl.onchange = function () {
				infoSettingChanged(conv, selectEl.dataset.set, selectEl.value);
			};
		});
		var openBotBtn = panel.querySelector('.ib-open-bot');
		if (openBotBtn)
			openBotBtn.onclick = function () {
				selectTab('bot');
				try {
					document.dispatchEvent(
						new CustomEvent('naota:chatbot-open', { detail: { bot_id: conv.bot_id } }),
					);
				} catch (err) {
					// no AbortController
				}
			};
		var makeBotBtn = panel.querySelector('.ib-make-bot');
		if (makeBotBtn)
			makeBotBtn.onclick = function () {
				openBotMaker(conv);
			};
		var renameBtn = panel.querySelector('.ib-rename');
		if (renameBtn)
			renameBtn.onclick = function () {
				renameConv(conv.id);
			};
		panel.querySelectorAll('.ib-rule-x').forEach(function (removeBtn) {
			removeBtn.onclick = async function () {
				var rule = taught[Number(removeBtn.getAttribute('data-i')) || 0];
				if (!rule) return;
				removeBtn.disabled = true;
				try {
					await api('/conversations/' + conv.id + '/agent-chat/rule', {
						method: 'POST',
						body: fd({ text: rule.text, action: 'undo' }),
					});
					toast(t('ib.t_rule_rm'));
				} catch (err) {
					toast(t('ht.act_fail', { err: err.message }));
				}
				refreshChat();
			};
		});
		panel.querySelectorAll('.ib-acts .ht-rm-it').forEach(function (actBtn) {
			actBtn.onclick = function () {
				var action = actBtn.dataset.act;
				if (action === 'block') menuBlock(conv.id);
				else if (action === 'unblock') menuUnblock(conv.id);
				else if (action === 'leave') menuLeave(conv.id);
				else if (action === 'delete') menuDelete(conv.id);
			};
		});
	}

	// Block, leave and delete at the foot of Info reuse the "..." menu rows and handlers.
	function infoActsHtml(conv) {
		var filters = window.NaotaConvFilters;
		var entries = filters && filters.infoActItems ? filters.infoActItems(conv) : [];
		if (!entries.length) return '';
		return (
			'<div class="ib-sec ib-acts">' +
			filters.rowMenuHtml(entries, ic).replace(/ role="menuitem[a-z]*"/g, '') +
			'</div>'
		);
	}

	// One contact line: icon, value or placeholder, and a pencil that turns it into an input.
	// Enter or blur saves, Escape restores.
	function contactLine(conv, field, current) {
		var t = window.t,
			editing = _ctEdit && _ctEdit.id === conv.id && _ctEdit.f === field ? _ctEdit : null;
		var glyph = field === 'phone' ? ic('phone') : '<span class="ib-at" aria-hidden="true">@</span>';
		var caption = t(field === 'phone' ? 'ib.i_phone_edit' : 'ib.i_email_edit');
		if (editing) {
			return (
				'<div class="ib-line ib-ct is-edit" data-f="' +
				field +
				'">' +
				glyph +
				'<input class="ib-ct-in" type="' +
				(field === 'phone' ? 'tel' : 'email') +
				'" inputmode="' +
				(field === 'phone' ? 'tel' : 'email') +
				'" autocomplete="off" maxlength="120" aria-label="' +
				esc(caption) +
				'" placeholder="' +
				esc(t(field === 'phone' ? 'ib.i_phone_ph' : 'ib.i_email_ph')) +
				'"' +
				(editing.busy ? ' disabled' : '') +
				'>' +
				'<button type="button" class="s-btn-ghost ib-ct-ok" title="' +
				esc(t('common.save')) +
				'" aria-label="' +
				esc(t('common.save')) +
				'"' +
				(editing.busy ? ' disabled' : '') +
				'>' +
				(editing.busy ? spin() : ic('check')) +
				'</button></div>'
			);
		}
		return (
			'<div class="ib-line ib-ct" data-f="' +
			field +
			'">' +
			glyph +
			(current
				? '<span class="ib-ct-v">' + esc(current) + '</span>'
				: '<span class="ib-muted">' +
					esc(t(field === 'phone' ? 'ib.i_no_phone' : 'ib.i_no_email')) +
					'</span>') +
			'<button type="button" class="s-btn-ghost ib-ct-edit" title="' +
			esc(caption) +
			'" aria-label="' +
			esc(caption) +
			'">' +
			ic('pencil') +
			'</button></div>'
		);
	}
	function wireContact(panel, conv, caret) {
		panel.querySelectorAll('.ib-ct-edit').forEach(function (editBtn) {
			editBtn.onclick = function () {
				var field = editBtn.closest('.ib-ct').getAttribute('data-f');
				var contact = String(conv.contact || '');
				var current =
					field === 'phone'
						? contact.indexOf('@') < 0
							? contact
							: ''
						: String(conv.email || '') || (contact.indexOf('@') > 0 ? contact : '');
				_ctEdit = { id: conv.id, f: field, text: current, was: current };
				paintInfo();
				var inputEl = _host && _host.querySelector('.ht-info .ib-ct-in');
				if (inputEl) {
					inputEl.focus();
					try {
						inputEl.setSelectionRange(inputEl.value.length, inputEl.value.length);
					} catch (err) {
						// email
					}
				}
			};
		});
		var input = panel.querySelector('.ib-ct-in');
		if (!input || !_ctEdit) return;
		input.value = _ctEdit.text;
		if (caret) {
			input.focus();
			try {
				input.setSelectionRange(caret[0], caret[1]);
			} catch (err) {
				// email
			}
		}
		input.oninput = function () {
			if (_ctEdit) _ctEdit.text = input.value;
		};
		input.onkeydown = function (evt) {
			if (evt.key === 'Enter' && !evt.isComposing) {
				evt.preventDefault();
				saveContact(conv.id);
			} else if (evt.key === 'Escape') {
				evt.preventDefault();
				_ctEdit = null;
				paintInfo();
			}
		};
		// Blur saves unless focus moved to the check button (it saves on click) or a redraw is underway.
		input.onblur = function (evt) {
			if (
				evt.relatedTarget &&
				evt.relatedTarget.classList &&
				evt.relatedTarget.classList.contains('ib-ct-ok')
			)
				return;
			setTimeout(function () {
				if (
					_ctEdit &&
					!_ctEdit.busy &&
					document.activeElement !== _host.querySelector('.ht-info .ib-ct-in')
				)
					saveContact(conv.id);
			}, 0);
		};
		var okBtn = panel.querySelector('.ib-ct-ok');
		if (okBtn)
			okBtn.onclick = function () {
				saveContact(conv.id);
			};
	}
	async function saveContact(convId) {
		var editing = _ctEdit;
		if (!editing || editing.id !== convId || editing.busy) return;
		if (String(editing.text || '').trim() === String(editing.was || '').trim()) {
			_ctEdit = null;
			paintInfo();
			return;
		}
		editing.busy = true;
		paintInfo();
		try {
			var resp = await api('/conversations/' + convId + '/contact', {
				method: 'POST',
				body: fd({ field: editing.f, value: String(editing.text || '').trim() }),
			});
			if (_ctEdit === editing) _ctEdit = null;
			if (_conv && _conv.id === convId && resp.conversation) {
				_conv.contact = resp.conversation.contact;
				_conv.email = resp.conversation.email;
			}
			toast(window.t(editing.f === 'phone' ? 'ib.t_phone' : 'ib.t_email'));
		} catch (err) {
			// Neither phone nor email: keep the input open with the text for fixing.
			editing.busy = false;
			toast(err.message);
		}
		paintInfo();
		var input = _ctEdit && _host && _host.querySelector('.ht-info .ib-ct-in');
		if (input) input.focus();
	}

	// Order draft from this chat. The background model fills it on request; every value cites
	// the message it came from so the owner can check, fix, approve or copy it. Nothing is sent
	// to the customer or a POS here. One to one chats only.
	var ORDER_FIELDS = ['name', 'phone', 'address', 'note'];
	var ORDER_LABELS = {
		name: 'ib.od_f_name',
		phone: 'ib.od_f_phone',
		address: 'ib.od_f_address',
		note: 'ib.od_f_note',
	};
	var _orderEdits = null,
		_orderBusy = 0,
		_orderPos = null;
	function draftOrderOf(conv) {
		var draft = ((conv && conv.metadata) || {}).order_draft;
		return draft && draft.items && draft.items.length ? draft : null;
	}
	function orderView(conv) {
		var draft = draftOrderOf(conv);
		if (!draft) return null;
		if (
			_orderEdits &&
			_orderEdits.id === conv.id &&
			_orderEdits.at === draft.made_at &&
			_orderEdits.status === draft.status
		)
			return _orderEdits;
		var view = { id: conv.id, at: draft.made_at, status: draft.status, fields: {}, items: [] };
		ORDER_FIELDS.forEach(function (field) {
			view.fields[field] = ((draft.fields || {})[field] || {}).value || '';
		});
		view.items = draft.items.map(function (item) {
			return { name: item.name || '', qty: item.qty || 1 };
		});
		return view;
	}
	function orderOrigin(origin) {
		var t = window.t;
		if (!origin) return '';
		if (origin.edited) return '<p class="ib-hint od-src">' + esc(t('ib.od_edited')) + '</p>';
		if (origin.from_contact)
			return '<p class="ib-hint od-src">' + esc(t('ib.od_from_contact')) + '</p>';
		if (!origin.quote) return '';
		return (
			'<p class="ib-hint od-src">' +
			esc(t(origin.who === 'customer' ? 'ib.od_said_customer' : 'ib.od_said_shop')) +
			' <q>' +
			esc(origin.quote) +
			'</q></p>'
		);
	}
	function orderSectionHtml(conv) {
		var t = window.t,
			info = window.NaotaInfo;
		if (!conv || conv.chat_type === 'group' || isComment(conv)) return '';
		var draft = draftOrderOf(conv),
			working = _orderBusy === conv.id;
		var headHtml =
			'<h4>' +
			ic('file-text') +
			' <span>' +
			esc(t('ib.od_title')) +
			'</span>' +
			(info ? info.btn(t('info.more')) : '') +
			'</h4>' +
			(info ? info.body(esc(t('ib.od_info'))) : '');
		if (!draft) {
			return (
				'<div class="ib-sec ib-od">' +
				headHtml +
				'<button type="button" class="s-btn od-make"' +
				(working ? ' disabled' : '') +
				'>' +
				(working ? spin() : ic('sparkles')) +
				' ' +
				esc(t(working ? 'ib.od_making' : 'ib.od_make')) +
				'</button></div>'
			);
		}
		var view = orderView(conv),
			approved = draft.status === 'approved' || draft.status === 'pushed';
		var fieldRows = ORDER_FIELDS.map(function (field) {
			var origin = (draft.fields || {})[field];
			var wide = field === 'address' || field === 'note';
			return (
				'<div class="ib-fld"><label for="od-' +
				field +
				'">' +
				esc(t(ORDER_LABELS[field])) +
				'</label>' +
				(wide
					? '<textarea id="od-' +
						field +
						'" rows="2" data-od="' +
						field +
						'" maxlength="300"></textarea>'
					: '<input id="od-' +
						field +
						'" data-od="' +
						field +
						'" maxlength="' +
						(field === 'phone' ? 20 : 80) +
						'"' +
						(field === 'phone' ? ' type="tel" inputmode="tel"' : '') +
						'>') +
				orderOrigin(origin) +
				'</div>'
			);
		}).join('');
		var itemRows = view.items
			.map(function (item, idx) {
				var origin =
					draft.items.filter(function (entry) {
						return entry.name === item.name;
					})[0] || (item.name ? { edited: true } : null);
				return (
					'<li><div class="od-item"><input data-od="item" data-i="' +
					idx +
					'" maxlength="160" aria-label="' +
					esc(t('ib.od_item')) +
					'">' +
					'<input class="od-qty" data-od="qty" data-i="' +
					idx +
					'" type="number" min="1" max="9999" inputmode="numeric" aria-label="' +
					esc(t('ib.od_qty')) +
					'">' +
					'<button type="button" class="s-btn-ghost ib-rule-x od-rm" data-i="' +
					idx +
					'" title="' +
					esc(t('ib.od_item_rm')) +
					'" aria-label="' +
					esc(t('ib.od_item_rm')) +
					'">' +
					ic('x') +
					'</button></div>' +
					orderOrigin(origin) +
					'</li>'
				);
			})
			.join('');
		return (
			'<div class="ib-sec ib-od">' +
			headHtml +
			(approved
				? '<p class="od-ok">' +
					ic('check') +
					' ' +
					esc(t('ib.od_approved', { time: timeLabel(draft.approved_at) })) +
					'</p>'
				: '<p class="ib-hint">' +
					esc(
						t(draft.auto ? 'ib.od_made_auto' : 'ib.od_made', { time: timeLabel(draft.made_at) }),
					) +
					'</p>') +
			orderPosHtml(conv, draft, working) +
			fieldRows +
			'<div class="ib-fld"><label>' +
			esc(t('ib.od_items')) +
			'</label><ul class="od-items">' +
			itemRows +
			'</ul>' +
			'<button type="button" class="ib-link od-add">' +
			ic('plus') +
			' ' +
			esc(t('ib.od_item_add')) +
			'</button></div>' +
			'<div class="od-acts">' +
			(approved
				? ''
				: '<button type="button" class="s-btn od-approve"' +
					(working ? ' disabled' : '') +
					'>' +
					ic('check') +
					' ' +
					esc(t('ib.od_approve')) +
					'</button>') +
			'<button type="button" class="s-btn-ghost od-copy">' +
			esc(t('ib.od_copy')) +
			'</button>' +
			'<button type="button" class="s-btn-ghost od-make"' +
			(working ? ' disabled' : '') +
			'>' +
			(working ? spin() : ic('sparkles')) +
			' ' +
			esc(t('ib.od_remake')) +
			'</button>' +
			'<button type="button" class="s-btn-ghost od-drop" title="' +
			esc(t('ib.od_drop')) +
			'" aria-label="' +
			esc(t('ib.od_drop')) +
			'">' +
			ic('trash-2') +
			'</button></div></div>'
		);
	}
	// Send an approved draft to a POS that can create orders: preview, then one tap.
	function orderPosHtml(conv, draft, working) {
		var t = window.t,
			posInfo = draft.pos || {},
			attempt = draft.pos_try || {};
		if (posInfo.order_id)
			return (
				'<p class="od-ok">' +
				ic('check') +
				' ' +
				esc(t('ib.od_pos_done', { id: posInfo.order_id })) +
				'</p>'
			);
		if (draft.status !== 'approved') return '';
		var warnHtml =
			attempt.result === 'unsure'
				? '<p class="od-warn">' + esc(t('ib.od_pos_unsure')) + '</p>'
				: attempt.result === 'refused'
					? '<p class="od-warn">' +
						esc(t('ib.od_pos_refused', { detail: attempt.detail || '' })) +
						'</p>'
					: '';
		var preview = _orderPos && _orderPos.id === conv.id ? _orderPos : null;
		if (!preview) {
			return (
				warnHtml +
				'<div class="od-acts"><button type="button" class="s-btn od-pos"' +
				(working ? ' disabled' : '') +
				'>' +
				(working ? spin() : ic('send')) +
				' ' +
				esc(t('ib.od_pos')) +
				'</button></div>'
			);
		}
		var pickHtml =
			preview.tools.length > 1
				? '<div class="ib-fld"><label for="od-pos-tool">' +
					esc(t('ib.od_pos_tool')) +
					'</label>' +
					'<select id="od-pos-tool" class="od-pos-tool">' +
					preview.tools
						.map(function (toolName) {
							return (
								'<option value="' +
								esc(toolName) +
								'"' +
								(toolName === preview.tool ? ' selected' : '') +
								'>' +
								esc(toolName) +
								'</option>'
							);
						})
						.join('') +
					'</select></div>'
				: '';
		var lineHtml = preview.rows
			.map(function (line) {
				return (
					'<li><span class="od-pos-k">' + esc(line.key) + '</span> ' + esc(line.value) + '</li>'
				);
			})
			.join('');
		var missingHtml = preview.missing.length
			? '<p class="od-warn">' +
				esc(t('ib.od_pos_missing', { fields: preview.missing.join(', ') })) +
				'</p>'
			: '';
		return (
			warnHtml +
			'<div class="od-pos-box">' +
			pickHtml +
			'<p class="ib-hint">' +
			esc(t('ib.od_pos_head', { tool: preview.tool })) +
			'</p><ul class="od-pos-rows">' +
			lineHtml +
			'</ul>' +
			missingHtml +
			'<div class="od-acts">' +
			(preview.missing.length
				? ''
				: '<button type="button" class="s-btn od-pos-send"' +
					(working ? ' disabled' : '') +
					'>' +
					(working ? spin() : ic('send')) +
					' ' +
					esc(t('ib.od_pos_send')) +
					'</button>') +
			'<button type="button" class="s-btn-ghost od-pos-cancel">' +
			esc(t('ib.od_pos_cancel')) +
			'</button></div></div>'
		);
	}
	function orderAsText(view) {
		var t = window.t,
			lines = [];
		ORDER_FIELDS.forEach(function (field) {
			if (String(view.fields[field] || '').trim())
				lines.push(t(ORDER_LABELS[field]) + ': ' + String(view.fields[field]).trim());
		});
		view.items.forEach(function (item) {
			if (String(item.name || '').trim())
				lines.push('- ' + String(item.name).trim() + ' x ' + (parseInt(item.qty, 10) || 1));
		});
		return lines.join('\n');
	}
	function wireOrderBox(panel, conv, focusSpot) {
		var orderEl = panel.querySelector('.ib-od');
		if (!orderEl) return;
		orderEl.querySelectorAll('.od-make').forEach(function (makeBtn) {
			makeBtn.onclick = function () {
				createOrder(conv.id);
			};
		});
		var view = orderView(conv);
		if (!view) return;
		var markDirty = function () {
			_orderEdits = view;
		};
		orderEl.querySelectorAll('[data-od]').forEach(function (field) {
			var fieldKey = field.getAttribute('data-od'),
				itemIdx = parseInt(field.getAttribute('data-i') || '0', 10);
			field.value =
				fieldKey === 'item'
					? view.items[itemIdx].name
					: fieldKey === 'qty'
						? String(view.items[itemIdx].qty)
						: view.fields[fieldKey] || '';
			field.oninput = function () {
				if (fieldKey === 'item') view.items[itemIdx].name = field.value;
				else if (fieldKey === 'qty') view.items[itemIdx].qty = field.value;
				else view.fields[fieldKey] = field.value;
				markDirty();
			};
			if (
				focusSpot &&
				focusSpot[0] === fieldKey &&
				String(focusSpot[1]) === String(field.getAttribute('data-i') || '')
			)
				field.focus();
		});
		orderEl.querySelectorAll('.od-rm').forEach(function (removeBtn) {
			removeBtn.onclick = function () {
				view.items.splice(parseInt(removeBtn.getAttribute('data-i'), 10), 1);
				markDirty();
				paintInfo();
			};
		});
		var addBtn = orderEl.querySelector('.od-add');
		if (addBtn)
			addBtn.onclick = function () {
				view.items.push({ name: '', qty: 1 });
				markDirty();
				paintInfo();
				var itemInputs = orderEl.ownerDocument.querySelectorAll('.ht-info [data-od="item"]');
				if (itemInputs.length) itemInputs[itemInputs.length - 1].focus();
			};
		var copyBtn = orderEl.querySelector('.od-copy');
		if (copyBtn)
			copyBtn.onclick = async function () {
				toast(window.t((await copyText(orderAsText(view))) ? 'ib.od_copied' : 'ib.od_copy_fail'));
			};
		var approveBtn = orderEl.querySelector('.od-approve');
		if (approveBtn)
			approveBtn.onclick = function () {
				confirmOrder(conv.id, view);
			};
		var dropBtn = orderEl.querySelector('.od-drop');
		if (dropBtn)
			dropBtn.onclick = function () {
				discardOrder(conv.id);
			};
		var posBtn = orderEl.querySelector('.od-pos');
		if (posBtn)
			posBtn.onclick = function () {
				posPreview(conv.id, '');
			};
		var posTool = orderEl.querySelector('.od-pos-tool');
		if (posTool)
			posTool.onchange = function () {
				posPreview(conv.id, posTool.value);
			};
		var posSend = orderEl.querySelector('.od-pos-send');
		if (posSend)
			posSend.onclick = function () {
				posPush(conv.id, _orderPos && _orderPos.tool);
			};
		var posCancel = orderEl.querySelector('.od-pos-cancel');
		if (posCancel)
			posCancel.onclick = function () {
				_orderPos = null;
				paintInfo();
			};
	}
	async function posPreview(convId, posName) {
		if (_orderBusy) return;
		_orderBusy = convId;
		paintInfo();
		try {
			var resp = await api('/conversations/' + convId + '/order-draft', {
				method: 'POST',
				body: fd({ action: 'pos_preview', tool: posName || '' }),
			});
			_orderPos = {
				id: convId,
				tool: resp.tool,
				tools: resp.tools || [],
				rows: resp.rows || [],
				missing: resp.missing || [],
			};
		} catch (err) {
			_orderPos = null;
			toast(err.message);
		}
		_orderBusy = 0;
		paintInfo();
	}
	async function posPush(convId, posName) {
		if (_orderBusy || !posName) return;
		_orderBusy = convId;
		paintInfo();
		try {
			var resp = await api('/conversations/' + convId + '/order-draft', {
				method: 'POST',
				body: fd({ action: 'pos_push', tool: posName }),
			});
			_orderPos = null;
			if (_conv && _conv.id === convId && resp.conversation)
				_conv.metadata = resp.conversation.metadata;
			toast(window.t('ib.od_t_pushed', { id: resp.order_id }));
		} catch (err) {
			_orderPos = null;
			toast(err.message);
			refreshChat();
		}
		_orderBusy = 0;
		paintInfo();
	}
	async function createOrder(convId) {
		if (_orderBusy) return;
		_orderBusy = convId;
		paintInfo();
		try {
			var resp = await api('/conversations/' + convId + '/order-draft', {
				method: 'POST',
				body: fd({ action: 'make' }),
			});
			_orderEdits = null;
			_orderPos = null;
			if (_conv && _conv.id === convId && resp.conversation)
				_conv.metadata = resp.conversation.metadata;
			toast(
				window.t(resp.dropped ? 'ib.od_t_made_drop' : 'ib.od_t_made', { n: resp.dropped || 0 }),
			);
		} catch (err) {
			toast(err.message);
		}
		_orderBusy = 0;
		paintInfo();
	}
	async function confirmOrder(convId, view) {
		var payload = {
			items: view.items.map(function (item) {
				return { name: String(item.name || '').trim(), qty: parseInt(item.qty, 10) || 1 };
			}),
		};
		ORDER_FIELDS.forEach(function (field) {
			payload[field] = String(view.fields[field] || '').trim();
		});
		_orderBusy = convId;
		paintInfo();
		try {
			var resp = await api('/conversations/' + convId + '/order-draft', {
				method: 'POST',
				body: fd({ action: 'approve', fields: JSON.stringify(payload) }),
			});
			_orderEdits = null;
			if (_conv && _conv.id === convId && resp.conversation)
				_conv.metadata = resp.conversation.metadata;
			toast(window.t('ib.od_t_approved'));
		} catch (err) {
			toast(err.message);
		}
		_orderBusy = 0;
		paintInfo();
	}
	async function discardOrder(convId) {
		try {
			var resp = await api('/conversations/' + convId + '/order-draft', {
				method: 'POST',
				body: fd({ action: 'discard' }),
			});
			_orderEdits = null;
			_orderPos = null;
			if (_conv && _conv.id === convId && resp.conversation)
				_conv.metadata = resp.conversation.metadata;
			toast(window.t('ib.od_t_dropped'));
		} catch (err) {
			toast(err.message);
		}
		paintInfo();
	}

	async function saveNote(convId) {
		if (!_noteEdit || _noteEdit.id !== convId) return;
		var noteText = _noteEdit.text;
		if (_conv && _conv.id === convId && String(_conv.note || '') === noteText.trim()) {
			_noteEdit = null;
			return;
		}
		try {
			var resp = await api('/conversations/' + convId + '/note', {
				method: 'POST',
				body: fd({ note: noteText }),
			});
			if (_noteEdit && _noteEdit.id === convId && _noteEdit.text === noteText) _noteEdit = null;
			if (_conv && _conv.id === convId && resp.conversation) _conv.note = resp.conversation.note;
			_headSig = metaSig();
			toast(
				window.t(_conv && _conv.id === convId && hasProfile(_conv) ? 'ib.t_profile' : 'ib.t_note'),
			);
		} catch (err) {
			toast(window.t('ht.act_fail', { err: err.message }));
		}
	}

	async function infoSettingChanged(conv, setting, value) {
		if (setting === 'who') return setWho(conv, value);
		if (!conv.bot_id) return;
		if (setting === 'when') return saveGroupWhen(conv.id, value, conv.reply_when_own || '');
		if (setting !== 'yield') return;
		await patchBot(
			conv.bot_id,
			{ nhuong_tay_phut: value },
			{ nhuong_tay_phut: conv.yield_min == null ? '' : String(conv.yield_min) },
			'ib.t_yield',
		);
	}

	// When the A.I. speaks in this group only; "" follows the bot.
	async function saveGroupWhen(targetId, value, before, skipUndo) {
		try {
			await api('/conversations/' + targetId + '/reply-when', {
				method: 'POST',
				body: fd({ value: value }),
			});
		} catch (err) {
			setNote(window.t('ht.act_fail', { err: err.message }), true);
			refreshChat();
			return;
		}
		toast(
			window.t(value ? 'ib.t_when_group' : 'ib.t_when_follow'),
			skipUndo
				? null
				: function () {
						saveGroupWhen(targetId, before, value, true);
					},
		);
		refreshChat();
	}

	// Bot wide setting changed from a chat (wait after the owner types), same route as the bot form.
	async function patchBot(targetBot, changes, before, setting, skipUndo) {
		try {
			await api('/chatbots/' + encodeURIComponent(targetBot) + '/update', {
				method: 'POST',
				body: fd(changes),
			});
		} catch (err) {
			setNote(window.t('ht.act_fail', { err: err.message }), true);
			return;
		}
		toast(
			window.t(setting),
			skipUndo
				? null
				: function () {
						patchBot(targetBot, before, changes, setting, true);
					},
		);
		refreshChat();
	}

	// Who replies: off | ai | draft | human. Turning the A.I. on allows it in this chat first
	// (POST /ai), then sets the mode. closeSheet: the owner dismissed a group call for the A.I.
	async function setWho(conv, value, closeSheet, skipUndo) {
		var hadAi = !!conv.ai_allowed,
			prevMode = modeOf(conv);
		if (
			(value === 'off' && !hadAi && !conv.ai_pending) ||
			(value !== 'off' && hadAi && value === prevMode)
		)
			return;
		try {
			if (value === 'off')
				await api('/conversations/' + conv.id + '/ai', { method: 'POST', body: fd({ on: '0' }) });
			else {
				if (!hadAi)
					await api('/conversations/' + conv.id + '/ai', { method: 'POST', body: fd({ on: '1' }) });
				if (value !== prevMode)
					await api('/conversations/' + conv.id + '/mode', {
						method: 'POST',
						body: fd({ mode: value }),
					});
			}
		} catch (err) {
			setNote(window.t('ht.act_fail', { err: err.message }), true);
			refreshChat();
			return;
		}
		var notice = closeSheet
			? 'ib.t_dismissed'
			: value === 'off'
				? 'ib.t_ai_off'
				: !hadAi
					? 'ib.t_ai_on'
					: 'ib.t_mode_' + value;
		toast(
			window.t(notice, { bot: conv.bot_name || window.t('ht.bot') }),
			skipUndo || closeSheet
				? null
				: function () {
						var change = {
							id: conv.id,
							ai_allowed: value !== 'off',
							mode: value === 'off' ? prevMode : value,
							bot_name: conv.bot_name,
						};
						setWho(change, hadAi ? prevMode : 'off', false, true);
					},
		);
		refreshChat();
	}

	function refreshChat() {
		_threadSig = '';
		if (_chon) loadThread(false);
		load(true);
	}

	// Account without a bot: open the bot form with this account ticked.
	function openBotMaker(conv) {
		var account = _accounts.filter(function (entry) {
			return entry.account_key === conv.channel_account_id;
		})[0];
		selectTab('bot');
		try {
			document.dispatchEvent(
				new CustomEvent('naota:chatbot-new', { detail: { account_id: account ? account.id : '' } }),
			);
		} catch (err) {
			// no AbortController
		}
	}

	// Result line under the composer (error, or "the A.I. chose to stay silent").
	function setNote(message, isError) {
		_actNote = message ? { text: message, err: !!isError } : null;
		var composeEl = _host && _host.querySelector('.ht-thread .ht-compose');
		if (!composeEl) return;
		var prevNote = composeEl.querySelector('.ib-note');
		if (prevNote) prevNote.parentNode.removeChild(prevNote);
		if (_actNote) composeEl.insertAdjacentHTML('afterbegin', noteHtml());
	}
	function noteHtml() {
		return _actNote
			? '<div class="ib-note' +
					(_actNote.err ? ' err' : '') +
					'" role="status">' +
					ic(_actNote.err ? 'triangle-alert' : 'info') +
					' <span>' +
					esc(_actNote.text) +
					'</span></div>'
			: '';
	}

	// Toast at the bottom, with Undo when the change can be reverted (or another one-tap action
	// when `actionLabel` names it).
	function toast(message, onUndo, actionLabel) {
		var prevToast = document.getElementById('ibToast');
		if (prevToast) prevToast.parentNode.removeChild(prevToast);
		clearTimeout(_toastTimer);
		var toastEl = document.createElement('div');
		toastEl.id = 'ibToast';
		toastEl.className = 'ib-toast';
		toastEl.setAttribute('role', 'status');
		toastEl.innerHTML =
			'<span>' +
			esc(message) +
			'</span>' +
			(onUndo
				? '<button type="button">' + esc(actionLabel || window.t('ib.undo')) + '</button>'
				: '');
		document.body.appendChild(toastEl);
		if (onUndo)
			toastEl.querySelector('button').onclick = function () {
				if (toastEl.parentNode) toastEl.parentNode.removeChild(toastEl);
				onUndo();
			};
		_toastTimer = setTimeout(function () {
			if (toastEl.parentNode) toastEl.parentNode.removeChild(toastEl);
		}, 6000);
	}

	// ---- conversation tags
	// Under the thread head: contact left by the customer, this chat's tags (x removes) and a
	// Tag button for the picker, which toggles tags, creates one (name and fixed palette colour)
	// and renames, recolours or deletes. The row redraws itself, so the picker stays open.
	function palette(current) {
		var filters = window.NaotaConvFilters;
		return (
			'<span class="ht-sws" role="group" aria-label="' +
			esc(window.t('ht.tag_colors')) +
			'">' +
			(filters ? filters.TAG_COLORS : [])
				.map(function (color, idx) {
					return (
						'<button type="button" class="ht-sw' +
						(color === current ? ' on' : '') +
						'" data-c="' +
						color +
						'" aria-pressed="' +
						(color === current) +
						'" aria-label="' +
						esc(window.t('ht.tag_color', { n: idx + 1 })) +
						'"></button>'
					);
				})
				.join('') +
			'</span>'
		);
	}

	function tagPopHtml(activeTags) {
		var filters = window.NaotaConvFilters;
		var rowHtml = _tags
			.map(function (tag) {
				if (_tagEdit === tag.id) {
					return (
						'<div class="ht-tagpop-edit" data-id="' +
						tag.id +
						'">' +
						'<input class="ht-tagpop-ename" maxlength="40" value="' +
						esc(tag.name) +
						'" aria-label="' +
						esc(window.t('ht.tag_name')) +
						'">' +
						palette(_editTagColor || tag.color) +
						'<span class="ht-tagpop-eacts">' +
						'<button type="button" class="s-btn ht-tag-save">' +
						esc(window.t('common.save')) +
						'</button>' +
						'<button type="button" class="s-btn-ghost ht-tag-cancel">' +
						esc(window.t('common.cancel')) +
						'</button>' +
						'<button type="button" class="s-btn-ghost ht-tag-del">' +
						ic('trash-2') +
						' ' +
						esc(window.t('common.delete')) +
						'</button>' +
						'</span></div>'
					);
				}
				return (
					'<div class="ht-tagpop-row">' +
					'<button type="button" class="ht-tag-pick' +
					(activeTags[tag.id] ? ' on' : '') +
					'" data-id="' +
					tag.id +
					'" aria-pressed="' +
					!!activeTags[tag.id] +
					'">' +
					'<span class="ht-tag-check">' +
					(activeTags[tag.id] ? ic('check') : '') +
					'</span>' +
					filters.tagChip(tag) +
					'</button>' +
					'<button type="button" class="ht-tag-edit" data-id="' +
					tag.id +
					'" aria-label="' +
					esc(window.t('ht.tag_edit', { name: tag.name })) +
					'" title="' +
					esc(window.t('ht.tag_edit', { name: tag.name })) +
					'">' +
					ic('pencil') +
					'</button></div>'
				);
			})
			.join('');
		return (
			'<div class="ht-tagpop" role="dialog" aria-label="' +
			esc(window.t('ht.tag_title')) +
			'">' +
			'<div class="ht-tagpop-h"><b>' +
			esc(window.t('ht.tag_title')) +
			'</b>' +
			infoBtn() +
			'<button type="button" class="ht-tag-close" aria-label="' +
			esc(window.t('common.close')) +
			'">' +
			ic('x') +
			'</button></div>' +
			infoBody(esc(window.t('ht.tag_info'))) +
			(rowHtml
				? '<div class="ht-tagpop-list">' + rowHtml + '</div>'
				: '<div class="ht-tagpop-none">' + esc(window.t('ht.tag_none')) + '</div>') +
			'<div class="ht-tagpop-new">' +
			'<input class="ht-tagpop-nname" maxlength="40" placeholder="' +
			esc(window.t('ht.tag_new_ph')) +
			'" aria-label="' +
			esc(window.t('ht.tag_new_ph')) +
			'">' +
			palette(_newTagColor) +
			'<button type="button" class="s-btn ht-tag-create">' +
			ic('plus') +
			' ' +
			esc(window.t('ht.tag_add')) +
			'</button>' +
			'</div>' +
			(_tagErr
				? '<div class="ht-tagpop-err">' +
					ic('triangle-alert') +
					' <span>' +
					esc(_tagErr) +
					'</span></div>'
				: '') +
			'</div>'
		);
	}

	var _editTagColor = '',
		_newTagText = '',
		_editTagText = null; // colour being edited and typed names, kept across redraws
	// Keep the tag chips in the chat head in sync with Info without redrawing the thread.
	function paintHeadTags() {
		var holder = _host && _host.querySelector('.ht-thread .ib-htags'),
			filters = window.NaotaConvFilters;
		if (!holder || !_conv || !filters) return;
		var addBtn = holder.querySelector('.ib-htag-add');
		holder.querySelectorAll('.ht-tag, .ht-tag-more').forEach(function (chip) {
			chip.remove();
		});
		if (addBtn && _conv.tags && _conv.tags.length)
			addBtn.insertAdjacentHTML('beforebegin', filters.tagChips(_conv.tags, 3));
	}

	function drawTagRow() {
		paintHeadTags();
		var tagRow = _host && _host.querySelector('.ht-info .ht-tagrow');
		var filters = window.NaotaConvFilters;
		if (!tagRow || !_conv || !filters) return;
		var conv = _conv,
			hasTag = {};
		(conv.tags || []).forEach(function (tag) {
			hasTag[tag.id] = true;
		});
		var prevNameInput = tagRow.querySelector('.ht-tagpop-nname');
		var refocusName = !!(prevNameInput && document.activeElement === prevNameInput);
		tagRow.innerHTML =
			(conv.tags || [])
				.map(function (tag) {
					return (
						'<span class="ht-tag ht-tag-on" data-c="' +
						filters.tagColor(tag.color) +
						'" title="' +
						esc(tag.name) +
						'"><span class="ht-tag-name">' +
						esc(tag.name) +
						'</span>' +
						'<button type="button" class="ht-tag-x" data-id="' +
						tag.id +
						'" aria-label="' +
						esc(window.t('ht.tag_remove', { name: tag.name })) +
						'" title="' +
						esc(window.t('ht.tag_remove', { name: tag.name })) +
						'">' +
						ic('x') +
						'</button></span>'
					);
				})
				.join('') +
			'<button type="button" class="ht-tag-add' +
			(_tagPop ? ' on' : '') +
			'" aria-expanded="' +
			_tagPop +
			'">' +
			ic('tag') +
			' <span>' +
			esc(window.t('ht.tag_btn')) +
			'</span></button>' +
			(_tagPop ? tagPopHtml(hasTag) : '');
		// Typed names live in _newTagText and _editTagText so the tick cannot wipe them.
		var nameInput = tagRow.querySelector('.ht-tagpop-nname');
		if (nameInput) {
			nameInput.value = _newTagText;
			nameInput.oninput = function () {
				_newTagText = nameInput.value;
			};
			if (refocusName) nameInput.focus();
		}
		var editInput = tagRow.querySelector('.ht-tagpop-ename');
		if (editInput) {
			if (_editTagText != null) editInput.value = _editTagText;
			editInput.oninput = function () {
				_editTagText = editInput.value;
			};
		}
		if (nameInput)
			nameInput.onkeydown = function (evt) {
				if (evt.key === 'Enter' && !evt.isComposing) {
					evt.preventDefault();
					addTag(conv.id);
				}
			};
		if (editInput)
			editInput.onkeydown = function (evt) {
				if (evt.key === 'Enter' && !evt.isComposing) {
					evt.preventDefault();
					renameTag(_tagEdit);
				}
			};
		tagRow.onkeydown = function (evt) {
			if (evt.key === 'Escape' && _tagPop) {
				hideTagPicker();
			}
		};
		tagRow.onclick = function (evt) {
			var btn = evt.target.closest && evt.target.closest('button');
			if (!btn || !tagRow.contains(btn)) return;
			var tagId = parseInt(btn.dataset.id || '0', 10);
			if (btn.classList.contains('ht-tag-add')) {
				_tagPop = !_tagPop;
				_tagEdit = 0;
				_tagErr = '';
				drawTagRow();
			} else if (btn.classList.contains('ht-tag-close')) hideTagPicker();
			else if (btn.classList.contains('ht-tag-x')) setTag(conv.id, tagId, false);
			else if (btn.classList.contains('ht-tag-pick')) setTag(conv.id, tagId, !hasTag[tagId]);
			else if (btn.classList.contains('ht-tag-edit')) {
				var tag = _tags.filter(function (entry) {
					return entry.id === tagId;
				})[0];
				_tagEdit = tagId;
				_editTagColor = tag ? tag.color : '';
				_editTagText = null;
				_tagErr = '';
				drawTagRow();
				var editName = tagRow.querySelector('.ht-tagpop-ename');
				if (editName) editName.focus();
			} else if (btn.classList.contains('ht-tag-cancel')) {
				_tagEdit = 0;
				_tagErr = '';
				drawTagRow();
			} else if (btn.classList.contains('ht-tag-save')) renameTag(_tagEdit);
			else if (btn.classList.contains('ht-tag-del')) removeTag(_tagEdit);
			else if (btn.classList.contains('ht-tag-create')) addTag(conv.id);
			else if (btn.classList.contains('ht-sw')) {
				if (btn.closest('.ht-tagpop-edit')) _editTagColor = btn.dataset.c;
				else _newTagColor = btn.dataset.c;
				btn.parentNode.querySelectorAll('.ht-sw').forEach(function (swatch) {
					swatch.classList.toggle('on', swatch === btn);
					swatch.setAttribute('aria-pressed', String(swatch === btn));
				});
			}
		};
	}

	function hideTagPicker() {
		_tagPop = false;
		_tagEdit = 0;
		_tagErr = '';
		drawTagRow();
		var addBtn = _host && _host.querySelector('.ht-tag-add');
		if (addBtn) addBtn.focus();
	}

	// Close the picker on any click outside the tag row (one listener for the page).
	var _tagWatchOn = false;
	function watchTagPicker() {
		if (_tagWatchOn) return;
		_tagWatchOn = true;
		document.addEventListener('mousedown', function (evt) {
			if (!_tagPop || !_host) return;
			var tagRow = _host.querySelector('.ht-info .ht-tagrow');
			if (tagRow && !tagRow.contains(evt.target)) {
				_tagPop = false;
				_tagEdit = 0;
				_tagErr = '';
				drawTagRow();
			}
		});
	}

	// After a tag list change: update the open chat's chips and reload the list for row chips and counts.
	function applyTagList(nextTags) {
		_tags = nextTags || _tags;
		var byId = {};
		_tags.forEach(function (tag) {
			byId[tag.id] = tag;
		});
		if (_conv && _conv.tags) {
			_conv.tags = _conv.tags
				.filter(function (tag) {
					return byId[tag.id];
				})
				.map(function (tag) {
					return { id: tag.id, name: byId[tag.id].name, color: byId[tag.id].color };
				});
		}
		var stillExists = function (tagId) {
			return !!byId[tagId];
		};
		if (
			_tagsAny.some(function (tagId) {
				return !stillExists(tagId);
			}) ||
			_tagsNone.some(function (tagId) {
				return !stillExists(tagId);
			})
		) {
			_tagsAny = _tagsAny.filter(stillExists);
			_tagsNone = _tagsNone.filter(stillExists);
			saveFilters();
			paintHead();
		}
		_headSig = metaSig();
		drawTagRow();
		load(true);
	}

	async function setTag(targetId, tag, enable) {
		_tagErr = '';
		try {
			var resp = await api('/conversations/' + targetId + '/tags', {
				method: 'POST',
				body: fd({ tag_id: tag, on: enable ? '1' : '0' }),
			});
			if (_conv && _conv.id === targetId) {
				_conv.tags = resp.tags || [];
				_headSig = metaSig();
			}
			_items.forEach(function (item) {
				if (item.id === targetId) item.tags = resp.tags || [];
			});
		} catch (err) {
			_tagErr = err.message;
		}
		drawTagRow();
		drawList();
		load(true);
	}

	async function addTag(targetId) {
		var nameInput = _host && _host.querySelector('.ht-tagpop-nname');
		var tagName = nameInput ? nameInput.value.trim() : '';
		if (!tagName) {
			_tagErr = window.t('ht.tag_need_name');
			drawTagRow();
			return;
		}
		_tagErr = '';
		try {
			var resp = await api('/conversations/tags', {
				method: 'POST',
				body: fd({ name: tagName, color: _newTagColor }),
			});
			_newTagText = '';
			_tags = resp.tags || _tags;
			await setTag(targetId, resp.tag.id, true); // created from a chat's picker: apply it to that chat
			var nameAgain = _host && _host.querySelector('.ht-tagpop-nname');
			if (nameAgain) nameAgain.focus();
		} catch (err) {
			_tagErr = err.message;
			drawTagRow();
		}
	}

	async function renameTag(tagId) {
		var editInput = _host && _host.querySelector('.ht-tagpop-ename');
		if (!tagId || !editInput) return;
		_tagErr = '';
		try {
			var resp = await api('/conversations/tags/' + tagId, {
				method: 'POST',
				body: fd({ name: editInput.value.trim(), color: _editTagColor }),
			});
			_tagEdit = 0;
			applyTagList(resp.tags);
		} catch (problem) {
			_tagErr = problem.message;
			drawTagRow();
		}
	}

	async function removeTag(tagId) {
		var tag = _tags.filter(function (entry) {
			return entry.id === tagId;
		})[0];
		if (!tag || !confirm(window.t('ht.tag_del_confirm', { name: tag.name, n: tag.count }))) return;
		_tagErr = '';
		try {
			var resp = await api('/conversations/tags/' + tagId, { method: 'DELETE' });
			_tagEdit = 0;
			applyTagList(resp.tags);
		} catch (problem) {
			_tagErr = problem.message;
			drawTagRow();
		}
	}

	// ---- resizable list column
	// Shared col-resize.js handle on the list's right edge: width remembered, double click resets,
	// past the fold it snaps into an initials strip (.ht-mini) with a hover card. Wide screens only.
	var LIST_MIN_W = 260,
		LIST_MINI_W = 72;
	function attachListResize(pane) {
		var resizer = window.NaotaColResize,
			wrapEl = pane.querySelector('.ht-wrap'),
			listCol = pane.querySelector('.ht-listcol');
		if (!resizer || !wrapEl || !listCol) return;
		var bodyEl = wrapEl.querySelector('.ht-body');
		var options = {
			host: wrapEl,
			varName: '--ht-list-w',
			key: 'naota_ht_list_w',
			min: LIST_MIN_W,
			max: 560,
			edge: 'right',
			label: 'ht.resize_list',
			keep: 420,
			total: function () {
				return bodyEl ? bodyEl.clientWidth : 0;
			},
			snap: {
				below: resizer.FOLD_AT(LIST_MIN_W),
				to: LIST_MINI_W,
				onSnap: function (snapped) {
					wrapEl.classList.toggle('ht-mini', !!snapped);
					if (!snapped) resizer.miniTip.hide();
				},
			},
		};
		resizer.apply(options);
		resizer.attach(listCol, options);
		var listEl = listCol.querySelector('.ht-list');
		var setPeek = function (rowEl) {
			if (!wrapEl.classList.contains('ht-mini')) return;
			var textOf = function (selector) {
				var found = rowEl.querySelector(selector);
				return found ? found.textContent.trim() : '';
			};
			var badgeEl = rowEl.querySelector('.ht-item-sub .ht-badge');
			resizer.miniTip.show(rowEl, {
				ava: '<span class="ht-item-ava">' + esc(textOf('.ht-item-ava').charAt(0)) + '</span>',
				name: textOf('.ht-item-top strong'),
				time: textOf('.ht-item-time'),
				sub: textOf('.ht-item-sub small'),
				stText: badgeEl ? badgeEl.getAttribute('title') : '',
				st: badgeEl ? 'need' : '',
			});
		};
		var clearPeek = function () {
			resizer.miniTip.hide();
		};
		listEl.addEventListener('mouseover', function (evt) {
			var rowEl = evt.target.closest && evt.target.closest('.ht-item');
			if (rowEl && !rowEl.contains(evt.relatedTarget)) setPeek(rowEl);
		});
		listEl.addEventListener('mouseout', function (evt) {
			var rowEl = evt.target.closest && evt.target.closest('.ht-item');
			if (rowEl && !rowEl.contains(evt.relatedTarget)) clearPeek();
		});
		listEl.addEventListener('focusin', function (evt) {
			if (evt.target.classList && evt.target.classList.contains('ht-item')) setPeek(evt.target);
		});
		listEl.addEventListener('focusout', clearPeek);
		listEl.addEventListener('click', clearPeek);
	}

	// A.I. reply: text in the box is an instruction for the A.I.; an empty box lets it read the
	// chat. The result is always a draft kept on the server, never sent automatically; "Rewrite"
	// repeats the instruction. Drafting takes a while, so the draft area shows a live progress
	// box: the current stage streamed by the server, elapsed seconds and a calm note when slow.
	async function aiReply(conv, instruction, origin) {
		if (_aiBusy) return;
		// In the private message composer the A.I. writes that message (private_to) and it fills the
		// box instead of the public draft.
		var privTarget = origin === 'ask' ? privOn(conv) : null;
		var boxKey = boxKeyOf(conv); // remember the source box; the answer lands there even if another box is showing
		_aiBusy = origin;
		_actNote = null;
		_aiWork = { stage: '', start: Date.now(), order: instruction || '', conv: conv.id };
		startAiTick();
		drawThread();
		var result = {},
			failText = '';
		try {
			var payload = { mode: 'draft', instruction: instruction || '', stream: '1' };
			if (privTarget) payload.private_to = privTarget.cid;
			var resp = await fetch('/conversations/' + conv.id + '/ai-reply', {
				method: 'POST',
				body: fd(payload),
			});
			var outcome = await readAiStream(resp, function (evt) {
				if (evt.type === 'stage' && _aiWork && evt.stage) {
					_aiWork.stage = String(evt.stage);
					paintAiWork();
				}
			});
			result = outcome.body || {};
			if (outcome.status !== 200 || result.ok === false)
				failText =
					(result && result.error) ||
					window.t(outcome.lost ? 'ib.aiw_lost' : 'cb.loi_ma', { ma: outcome.status });
		} catch (err) {
			failText = err.message;
		}
		stopAiTick();
		_aiBusy = '';
		if (!failText && !result.silent) {
			var input = origin === 'ask' && _host && _host.querySelector('.ht-thread .ib-cin textarea');
			var sameBox = !!(input && input.getAttribute('data-box') === boxKey);
			if (result.private) {
				// Same private composer still open: fill it. Otherwise keep the words for that box.
				if (sameBox && privOn(conv) && _conv && _conv.id === conv.id) {
					input.value = String(result.text || '');
					input.focus();
				} else if (origin === 'ask') _boxText[boxKey] = String(result.text || '');
			} else {
				_draftEdit = null;
				// The instruction was used: clear the box it came from, not the one now showing.
				if (sameBox) input.value = '';
				else if (origin === 'ask') delete _boxText[boxKey];
			}
		}
		_actNote = failText
			? { text: window.t('ht.act_fail', { err: failText }), err: true }
			: result.silent
				? { text: window.t('ib.ai_silent'), err: false }
				: null;
		refreshChat();
	}

	// Read /ai-reply with stream=1: data lines of {type: "stage"} then one {type: "done", status,
	// body}. Returns {status, body, lost}; lost means the stream ended early (the draft may still
	// appear on the next refresh). A non streaming server answers plain JSON, read as is.
	async function readAiStream(resp, onChunk) {
		var contentType = (resp.headers && resp.headers.get('content-type')) || '';
		if (contentType.indexOf('text/event-stream') < 0 || !resp.body || !resp.body.getReader) {
			var result = {};
			try {
				result = await resp.json();
			} catch (err) {
				result = {};
			}
			return { status: resp.status, body: result, lost: false };
		}
		var reader = resp.body.getReader(),
			decoder = new TextDecoder(),
			pending = '',
			finalEvt = null;
		var parseBlock = function (raw) {
			if (raw.indexOf('data: ') !== 0) return;
			var parsed;
			try {
				parsed = JSON.parse(raw.slice(6));
			} catch (err) {
				return;
			}
			if (parsed && parsed.type === 'done') finalEvt = parsed;
			else if (parsed) {
				try {
					onChunk(parsed);
				} catch (err) {
					// a paint error must not stop reading
				}
			}
		};
		for (;;) {
			var chunk = await reader.read();
			if (chunk.done) break;
			pending += decoder.decode(chunk.value, { stream: true });
			var cut;
			while ((cut = pending.indexOf('\n\n')) >= 0) {
				parseBlock(pending.slice(0, cut));
				pending = pending.slice(cut + 2);
			}
		}
		if (pending.trim()) parseBlock(pending.trim());
		return finalEvt
			? { status: Number(finalEvt.status) || 200, body: finalEvt.body || {}, lost: false }
			: { status: 0, body: {}, lost: true };
	}

	// Text of the progress box; before the first stage it says "reading the chat".
	var AI_STAGE_KEYS = {
		read: 'ib.aiw_read',
		docs: 'ib.aiw_docs',
		image: 'ib.aiw_image',
		think: 'ib.aiw_think',
		tool: 'ib.aiw_tool',
		write: 'ib.aiw_write',
		send: 'ib.aiw_send',
	};
	var AI_SLOW_AFTER = 25; // after this many seconds add a "taking a bit longer" note
	function aiWorkView() {
		var work = _aiWork || { stage: '', start: Date.now(), order: '' };
		var secs = Math.max(0, Math.floor((Date.now() - work.start) / 1000));
		return {
			stage: window.t(AI_STAGE_KEYS[work.stage || 'read'] || 'ib.aiw_think'),
			secs: window.t('ib.aiw_secs', { n: secs }),
			slow: secs >= AI_SLOW_AFTER,
			order: work.order || '',
		};
	}
	// Repaint only the progress box; the owner may be typing in the reply box.
	function paintAiWork() {
		var workEl = _host && _host.querySelector('.ht-thread .ib-aiw');
		if (!workEl) return;
		var view = aiWorkView();
		var stageEl = workEl.querySelector('.ib-aiw-st'),
			secsEl = workEl.querySelector('.ib-aiw-s'),
			slowEl = workEl.querySelector('.ib-aiw-slow');
		if (stageEl && stageEl.textContent !== view.stage) stageEl.textContent = view.stage;
		if (secsEl) secsEl.textContent = view.secs;
		if (slowEl) slowEl.hidden = !view.slow;
	}
	function startAiTick() {
		if (_aiTimer) clearInterval(_aiTimer);
		_aiTimer = setInterval(paintAiWork, 1000);
	}
	function stopAiTick() {
		if (_aiTimer) clearInterval(_aiTimer);
		_aiTimer = null;
		_aiWork = null;
	}

	async function sendDraft(conv) {
		var draftEl = _host && _host.querySelector('.ht-thread .ib-draft-t');
		var draftText = draftEl ? draftEl.value.trim() : '';
		if (!draftText || _aiBusy) return;
		var learnBox = _host.querySelector('.ht-thread .ib-dr-learn-c'),
			learnRow = _host.querySelector('.ht-thread .ib-dr-learn');
		var learnFlag = learnBox && learnRow && !learnRow.hidden && learnBox.checked ? '1' : '0';
		_aiBusy = 'send';
		drawThread();
		try {
			var resp = await api('/conversations/' + conv.id + '/draft', {
				method: 'POST',
				body: fd({ action: 'send', text: draftText, learn: learnFlag }),
			});
			_draftEdit = null;
			_draftLearn = null;
			_actNote = null;
			if (resp && resp.learned) toast(window.t('ib.t_learned'));
		} catch (err) {
			_actNote = { text: window.t('ht.act_fail', { err: err.message }), err: true };
		}
		_aiBusy = '';
		refreshChat();
	}

	// Dropping a draft puts its instruction back into an empty composer so it can be tweaked;
	// existing text is never overwritten.
	async function dropDraft(conv) {
		if (_aiBusy) return;
		var instruction = String(((conv && conv.draft) || {}).instruction || '').trim();
		try {
			await api('/conversations/' + conv.id + '/draft', {
				method: 'POST',
				body: fd({ action: 'discard' }),
			});
		} catch (err) {
			setNote(window.t('ht.act_fail', { err: err.message }), true);
			return;
		}
		_draftEdit = null;
		var input = instruction && replyBox();
		if (input && !input.value.trim()) {
			input.value = instruction;
			input.dispatchEvent(new Event('input', { bubbles: true }));
			try {
				input.focus();
				input.setSelectionRange(instruction.length, instruction.length);
			} catch (ignored) {
				// focus is optional
			}
		}
		toast(window.t('ib.t_dropped'));
		refreshChat();
	}

	// "Ask the A.I. to answer this" under a message the bot skipped: it answers and sends.
	async function askNow(conv) {
		if (_aiBusy) return;
		var boxKey = boxKeyOf(conv); // public box of the chat; a failed send puts the words back there
		_aiBusy = 'now';
		drawThread();
		var result = {},
			failText = '';
		try {
			var resp = await fetch('/conversations/' + conv.id + '/ai-reply', {
				method: 'POST',
				body: fd({ mode: 'send' }),
			});
			try {
				result = await resp.json();
			} catch (err) {
				result = {};
			}
			if (!resp.ok || result.ok === false)
				failText = (result && result.error) || window.t('cb.loi_ma', { ma: resp.status });
		} catch (err) {
			failText = err.message;
		}
		_aiBusy = '';
		_actNote = failText
			? {
					text: window.t(result.text ? 'ht.act_send_failed' : 'ht.act_fail', { err: failText }),
					err: true,
				}
			: result.silent
				? { text: window.t('ib.ai_silent'), err: false }
				: null;
		if (failText && result.text) {
			var input = _host && _host.querySelector('.ht-thread .ib-cin textarea');
			if (input && input.getAttribute('data-box') === boxKey) input.value = result.text;
			else _boxText[boxKey] = String(result.text);
		} else if (!failText && !result.silent)
			toast(window.t(result.taught ? 'ib.t_sent_taught' : 'ib.t_sent'));
		refreshChat();
	}

	// Silence reason under the last customer message, taken from the judge log. If the A.I. may
	// answer and that message is still last, one tap asks it to answer now.
	function renderSilenceLine(conv) {
		var silence = _silence;
		if (!silence || !conv.bot_id) return '';
		var policy = window.NaotaReplyPolicy;
		var reason = silence.code
			? policy
				? policy.codeLabel(silence.code)
				: silence.code
			: silence.reason || '';
		if (!reason) return '';
		var point =
			silence.score == null
				? ''
				: ' (' +
					Number(silence.score).toFixed(2) +
					(silence.threshold != null ? ' / ' + Number(silence.threshold).toFixed(2) : '') +
					')';
		var lastMsg = _msgs[_msgs.length - 1];
		var askable =
			conv.ai_allowed &&
			modeOf(conv) === 'ai' &&
			_running &&
			lastMsg &&
			lastMsg.sender_type === 'customer';
		return (
			'<div class="ht-silent">' +
			ic('info') +
			' <span>' +
			esc(window.t('ht.silent', { why: reason + point })) +
			'</span>' +
			(policy
				? ' <button type="button" class="ht-silent-why">' +
					esc(window.t('ht.silent_why')) +
					'</button>'
				: '') +
			(askable
				? ' <button type="button" class="ib-silent-ask"' +
					(_aiBusy ? ' disabled' : '') +
					'>' +
					(_aiBusy === 'now' ? spin() + ' ' : '') +
					esc(window.t(_aiBusy === 'now' ? 'ib.ai_busy' : 'ib.ask_ai_now')) +
					'</button>'
				: '') +
			'</div>'
		);
	}

	// ---- mic: dictation into the reply box
	// Same engine as the team chat (dictate.js). Nothing is sent automatically; the owner reviews,
	// then presses Send or A.I. reply (where the words become the instruction).
	function dictOn(conv) {
		return !!(_dict && _dictState !== 'idle' && conv && conv.id === _dictConv);
	}

	// Enter while recording stops and sends at once. The mic redraw moves focus off the box, so
	// the key is caught on the document.
	var _dictKeyWatch = false;
	function watchDictEnter() {
		if (_dictKeyWatch) return;
		_dictKeyWatch = true;
		document.addEventListener(
			'keydown',
			function (evt) {
				if (!_conv || !dictOn(_conv) || _chon !== _dictConv) return;
				var acts = window.NaotaActs;
				var isSend = acts
					? acts.enterSends(evt, false)
					: evt.key === 'Enter' && !evt.shiftKey && !evt.isComposing;
				if (!isSend) return;
				var target = evt.target,
					tagName = String((target && target.tagName) || '').toUpperCase();
				var inBox =
					!target ||
					tagName === 'BODY' ||
					tagName === 'HTML' ||
					target === replyBox() ||
					!!(target.classList && target.classList.contains('ib-mic'));
				if (!inBox) return;
				evt.preventDefault();
				evt.stopPropagation();
				sendReply(_conv);
			},
			true,
		);
	}

	function micHtml(conv) {
		var state = dictOn(conv) ? _dictState : 'idle';
		var caption = window.t(
			state === 'idle' ? 'ib.mic' : state === 'transcribing' ? 'ib.mic_busy' : 'ib.mic_stop',
		);
		return (
			'<button type="button" class="s-btn-ghost ib-mic' +
			(state !== 'idle' ? ' is-rec' : '') +
			'" aria-pressed="' +
			(state === 'listening' ? 'true' : 'false') +
			'" title="' +
			esc(caption) +
			'" aria-label="' +
			esc(caption) +
			'"' +
			(state === 'transcribing' ? ' disabled' : '') +
			'>' +
			(state === 'idle' ? ic('mic') : state === 'transcribing' ? spin() : ic('square')) +
			'</button>'
		);
	}

	function replyBox() {
		return _host && _host.querySelector('.ht-thread .ib-cin textarea');
	}

	function paintMic() {
		var micBtn = _host && _host.querySelector('.ht-thread .ib-mic');
		if (micBtn && _conv) micBtn.outerHTML = micHtml(_conv);
		var micNow = _host && _host.querySelector('.ht-thread .ib-mic');
		if (micNow && _conv) {
			var conv = _conv;
			micNow.onclick = function () {
				toggleMic(conv);
			};
		}
		var input = replyBox();
		if (input) input.readOnly = dictOn(_conv);
	}

	function isTouchDevice() {
		try {
			return !!(window.matchMedia && window.matchMedia('(pointer: coarse)').matches);
		} catch (err) {
			return false;
		}
	}

	// Recent messages of the open chat, used to polish the dictated sentence (dictate.js).
	function dictContext() {
		var dictate = window.NaotaDictate;
		var msgsEl = _host && _host.querySelector('.ht-thread .ht-msgs');
		return dictate && dictate.recentMessages
			? dictate.recentMessages(msgsEl, '.ht-msg:not(.ht-react) .ht-bubble', 4)
			: [];
	}

	function toggleMic(conv) {
		var dictate = window.NaotaDictate;
		if (!dictate) {
			setNote(window.t('dict.unsupported'), true);
			return;
		}
		if (_dict && _dictState === 'listening') {
			_dict.stop();
			return;
		}
		if (_dict && _dictState !== 'idle') return;
		var input = replyBox();
		// Hide the phone keyboard while listening (see composer-dictate.js).
		if (input && isTouchDevice() && document.activeElement === input) {
			try {
				input.blur();
			} catch (err) {
				// ignore
			}
		}
		_dictBase = input ? input.value : '';
		_dictLastHeard = '';
		_dictConv = conv.id;
		_dictSend = false;
		if (_actNote) setNote('');
		// Computers show words live in the box; phones wait for the end. When recording stops the
		// main model rewrites the sentence in context and that version is used or sent.
		var convId = conv.id;
		var liveMode = !(dictate.isPhoneUA && dictate.isPhoneUA());
		var session = dictate.create({
			context: dictContext,
			onText: function (heard, isFinal) {
				if (_dict !== session) return;
				_dictLastHeard = String(heard || '');
				if (isFinal || !liveMode || _dictState !== 'listening' || _chon !== convId) return;
				var area = replyBox();
				if (area) {
					area.value = dictate.joinText(_dictBase, _dictLastHeard);
					area.style.height = 'auto';
					area.style.height = area.scrollHeight + 'px';
					area.scrollTop = area.scrollHeight;
				}
			},
			onState: function (state) {
				if (_dict !== session) return;
				var prevState = _dictState;
				_dictState = state;
				if (state === 'idle') _dict = null;
				paintMic();
				if (state !== 'idle' || prevState === 'idle') return;
				var sendAfter = _dictSend,
					heardText = _dictLastHeard;
				_dictSend = false;
				_dictLastHeard = '';
				if (_chon !== _dictConv || !_conv) return;
				var area = replyBox();
				if (area && heardText) {
					area.value = dictate.joinText(_dictBase, heardText);
					area.style.height = 'auto';
					area.style.height = area.scrollHeight + 'px';
					area.scrollTop = area.scrollHeight;
				}
				if (sendAfter) {
					sendReply(_conv);
					return;
				}
				if (area && !isTouchDevice()) {
					try {
						area.focus();
						area.setSelectionRange(area.value.length, area.value.length);
					} catch (err) {
						// ignore
					}
				}
			},
			onError: function (errCode) {
				var onIos = dictate.isIOS && dictate.isIOS();
				setNote(
					window.t(
						errCode === 'denied'
							? onIos
								? 'dict.denied_ios'
								: 'dict.denied'
							: errCode === 'service'
								? onIos
									? 'dict.service_ios'
									: 'dict.service'
								: errCode === 'unsupported'
									? 'dict.unsupported'
									: errCode === 'nothing'
										? dictate.nothingKey
											? dictate.nothingKey()
											: 'dict.nothing'
										: 'dict.failed',
					),
					true,
				);
			},
		});
		_dict = session;
		_dictState = 'listening';
		watchDictEnter();
		paintMic();
		session.start();
	}

	// Chat switched or page left: drop the recording, it belongs to its own chat.
	function dropMic() {
		if (!_dict) return;
		var session = _dict;
		_dict = null;
		_dictState = 'idle';
		_dictSend = false;
		_dictLastHeard = '';
		try {
			session.cancel();
		} catch (err) {
			// ignore
		}
	}

	// Reply composer: Send sends the text as is, A.I. reply treats it as an instruction. Sending
	// here takes over the chat from the bot; on a personal account it goes out under the owner's name.
	// The + button queues images or files shown above the box; the text becomes the first file's
	// caption. Facebook comments take one image; Instagram comments and private replies take none.
	function fileMode(conv, privTarget) {
		var kind = chatKind(conv);
		if (privTarget || kind === 'igc' || kind === 'thc' || !canDo(conv.channel, 'gui_file'))
			return '';
		return kind === 'fbc' ? 'image' : 'any';
	}
	function queuedFiles(conv) {
		return (conv && _pendingByConv[conv.id]) || [];
	}
	function queuedFilesHtml(conv) {
		var pending = queuedFiles(conv);
		if (!pending.length) return '';
		return (
			'<div class="ib-files">' +
			pending
				.map(function (entry, idx) {
					var preview = /^image\//.test(entry.file.type || '') && entry.url;
					return (
						'<span class="ib-file" title="' +
						esc(entry.file.name) +
						'">' +
						(preview
							? '<img src="' + esc(entry.url) + '" alt="">'
							: '<span class="ib-file-ico">' +
								ic('paperclip') +
								'</span><span class="ib-file-n">' +
								esc(entry.file.name) +
								'</span>') +
						'<button type="button" class="ib-file-x" data-i="' +
						idx +
						'" aria-label="' +
						esc(window.t('ht.file_remove')) +
						'">' +
						ic('x') +
						'</button></span>'
					);
				})
				.join('') +
			'</div>'
		);
	}
	// ---- paste and drop into the reply box
	// The main chat listens on the whole document, so without this a pasted picture went into the
	// hidden main chat. The box carries data-localdrop and stops the event; the main chat also
	// ignores files when off screen (app.js mainChatOnScreen). Only where the + button exists;
	// Facebook comment threads accept images only. Bytes are copied during the event because
	// phones allow reading the file only then (as teams.js grabFile).
	function grabFile(file) {
		var loader;
		try {
			loader = file.arrayBuffer();
		} catch (err) {
			return Promise.resolve(file);
		}
		return Promise.resolve(loader)
			.then(function (bytes) {
				return bytes && bytes.byteLength
					? new File([bytes], file.name || 'pasted.png', {
							type: file.type || 'application/octet-stream',
							lastModified: file.lastModified || Date.now(),
						})
					: file;
			})
			.catch(function () {
				return file;
			});
	}
	function acceptFiles(conv, incoming) {
		var mode = fileMode(conv, privOn(conv)),
			rejected = [];
		var accepted = Array.prototype.filter.call(incoming || [], function (file) {
			var allowed = mode === 'any' || (mode === 'image' && /^image\//.test(file.type || ''));
			if (!allowed && mode === 'image') rejected.push(file.name || 'file');
			return allowed;
		});
		if (rejected.length) alert(window.t('ht.file_img_only', { ten: rejected.join(', ') }));
		if (accepted.length)
			Promise.all(accepted.map(grabFile)).then(function (loaded) {
				addFiles(conv, loaded);
			});
	}
	function hasFiles(evt) {
		return !!(
			evt.dataTransfer && Array.prototype.indexOf.call(evt.dataTransfer.types || [], 'Files') >= 0
		);
	}
	function wireFileDrop(conv, composeEl) {
		if (!composeEl) return;
		composeEl.setAttribute('data-localdrop', '');
		composeEl.onpaste = function (evt) {
			var clip = evt.clipboardData,
				pasted = [];
			Array.prototype.forEach.call((clip && clip.items) || [], function (item) {
				if (item.kind === 'file') {
					var file = item.getAsFile();
					if (file) pasted.push(file);
				}
			});
			if (!pasted.length) return; // plain text pastes normally
			evt.preventDefault();
			evt.stopPropagation();
			acceptFiles(conv, pasted);
		};
		var dragDepth = 0;
		composeEl.ondragenter = function (evt) {
			if (hasFiles(evt)) {
				dragDepth++;
				composeEl.classList.add('is-drop');
			}
		};
		composeEl.ondragover = function (evt) {
			if (hasFiles(evt)) {
				evt.preventDefault();
				evt.dataTransfer.dropEffect = 'copy';
			}
		};
		composeEl.ondragleave = function () {
			if (--dragDepth <= 0) {
				dragDepth = 0;
				composeEl.classList.remove('is-drop');
			}
		};
		composeEl.ondrop = function (evt) {
			dragDepth = 0;
			composeEl.classList.remove('is-drop');
			if (!hasFiles(evt)) return;
			evt.preventDefault();
			evt.stopPropagation();
			acceptFiles(conv, evt.dataTransfer.files);
		};
	}
	function addFiles(conv, incoming) {
		var pending = _pendingByConv[conv.id] || (_pendingByConv[conv.id] = []);
		var tooBig = [];
		Array.prototype.forEach.call(incoming || [], function (file) {
			if (file.size > MAX_FILE) {
				tooBig.push(file.name);
				return;
			}
			pending.push({
				file: file,
				url:
					/^image\//.test(file.type || '') && window.URL && URL.createObjectURL
						? URL.createObjectURL(file)
						: '',
			});
		});
		if (tooBig.length)
			alert(window.t('ht.file_big', { ten: tooBig.join(', '), mb: MAX_FILE / 1048576 }));
		_threadSig = '';
		drawThread();
	}
	function unqueueFile(conv, idx) {
		var pending = _pendingByConv[conv.id] || [];
		var removed = pending.splice(idx, 1)[0];
		if (removed && removed.url && window.URL && URL.revokeObjectURL)
			URL.revokeObjectURL(removed.url);
		if (!pending.length) delete _pendingByConv[conv.id];
		drawThread();
	}
	function composeHtml(conv) {
		var view = window.NaotaInboxV5,
			channel = channelOf(conv.channel),
			t = window.t;
		var hasBot = !!conv.bot_id;
		var draftObj = conv.draft && String(conv.draft.text || '').trim() ? conv.draft : null;
		// On a personal account the placeholder says the message goes out under the owner's name.
		var accountName = channel.kind === 'account' ? accLabel(conv) || channel.nhan : '';
		// The Enter hint is for computers only; on phones Enter adds a line.
		var touchUi = !!(
			window.NaotaActs &&
			window.NaotaActs.touchMain &&
			window.NaotaActs.touchMain()
		);
		var placeholder = accountName
			? t(hasBot ? 'ib.cin_ph_as_ai' : 'ib.cin_ph_as', { ten: accountName })
			: t(hasBot ? 'ib.cin_ph_ai' : touchUi ? 'ib.cin_ph_touch' : 'ht.gui_ph');
		var busyKind = _aiBusy === 'redo' || _aiBusy === 'send' ? _aiBusy : '';
		// While the A.I. drafts for this chat, the progress box takes the draft's place.
		var aiWriting =
			(_aiBusy === 'ask' || _aiBusy === 'redo') && _aiWork && _aiWork.conv === conv.id;
		var privTarget = privOn(conv),
			replyTarget = replyTargetOf(conv);
		// A suggested private message fills the box, so hide the thread draft meanwhile.
		if (privTarget) draftObj = null;
		if (privTarget) placeholder = t('ht.priv_ph');
		else if (replyTarget)
			placeholder = t('ht.cmt_reply_ph', { name: replyTarget.name || t('ht.cmt_someone') });
		var mode = fileMode(conv, privTarget);
		return (
			'<div class="ht-compose' +
			(draftObj || aiWriting ? ' has-draft' : '') +
			'">' +
			noteHtml() +
			(privTarget ? '' : cmtTargetHtml(conv, replyTarget)) +
			'<div class="ib-cbox">' +
			(aiWriting && view
				? view.workingHtml(aiWorkView(), ic)
				: draftObj && view
					? view.draftHtml(draftObj, busyKind || (_aiBusy ? 'x' : ''), ic)
					: '') +
			queuedFilesHtml(conv) +
			'<div class="ib-cin">' +
			'<textarea rows="1" placeholder="' +
			esc(placeholder) +
			'" aria-label="' +
			esc(t('ib.cin_aria')) +
			'" data-box="' +
			esc(boxKeyOf(conv)) +
			'"></textarea>' +
			micHtml(conv) +
			(mode
				? '<button type="button" class="s-btn-ghost ib-plus" title="' +
					esc(t(mode === 'image' ? 'ht.file_add_img' : 'ht.file_add')) +
					'" aria-label="' +
					esc(t(mode === 'image' ? 'ht.file_add_img' : 'ht.file_add')) +
					'">' +
					ic('plus') +
					'</button>' +
					'<input type="file" class="ib-plus-in" hidden multiple' +
					(mode === 'image' ? ' accept="image/*"' : '') +
					'>'
				: '') +
			// Icon buttons with the name as tooltip and aria label. The A.I. button also works in the
			// private composer, where its text is sent through the private path.
			(hasBot
				? '<button type="button" class="s-btn-ghost ib-ask ib-icon-btn"' +
					(_aiBusy ? ' disabled' : '') +
					' title="' +
					esc(
						_aiBusy === 'ask'
							? t('ib.ai_busy')
							: t('ib.ai_reply') + ': ' + t(privTarget ? 'ht.priv_ai_t' : 'ib.ai_reply_t'),
					) +
					'" aria-label="' +
					esc(t(_aiBusy === 'ask' ? 'ib.ai_busy' : 'ib.ai_reply')) +
					'">' +
					(_aiBusy === 'ask' ? spin() : ic('sparkles')) +
					'</button>'
				: '') +
			'<button type="button" class="s-btn ht-send ib-icon-btn" title="' +
			esc(t('ht.gui')) +
			'" aria-label="' +
			esc(t('ht.gui')) +
			'">' +
			ic('send') +
			'</button>' +
			'</div></div>' +
			'</div>'
		);
	}

	// Target of a comment thread composer: the thread, one comment (Reply) or the first private
	// message to a commenter. A private message then continues in the private chat.
	function privOn(conv) {
		return !!(conv && _privFor && _privFor.conv === conv.id && allowsPrivateReply(conv))
			? _privFor
			: null;
	}
	function replyTargetOf(conv) {
		return !!(conv && _cmtReply && _cmtReply.conv === conv.id && isComment(conv))
			? _cmtReply
			: null;
	}
	function dmBadge(conv, px) {
		return onInstagram(conv)
			? window.Icons && Icons.kenh
				? Icons.kenh('instagram', { size: px })
				: ''
			: channelLogo('messenger', px);
	}
	function quoteSnippet(raw) {
		var quote = String(raw || '')
			.replace(/\s+/g, ' ')
			.trim();
		return quote.length > 70 ? quote.slice(0, 69) + '…' : quote;
	}
	// Banner above the box while replying to one comment.
	function cmtTargetHtml(conv, target) {
		var t = window.t;
		if (!target) return '';
		var nameHtml = '<b>' + esc(target.name || t('ht.cmt_someone')) + '</b>';
		var pieces = esc(t('ht.cmt_reply_to', { name: '\u0001' })).split('\u0001');
		var quote = quoteSnippet(target.text);
		return (
			'<div class="ht-cmt-target">' +
			ic('reply') +
			'<span class="ht-cmt-tt">' +
			pieces[0] +
			nameHtml +
			(pieces[1] || '') +
			(quote ? ' <i>“' + esc(quote) + '”</i>' : '') +
			'</span>' +
			'<button type="button" class="s-btn-ghost ht-cmt-x" aria-label="' +
			esc(t('common.close')) +
			'" title="' +
			esc(t('common.close')) +
			'">' +
			ic('x') +
			'</button></div>'
		);
	}

	// Private message with no private chat yet: the pane becomes that private chat view, stating
	// nothing was sent privately so far. Back returns to the thread; the first message is sent
	// from this view and the real chat replaces it.
	function privateViewHtml(conv, target) {
		var t = window.t,
			igChat = onInstagram(conv);
		var personName = target.name || t('ht.cmt_someone');
		var dmConv = {
			channel: 'messenger',
			external_chat_id: igChat ? 'ig:' : '',
			chat_type: 'private',
		};
		var quote = quoteSnippet(target.text);
		return (
			'<div class="ht-head ht-priv-head">' +
			'<button type="button" class="s-btn-ghost ht-back" aria-label="' +
			esc(t('ht.priv_back')) +
			'" title="' +
			esc(t('ht.priv_back')) +
			'">' +
			ic('arrow-left') +
			'</button>' +
			avatarMarkup(dmConv, personName) +
			'<div class="ht-head-text"><span class="ib-hname"><strong>' +
			esc(personName) +
			'</strong></span>' +
			'<small>' +
			chipOf(dmConv) +
			(accLabel(conv) ? ' · ' + esc(accLabel(conv)) : '') +
			'</small></div>' +
			infoBtn() +
			infoBody(esc(t('ht.priv_how'))) +
			'</div>' +
			'<div class="ht-msgs ht-priv-msgs">' +
			'<div class="ht-priv-from">' +
			commentBadge('16px', conv) +
			'<span>' +
			esc(t('ht.priv_from', { name: personName })) +
			(quote ? ' <i>“' + esc(quote) + '”</i>' : '') +
			'</span></div>' +
			'<div class="ht-empty ht-priv-empty">' +
			dmBadge(conv, '30px') +
			'<b>' +
			esc(t('ht.priv_none', { name: personName })) +
			'</b>' +
			'<span>' +
			esc(t('ht.priv_none_d')) +
			'</span></div>' +
			'</div>'
		);
	}
	function closePrivate() {
		dropMic();
		_privFor = null;
		_threadSig = '';
		drawThread();
	}

	// Open the private chat for a comment: the existing one, else the private chat view.
	async function cmtPrivate(conv, msgId) {
		var msg = _msgs.filter(function (entry) {
			return String(entry.id) === String(msgId);
		})[0];
		if (!msg || !conv) return;
		var commentId = String(msg.external_message_id || '');
		var resp;
		try {
			resp = await api(
				'/conversations/' + conv.id + '/private-chat?comment_id=' + encodeURIComponent(commentId),
			);
		} catch (err) {
			toast(window.t('ht.loi_gui') + ' ' + err.message);
			return;
		}
		if (!_conv || _conv.id !== conv.id) return;
		if (resp && resp.dm_conversation_id) {
			await openConv(resp.dm_conversation_id);
			return;
		}
		if (!resp || !resp.can_send) {
			toast(window.t('ht.cmt_priv_used'));
			return;
		}
		// Stop a running recording so its words stay with the box being left.
		dropMic();
		_cmtReply = null;
		_privFor = {
			conv: conv.id,
			mid: msg.id,
			cid: commentId,
			name: msg.sender_name || resp.name || '',
			text: msg.text || '',
		};
		focusComposer();
	}
	function startCommentReply(conv, msgId) {
		var msg = _msgs.filter(function (entry) {
			return String(entry.id) === String(msgId);
		})[0];
		if (!msg || !conv) return;
		_privFor = null;
		_cmtReply = {
			conv: conv.id,
			mid: msg.id,
			cid: String(msg.external_message_id || ''),
			name: msg.sender_name || '',
			text: msg.text || '',
		};
		focusComposer();
	}
	function focusComposer() {
		_threadSig = '';
		drawThread();
		var input = _host && _host.querySelector('.ht-thread .ib-cin textarea');
		if (input) input.focus();
	}
	// Older private message stored in the comment thread: its line opens the private chat.
	async function openPrivateThread(conv, commentId) {
		var resp;
		try {
			resp = await api(
				'/conversations/' + conv.id + '/private-chat?comment_id=' + encodeURIComponent(commentId),
			);
		} catch (err) {
			return;
		}
		if (resp && resp.dm_conversation_id) await openConv(resp.dm_conversation_id);
		else toast(window.t('ht.cmt_priv_gone'));
	}

	async function sendReply(conv) {
		if (dictOn(conv)) {
			_dictSend = true;
			if (_dictState === 'listening') _dict.stop();
			return;
		}
		var threadEl = _host.querySelector('.ht-thread');
		var input = threadEl && threadEl.querySelector('.ib-cin textarea');
		var sendBtn = threadEl && threadEl.querySelector('.ht-send');
		if (!input || _sending) return;
		var text = input.value.trim();
		var fromBox = input.getAttribute('data-box') || ''; // source box of these words, cleared later if left
		var privTarget = privOn(conv),
			replyTarget = replyTargetOf(conv);
		var files = fileMode(conv, !!privTarget) ? queuedFiles(conv).slice() : [];
		if (!text && !files.length) return;
		_sending = true;
		input.disabled = true;
		if (sendBtn) sendBtn.disabled = true;
		try {
			// Files go first, one by one; the text rides as the first caption so nothing is sent twice.
			while (files.length) {
				var firstFile = files[0];
				await api('/conversations/' + conv.id + '/send-file', {
					method: 'POST',
					body: fd({ file: firstFile.file, text: text }),
				});
				clearSent(fromBox, text);
				text = '';
				input.value = '';
				files.shift();
				var remaining = _pendingByConv[conv.id] || [];
				if (remaining[0] === firstFile) {
					remaining.shift();
					if (firstFile.url && window.URL && URL.revokeObjectURL)
						URL.revokeObjectURL(firstFile.url);
				}
				if (!remaining.length) delete _pendingByConv[conv.id];
			}
			var dmId = 0;
			if (text && privTarget) {
				var privResp = await api('/conversations/' + conv.id + '/private-reply', {
					method: 'POST',
					body: fd({ text: text, comment_id: privTarget.cid }),
				});
				// One private message per comment; the talk continues in the private chat.
				_privFor = null;
				dmId = (privResp && privResp.dm_conversation_id) || 0;
			} else if (text) {
				await api('/conversations/' + conv.id + '/reply', {
					method: 'POST',
					body: fd(replyTarget ? { text: text, reply_to: replyTarget.mid } : { text: text }),
				});
				_cmtReply = null;
			}
			clearSent(fromBox, text);
			input.value = '';
			if (dmId) {
				_sending = false;
				input.disabled = false;
				if (sendBtn) sendBtn.disabled = false;
				load(true);
				await openConv(dmId);
				return;
			}
		} catch (err) {
			alert(window.t('ht.loi_gui') + ' ' + err.message);
		}
		_sending = false;
		input.disabled = false;
		if (sendBtn) sendBtn.disabled = false;
		_threadSig = '';
		await loadThread(false);
		load(true);
		var inputNow = threadEl && threadEl.querySelector('.ib-cin textarea');
		if (inputNow) inputNow.focus();
	}

	// i18n keys for the Zalo delivery state of a bot reply (conversations.set_zalo_delivery).
	// "accepted" has no entry on purpose: a delivered reply shows no line. Reasons follow
	// conversations.ZALO_DELIVERY_REASONS plus "stale".
	var RECEIPT_KEYS = {
		sending: 'ht.zalo_sending',
		failed: 'ht.zalo_failed',
		unknown: 'ht.zalo_unknown',
		cancelled: 'ht.zalo_cancelled',
	};
	// Outcome of each message the bot sent to another chat with a send tool (send_receipt.take).
	var SEND_OUTCOME = { sent: 'ht.send_sent', failed: 'ht.send_failed', unknown: 'ht.send_unknown' };
	var RECEIPT_REASONS = {
		superseded: 'ht.zalo_why.superseded',
		silent: 'ht.zalo_why.silent',
		image_unconfirmed: 'ht.zalo_why.image_unconfirmed',
		bot_stopped: 'ht.zalo_why.bot_stopped',
		interrupted: 'ht.zalo_why.interrupted',
		stale: 'ht.zalo_why.stale',
	};

	// Placeholder sender names stored by older code ("Bot" for an A.I. reply, "Bạn"/"You" for a
	// person; matched as data, never displayed). They fall back to the agent name and "You".
	var GENERIC_NAMES = { 'bot': 1, 'b\u1ea1n': 1, 'you': 1 };
	function isGenericName(name) {
		return !name || !!GENERIC_NAMES[String(name).trim().toLowerCase()];
	}

	// Author label of an outgoing message: an agent gets its icon (the one used to send, else the
	// chat bot's, else sparkles), its name and an AI tag; a person gets a person icon and a name
	// (the owner's Zalo name, "Staff" or "You").
	function senderName(msg) {
		if (msg.sender_type === 'ai') {
			return !isGenericName(msg.sender_name)
				? String(msg.sender_name)
				: (_conv && _conv.bot_name) || window.t('ht.bot');
		}
		if (msg.sender_type === 'human')
			return !isGenericName(msg.sender_name) ? String(msg.sender_name) : window.t('ht.ban');
		return msg.sender_type === 'customer' ? msg.sender_name || '' : '';
	}
	function botIconHtml(msg) {
		var iconName = (msg.metadata && msg.metadata.bot_icon) || (_conv && _conv.bot_icon) || '';
		// Unknown icon names would render "?": use the sparkles instead.
		var hasIcon = iconName && (!window.Icons || !window.Icons.has || window.Icons.has(iconName));
		return ic(hasIcon ? iconName : 'sparkles');
	}
	function senderHtml(msg, align, label) {
		if (align === 'bot') {
			return (
				'<span class="ht-who ai" title="' +
				esc(window.t('ht.who_ai_tip')) +
				'">' +
				botIconHtml(msg) +
				'<b>' +
				esc(label) +
				'</b><span class="ht-who-tag">' +
				esc(window.t('ht.who_ai')) +
				'</span></span>'
			);
		}
		if (align === 'nguoi') {
			return (
				'<span class="ht-who human" title="' +
				esc(window.t('ht.who_human_tip')) +
				'">' +
				ic('user-round') +
				'<b>' +
				esc(label) +
				'</b></span>'
			);
		}
		return label ? esc(label) : '';
	}

	// One message row. align is the row's CSS class (khach customer, bot agent, nguoi staff,
	// hethong system), a class contract shared with every inbox stylesheet.
	function renderMessage(msg) {
		var align =
			msg.sender_type === 'customer'
				? 'khach'
				: msg.sender_type === 'ai'
					? 'bot'
					: msg.sender_type === 'human'
						? 'nguoi'
						: 'hethong';
		var senderLabel = senderName(msg);
		if (msg.message_type === 'reaction') return renderReaction(msg, align, senderLabel);
		var bodyHtml;
		// Photos and files via ht-media.js: photos in the bubble, files as download cards, only the
		// real caption kept (server paths and bare image links hidden). Outgoing photos render too,
		// so the owner can check what was sent. Every non text message uses the same parser.
		var showMedia =
			msg.sender_type === 'customer' || (msg.message_type && msg.message_type !== 'text');
		var mediaInfo =
			showMedia && window.NaotaHtMedia
				? window.NaotaHtMedia.phanTich(msg, msg.conversation_id)
				: null;
		var mediaShown = !!(mediaInfo && (mediaInfo.anh || mediaInfo.file));
		if (mediaShown) {
			bodyHtml =
				window.NaotaHtMedia.html(mediaInfo, esc, ic, window.t) +
				(mediaInfo.chu ? '<div class="ht-chu-thich">' + esc(mediaInfo.chu) + '</div>' : '');
		} else if (msg.sender_type === 'ai' && window.mdToHtml) {
			try {
				bodyHtml = window.mdToHtml(msg.text || '', '');
			} catch (err) {
				bodyHtml = esc(msg.text || '');
			}
		} else {
			bodyHtml = esc(msg.text || '');
		}
		var typeHtml =
			msg.message_type && msg.message_type !== 'text' && !mediaShown
				? '<span class="ht-loai">' +
					ic(
						msg.message_type === 'image'
							? 'image'
							: msg.message_type === 'audio'
								? 'mic'
								: 'paperclip',
					) +
					' ' +
					esc(msg.message_type) +
					'</span>'
				: '';
		var failHtml =
			msg.metadata && msg.metadata.loi
				? '<div class="ht-msg-loi">' + ic('triangle-alert') + ' ' + esc(msg.metadata.loi) + '</div>'
				: '';
		// Delivery state comes from the transport result, not from the model. Delivered replies show
		// nothing; pending, failed or unknown ones say so with the reason.
		var zaloDelivery = msg.sender_type === 'ai' && msg.metadata && msg.metadata.zalo_delivery;
		var deliveryMarkup = '';
		if (zaloDelivery && RECEIPT_KEYS[zaloDelivery.state]) {
			var reasonText = RECEIPT_REASONS[zaloDelivery.reason]
				? window.t(RECEIPT_REASONS[zaloDelivery.reason])
				: zaloDelivery.error || '';
			var failed = zaloDelivery.state === 'failed' || zaloDelivery.state === 'unknown';
			deliveryMarkup =
				'<div class="' +
				(failed ? 'ht-msg-loi' : 'ht-msg-h') +
				'">' +
				(failed ? ic('triangle-alert') + ' ' : '') +
				esc(window.t(RECEIPT_KEYS[zaloDelivery.state])) +
				(reasonText ? ' · ' + esc(reasonText) : '') +
				'</div>';
		}
		// Attached to the bot reply, or to the customer message when the turn ended silently.
		var sendLog = msg.metadata && msg.metadata.sends;
		(Array.isArray(sendLog) ? sendLog : []).forEach(function (send) {
			if (!send || !SEND_OUTCOME[send.status]) return;
			var sent = send.status === 'sent',
				detail = sent ? send.message_id : send.reason;
			deliveryMarkup +=
				'<div class="' +
				(sent ? 'ht-msg-h' : 'ht-msg-loi') +
				'">' +
				ic(sent ? 'send' : 'triangle-alert') +
				' ' +
				esc(window.t(SEND_OUTCOME[send.status], { to: send.to || send.tool || '?' })) +
				(detail ? ' · ' + esc(detail) : '') +
				'</div>';
		});
		if (msg.metadata && msg.metadata.private_reply_to) {
			// Older private messages copied into the comment thread: one line that opens the private chat.
			var igChat = onInstagram(_conv);
			return (
				'<div class="ht-msg hethong ht-priv-old"><button type="button" class="ht-priv-open" data-cmt-open="' +
				esc(msg.metadata.private_reply_to) +
				'">' +
				(igChat
					? badgeOf({ channel: 'messenger', external_chat_id: 'ig:' }, '14px')
					: channelLogo('messenger', '14px')) +
				'<span>' +
				esc(window.t(igChat ? 'ht.priv_sent_ig' : 'ht.priv_sent')) +
				': “' +
				esc(quoteSnippet(msg.text)) +
				'”</span>' +
				'<b>' +
				esc(window.t('ht.cmt_priv_open')) +
				'</b></button></div>'
			);
		}
		if (msg.metadata && msg.metadata.reply_to_comment) {
			typeHtml =
				'<span class="ht-loai ht-reply-tag">' +
				ic('reply') +
				' ' +
				esc(
					window.t('ht.cmt_replied_to', {
						name: msg.metadata.reply_to_name || window.t('ht.cmt_someone'),
					}),
				) +
				'</span>' +
				typeHtml;
		}
		// Author and time under the bubble. Names only in groups and comment threads; a one to one
		// chat already names the customer in the head.
		var commentThread = !!(_conv && isComment(_conv));
		if (align === 'khach' && _conv && _conv.chat_type !== 'group' && !commentThread)
			senderLabel = '';
		var senderMarkup = senderHtml(msg, align, senderLabel);
		// The pin follows the time: always on pinned messages (tap to unpin), on hover or focus otherwise.
		var canPin = !!msg.id && align !== 'hethong';
		var isPinned =
			canPin &&
			_pins.some(function (pin) {
				return pin.message_id === msg.id;
			});
		return (
			'<div class="ht-msg ' +
			align +
			(isPinned ? ' pinned' : '') +
			'"' +
			(canPin ? ' data-mid="' + esc(msg.id) + '"' : '') +
			'>' +
			'<div class="ht-bubble">' +
			typeHtml +
			bodyHtml +
			'</div>' +
			failHtml +
			deliveryMarkup +
			'<div class="ht-msg-h">' +
			senderMarkup +
			(senderMarkup ? ' · ' : '') +
			esc(timeLabel(msg.created_at)) +
			(canPin ? pinButtonHtml(msg.id, isPinned) : '') +
			'</div>' +
			(commentThread && align === 'khach' ? cmtActsHtml(msg) : '') +
			'</div>'
		);
	}

	// Under each customer comment: Reply, and on Facebook and Instagram, Message privately.
	function cmtActsHtml(msg) {
		if (!msg.id || !msg.external_message_id) return '';
		var tr = window.t,
			meta = msg.metadata || {};
		var markup =
			'<div class="ht-cmt-acts"><button type="button" class="ht-cmt-act" data-cmt-reply="' +
			esc(msg.id) +
			'">' +
			ic('reply') +
			'<span>' +
			esc(tr('ht.cmt_reply')) +
			'</span></button>';
		if (allowsPrivateReply(_conv)) {
			var privDone = !!(meta.private_dm || meta.private_sent);
			markup +=
				'<button type="button" class="ht-cmt-act" data-cmt-priv="' +
				esc(msg.id) +
				'">' +
				dmBadge(_conv, '15px') +
				'<span>' +
				esc(tr(privDone ? 'ht.cmt_priv_open' : 'ht.priv_private')) +
				'</span></button>';
		}
		return markup + '</div>';
	}

	// Reactions render as a small line on the reacting side with the emoji and its target, not as a bubble.
	function renderReaction(msg, align, label) {
		var reaction = (msg.metadata && msg.metadata.reaction) || {};
		var glyph = reaction.emoji || reaction.code || '';
		var targetText = String(reaction.target_text || '')
			.replace(/\s+/g, ' ')
			.trim();
		if (targetText.length > 80) targetText = targetText.slice(0, 79) + '…';
		// The actor follows the side. Customer reactions often lack a name: one to one chats use the
		// customer's name, groups say "Customer".
		var conv = _conv || {};
		var actor =
			label ||
			(align === 'khach'
				? (conv.chat_type !== 'group' && (conv.customer_name || conv.title)) ||
					window.t('ht.react_cust')
				: align === 'nguoi'
					? window.t('ht.ban')
					: window.t('ht.bot'));
		var sentence = reaction.removed
			? window.t('ht.react_off', { who: actor })
			: targetText
				? window.t('ht.react_on', { who: actor, quote: '“' + targetText + '”' })
				: window.t('ht.react_any', { who: actor });
		return (
			'<div class="ht-msg ht-react ' +
			align +
			(reaction.removed ? ' off' : '') +
			'">' +
			'<div class="ht-react-row"><span class="ht-react-emoji">' +
			esc(glyph) +
			'</span>' +
			'<span class="ht-react-txt">' +
			esc(sentence) +
			' · ' +
			esc(timeLabel(msg.created_at)) +
			'</span></div>' +
			'</div>'
		);
	}

	// ---- account card (Channels tab)
	var ACCOUNT_STATES = {
		running: ['ht.tk_dang_chay', 'ok'],
		starting: ['ht.tk_khoi_dong', 'wait'],
		error: ['ht.tk_loi', 'err'],
		off: ['ht.tk_tat', 'off'],
		chua_gan: ['ht.tk_chua_gan', 'off'],
	};

	// Brain select for an account, filled from the app's own brain picker (#graphSource) so the
	// saved key matches a brain that can be opened.
	function fillBrainSelect(selectEl, current) {
		if (!selectEl) return;
		var brains = listBrains();
		// A saved brain missing from the list (deleted or renamed) still appears selected, so saving
		// does not silently move the account.
		if (
			current &&
			!brains.some(function (entry) {
				return entry.v === current;
			})
		)
			brains.push({ v: current, ten: current });
		selectEl.innerHTML =
			'<option value="">' +
			esc(window.t('ht.brain_chua_gan')) +
			'</option>' +
			brains
				.map(function (entry) {
					return (
						'<option value="' +
						esc(entry.v) +
						'"' +
						(entry.v === current ? ' selected' : '') +
						'>' +
						esc(entry.ten) +
						'</option>'
					);
				})
				.join('');
	}

	// One card layout for every channel, varying only by kind: "bot" kinds have a bot and no
	// switch, "account" kinds have a recording switch and no bot.
	function accountCard(account) {
		var channel = channelOf(account.channel);
		var stateInfo = ACCOUNT_STATES[account.state] || ACCOUNT_STATES.off;
		var caps = account.nang_luc || {};
		var chipList = [];
		if (caps.nhom) chipList.push(ic('users') + ' ' + esc(window.t('ht.nl_nhom')));
		if (caps.gui_file) chipList.push(ic('paperclip') + ' ' + esc(window.t('ht.nl_file')));
		if (caps.tra_loi_tu_naota) chipList.push(ic('send') + ' ' + esc(window.t('ht.nl_tra_loi')));
		var handle = account.external_id ? (account.tien_to_ten || '') + account.external_id : '';
		// Show the brain only when it tells something: in "every brain" view, for unassigned
		// accounts, or when the bot lives in a different brain than the account.
		var openBrain = brain();
		var accBrain = account.brain || '';
		var botBrain = account.bot_brain || '';
		var brainTag = '';
		if (account.kind === 'bot') {
			if (!accBrain) brainTag = window.t('ht.tk_chua_brain');
			else if (botBrain && botBrain !== accBrain)
				brainTag = window.t('ht.tk_bot_brain_khac', { brain: brainLabel(botBrain) });
			else if (_allBrains || accBrain !== openBrain)
				brainTag = window.t('ht.o_brain', { brain: brainLabel(accBrain) });
		}
		// With a bot attached the card talks about the bot, even for an account kind.
		var botLine =
			account.kind === 'bot' || account.bot_id
				? account.bot_id
					? '<span>' +
						ic(account.bot_icon || 'headset') +
						' ' +
						esc(window.t('ht.tk_bot_truc')) +
						' <b>' +
						esc(account.bot_name) +
						'</b>' +
						(account.bot_enabled
							? ''
							: ' <span class="ht-warn">(' + esc(window.t('ht.bot_tat')) + ')</span>') +
						'</span>'
					: '<span class="ht-warn">' +
						ic('triangle-alert') +
						' ' +
						esc(window.t('ht.tk_chua_bot')) +
						'</span>'
				: '<span>' + ic('user-round') + ' ' + esc(window.t('ht.tk_cua_ban')) + '</span>';
		if (brainTag)
			botLine += '<span class="ht-nhe">' + ic('brain') + ' ' + esc(brainTag) + '</span>';
		var countLine =
			'<span>' +
			ic('messages-square') +
			' ' +
			esc(window.t('ht.n_hoi_thoai', { count: account.so_hoi_thoai || 0 })) +
			(account.chua_doc
				? ' · <b>' + esc(window.t('ht.n_chua_doc', { count: account.chua_doc })) + '</b>'
				: '') +
			'</span>';
		var lastSeen = account.lan_cuoi
			? '<span>' + esc(window.t('ht.doc_luc', { luc: timeLabel(account.lan_cuoi) })) + '</span>'
			: '';
		// Wrap the error in a span so CSS can let it wrap (MCP errors are often one long JSON token);
		// the full text stays in the title.
		var errorLine = account.loi
			? '<div class="ht-acc-loi" title="' +
				esc(account.loi) +
				'">' +
				ic('triangle-alert') +
				'<span>' +
				esc(String(account.loi).slice(0, 200)) +
				'</span></div>'
			: '';
		var switchHtml =
			account.kind === 'account'
				? '<label class="ht-switch"><input type="checkbox" class="ht-watch"' +
					(account.watch ? ' checked' : '') +
					'>' +
					'<span>' +
					esc(window.t('ht.ghi_hoi_thoai')) +
					'</span></label>'
				: '';
		var card = el(
			'<div class="ht-acc" data-id="' +
				esc(account.id) +
				'">' +
				'<div class="ht-acc-head">' +
				'<span class="ht-acc-logo" style="--kenh:' +
				esc(account.mau || 'var(--accent)') +
				'">' +
				channelLogo(account.channel, '22px') +
				'</span>' +
				'<span class="ht-acc-title"><strong>' +
				esc(account.label) +
				'</strong>' +
				'<small>' +
				esc(channel.nhan) +
				(handle ? ' · ' + esc(handle) : '') +
				'</small></span>' +
				'<span class="cb-dot ' +
				stateInfo[1] +
				'" title="' +
				esc(account.loi || window.t(stateInfo[0])) +
				'"></span>' +
				'<span class="cb-state">' +
				esc(window.t(stateInfo[0])) +
				'</span>' +
				'</div>' +
				'<div class="ht-acc-meta">' +
				botLine +
				'</div>' +
				'<div class="ht-acc-meta">' +
				countLine +
				lastSeen +
				'</div>' +
				(chipList.length
					? '<div class="ht-acc-nl">' +
						chipList
							.map(function (chip) {
								return '<span>' + chip + '</span>';
							})
							.join('') +
						'</div>'
					: '') +
				errorLine +
				'<div class="ht-acc-acts">' +
				switchHtml +
				// import old messages (personal Zalo keeps about two weeks); only on click, not fed to the bot, not unread
				(caps.nhap_lich_su && account.kind === 'account'
					? '<button type="button" class="s-btn-ghost ht-acc-nhap-cu">' +
						ic('history') +
						' ' +
						esc(window.t('ht.nhap_cu')) +
						'</button>'
					: '') +
				'<button type="button" class="s-btn-ghost ht-acc-inbox">' +
				ic('messages-square') +
				' ' +
				esc(window.t('ht.tab_inbox')) +
				'</button>' +
				(!account.bot_id
					? '<button type="button" class="s-btn-ghost ht-acc-tao-bot">' +
						ic('headset') +
						' ' +
						esc(window.t('ht.tk_tao_bot')) +
						'</button>'
					: '') +
				(account.sua_duoc
					? '<button type="button" class="s-btn-ghost ht-acc-sua">' +
						esc(window.t('common.edit')) +
						'</button>'
					: '') +
				(account.kind === 'bot'
					? '<button type="button" class="s-btn-ghost ht-acc-xoa">' +
						esc(window.t('common.delete')) +
						'</button>'
					: // account kinds (personal Zalo) are a connection on another page
						// point to the Connections page instead of a dead card
						'<button type="button" class="s-btn-ghost ht-acc-ket-noi">' +
						ic('plug') +
						' ' +
						esc(window.t('ht.mo_ket_noi')) +
						'</button>') +
				'</div>' +
				'</div>',
		);
		card.querySelector('.ht-acc-inbox').onclick = function () {
			_pendingOpen = { account_key: account.account_key };
			selectTab('inbox');
		};
		var makeBotBtn = card.querySelector('.ht-acc-tao-bot');
		if (makeBotBtn)
			makeBotBtn.onclick = function () {
				// Already on the Bot tab: just open the form with this account ticked, no tab rebuild.
				if (_tab !== 'bot') selectTab('bot');
				try {
					document.dispatchEvent(
						new CustomEvent('naota:chatbot-new', { detail: { account_id: account.id } }),
					);
				} catch (err) {}
			};
		var watchBox = card.querySelector('.ht-watch');
		if (watchBox)
			watchBox.onchange = async function () {
				watchBox.disabled = true;
				try {
					await api('/channels/accounts/' + encodeURIComponent(account.id) + '/watch', {
						method: 'POST',
						body: fd({ on: watchBox.checked ? '1' : '0', channel: account.channel }),
					});
				} catch (err) {
					alert(window.t('ht.loi_doi') + ' ' + err.message);
					watchBox.checked = !watchBox.checked;
				}
				watchBox.disabled = false;
				_accountsSig = '';
				loadAccounts(true);
			};
		var importBtn = card.querySelector('.ht-acc-nhap-cu');
		if (importBtn)
			importBtn.onclick = function () {
				importHistory(account, importBtn);
			};
		var editBtn = card.querySelector('.ht-acc-sua');
		if (editBtn)
			editBtn.onclick = function () {
				openEditAccount(account);
			};
		var connectBtn = card.querySelector('.ht-acc-ket-noi');
		if (connectBtn)
			connectBtn.onclick = function () {
				try {
					window.NaotaNav.go('mcp');
				} catch (err) {}
			};
		var deleteBtn = card.querySelector('.ht-acc-xoa');
		if (deleteBtn)
			deleteBtn.onclick = function () {
				deleteAccount(account);
			};
		return card;
	}

	// Delete a channel account; used by the card button and by the edit dialog.
	async function deleteAccount(account) {
		// An account still served by a bot is detached and deleted here in one confirmation. Sending
		// the owner to the bot form failed when that bot lived in another brain than the one open.
		var question = account.bot_id
			? window.t(account.bot_mot_tk ? 'ht.xoa_go_bot_cuoi' : 'ht.xoa_go_bot', {
					ten: account.label,
					bot: account.bot_name,
					brain: account.bot_brain || '?',
				})
			: window.t('ht.xn_xoa_tk', { ten: account.label });
		if (!confirm(question)) return;
		try {
			var resp = await api('/channels/accounts/' + encodeURIComponent(account.id) + '/delete', {
				method: 'POST',
				body: fd({ go_khoi_bot: account.bot_id ? '1' : '' }),
			});
			// The server turns off a bot that lost its last account; say so, it happens off screen.
			if (resp && resp.bot_tat) alert(window.t('ht.da_tat_bot', { bot: resp.bot_tat }));
		} catch (err) {
			alert(window.t('ht.loi_doi') + ' ' + err.message);
		}
		_accountsSig = '';
		loadAccounts(true);
		// Reload the tab so the bot card drops the deleted account chip.
		if (_tab === 'bot' || _tab === 'kenh') drawTab();
	}

	// Add an account: step 1 picks the channel type (all of them, so the owner sees where each
	// connects), step 2 takes the token, checks it and names it. This is the only place that
	// connects an account; chatbots.js reuses it through NaotaConversations.themTaiKhoan.
	// options.onXong(account) runs after creation; without it the tab just reloads.
	// Declared forms (a module's TOKEN_FORM, served as k.token_form) draw fields from data and post
	// them as one JSON token. Option lists only come from /ext/ routes; dependent selects POST
	// their inputs as a form body so keys never land in a URL. existing set means edit: an
	// untouched form sends no token. coveredNets maps networks already served by a core channel;
	// picking one needs an explicit acknowledgement.
	function drawTokenForm(mount, spec, existing, onInput, coveredNets) {
		var touched = false,
			loadGen = {},
			formCtl = {};
		coveredNets = coveredNets || {};
		mount._tokenForm = formCtl;
		var meta = (existing && existing.meta) || {};
		function savedValue(field) {
			if (!existing || !field.initial) return '';
			if (field.initial === 'external_id') return existing.external_id || '';
			var stored = meta[field.initial.slice(5)];
			return stored == null ? '' : String(stored);
		}
		mount.innerHTML = spec.fields
			.map(function (field) {
				var inputId = 'htF_' + field.key;
				var optionHtml =
					'<div class="ht-ftk" data-k="' +
					esc(field.key) +
					'"><label for="' +
					inputId +
					'">' +
					esc(field.label) +
					(field.hint ? ' ' + infoBtn() : '') +
					'</label>' +
					(field.hint ? infoBody(esc(field.hint)) : '');
				if (field.type === 'select') {
					optionHtml +=
						'<div class="cb-row"><select id="' +
						inputId +
						'"></select>' +
						(field.options.from.length
							? '<button type="button" class="s-btn-ghost" data-load="' +
								esc(field.key) +
								'">' +
								esc(field.options.button || window.t('ht.form_load')) +
								'</button>'
							: '') +
						// Accounts from the Connections page (QR login, saved key): link there so one is added once and reused.
						(field.options.open_connections
							? '<button type="button" class="s-btn-ghost" data-conn="' +
								esc(field.key) +
								'">' +
								ic('plug') +
								' ' +
								esc(window.t('ht.mo_ket_noi')) +
								'</button>'
							: '') +
						'</div>' +
						'<div class="cb-hint" data-st="' +
						esc(field.key) +
						'" role="status"></div>' +
						(field.options.network
							? '<div class="ht-dup" data-dup="' + esc(field.key) + '" role="alert" hidden></div>'
							: '');
				} else {
					var inputHtml =
						'<input id="' +
						inputId +
						'" ' +
						(field.type === 'password' ? SECRET : 'type="text" autocomplete="off"') +
						' value="' +
						esc(savedValue(field)) +
						'">';
					// generate: a secret we create, for the owner to paste at the provider.
					optionHtml += field.generate
						? '<div class="cb-row">' +
							inputHtml +
							'<button type="button" class="s-btn-ghost" data-gen="' +
							esc(field.key) +
							'">' +
							esc(window.t('ht.form_generate')) +
							'</button>' +
							'<button type="button" class="s-btn-ghost" data-copy="' +
							esc(field.key) +
							'">' +
							esc(window.t('ht.form_copy')) +
							'</button>' +
							'</div><div class="cb-hint" data-st="' +
							esc(field.key) +
							'" role="status"></div>'
						: inputHtml;
				}
				return optionHtml + '</div>';
			})
			.join('');
		function fieldEl(key) {
			return mount.querySelector('#htF_' + key);
		}
		function fieldValue(key) {
			var el = fieldEl(key);
			return el ? String(el.value || '').trim() : '';
		}
		function specOf(key) {
			return spec.fields.filter(function (field) {
				return field.key === key;
			})[0];
		}
		function setStatus(key, message) {
			var slot = mount.querySelector('[data-st="' + key + '"]');
			if (slot) slot.textContent = message || '';
		}
		function syncHidden() {
			spec.fields.forEach(function (field) {
				if (!field.hidden_when) return;
				var wrap = mount.querySelector('.ht-ftk[data-k="' + field.key + '"]');
				var hidden = !!fieldValue(field.hidden_when);
				if (wrap) wrap.hidden = hidden;
				if (hidden && fieldEl(field.key)) fieldEl(field.key).value = '';
			});
		}
		function placeholderOption(field) {
			return (
				'<option value="">' + esc(field.options.empty || window.t('ht.form_choose')) + '</option>'
			);
		}
		function formatLabel(template, entry) {
			return String(template).replace(/\{([a-z0-9_]+)\}/g, function (whole, name) {
				return entry[name] == null ? '' : String(entry[name]);
			});
		}
		function pickedItem(field) {
			var selectEl = fieldEl(field.key),
				chosen = selectEl && selectEl.options[selectEl.selectedIndex];
			return chosen && chosen.dataset.i != null && selectEl._items
				? selectEl._items[Number(chosen.dataset.i)]
				: null;
		}
		function netOf(field, entry) {
			return field.options.network && entry && entry[field.options.network] != null
				? String(entry[field.options.network]).toLowerCase()
				: '';
		}
		// Duplicate warning for a select whose pick sits on a covered network; an unchanged saved
		// pick is not asked again.
		function paintDuplicate(field) {
			var dupEl = mount.querySelector('[data-dup="' + field.key + '"]');
			if (!dupEl) return;
			var network = netOf(field, pickedItem(field));
			var unchanged =
				existing &&
				fieldEl(field.key)._restored &&
				fieldValue(field.key) === fieldEl(field.key)._restored;
			if (!network || !coveredNets[network] || unchanged) {
				dupEl.hidden = true;
				dupEl.innerHTML = '';
				dupEl._net = '';
				return;
			}
			if (dupEl._net === network) return;
			dupEl._net = network;
			var netName = network.charAt(0).toUpperCase() + network.slice(1);
			dupEl.innerHTML =
				'<div class="ht-dup-title">' +
				esc(window.t('ht.dup_title', { network: netName, channel: coveredNets[network] })) +
				'</div><div>' +
				esc(window.t('ht.dup_body')) +
				'</div>' +
				'<label class="ht-dup-ack"><input type="checkbox" data-ack="' +
				esc(field.key) +
				'"> ' +
				esc(window.t('ht.dup_ack', { network: netName })) +
				'</label>';
			dupEl.hidden = false;
		}
		async function fetchOptions(field, auto) {
			var runId = (loadGen[field.key] = (loadGen[field.key] || 0) + 1);
			var selectEl = fieldEl(field.key),
				optSpec = field.options;
			var payload = {},
				hasInput = false;
			optSpec.from.forEach(function (key) {
				var value = fieldValue(key);
				if (value) {
					payload[key] = value;
					hasInput = true;
				}
			});
			if (optSpec.from.length && !hasInput) {
				selectEl.innerHTML = placeholderOption(field);
				setStatus(field.key, '');
				return;
			}
			setStatus(field.key, window.t('ht.form_loading'));
			try {
				var resp = optSpec.from.length
					? await api(optSpec.url, { method: 'POST', body: fd(payload) })
					: await api(optSpec.url);
				if (runId !== loadGen[field.key] || mount._tokenForm !== formCtl) return;
				var entries = Array.isArray(resp[optSpec.list]) ? resp[optSpec.list] : [];
				selectEl._items = entries;
				selectEl.innerHTML =
					placeholderOption(field) +
					entries
						.map(function (entry, idx) {
							var network = netOf(field, entry);
							return (
								'<option value="' +
								esc(entry[optSpec.value]) +
								'" data-i="' +
								idx +
								'">' +
								esc(formatLabel(optSpec.label, entry)) +
								(network && coveredNets[network]
									? ' · ' + esc(window.t('ht.dup_option', { channel: coveredNets[network] }))
									: '') +
								'</option>'
							);
						})
						.join('');
				setStatus(field.key, entries.length ? '' : window.t('ht.form_empty'));
				// Edit form: preselect the saved value once if the list still has it.
				var stored = savedValue(field);
				if (
					stored &&
					!selectEl._restored &&
					entries.some(function (entry) {
						return String(entry[optSpec.value]) === stored;
					})
				) {
					selectEl._restored = stored;
					selectEl.value = stored;
					selectEl.selectedIndex = Array.prototype.map
						.call(selectEl.options, function (option) {
							return option.value;
						})
						.indexOf(stored);
					syncHidden();
					onFieldChange(field.key);
					// Auto pick a single result on an Add form when the owner has not typed yet, or always after
					// pressing the list's own button. A self loading list never auto picks once typing started,
					// or a pasted key could be hidden by hidden_when.
				} else if (
					optSpec.auto_single &&
					entries.length === 1 &&
					!existing &&
					(!auto || !touched) &&
					!coveredNets[netOf(field, entries[0])]
				) {
					selectEl.value = String(entries[0][optSpec.value]);
					applyPick(field);
				}
				paintDuplicate(field);
			} catch (err) {
				if (runId === loadGen[field.key] && mount._tokenForm === formCtl)
					setStatus(field.key, err.message);
			}
			if (!auto) touched = true;
		}
		function applyPick(field) {
			var entry = pickedItem(field);
			if (entry)
				Object.keys(field.options.fill).forEach(function (key) {
					var el = fieldEl(key);
					if (el && entry[field.options.fill[key]] != null)
						el.value = String(entry[field.options.fill[key]]);
				});
			paintDuplicate(field);
			syncHidden();
			onFieldChange(field.key);
		}
		// A select changed: reload the selects that depend on it (typed fields reload by button).
		function onFieldChange(key) {
			var source = specOf(key);
			spec.fields.forEach(function (field) {
				if (field.type !== 'select' || field.options.from.indexOf(key) < 0) return;
				if (source && source.type === 'select') fetchOptions(field, true);
				else {
					loadGen[field.key] = (loadGen[field.key] || 0) + 1;
					fieldEl(field.key).innerHTML = placeholderOption(field);
					paintDuplicate(field);
				}
			});
			if (onInput) {
				try {
					onInput(key);
				} catch (err) {}
			}
		}
		spec.fields.forEach(function (field) {
			var el = fieldEl(field.key);
			if (field.type === 'select') {
				el.innerHTML = placeholderOption(field);
				el.onchange = function () {
					touched = true;
					applyPick(field);
				};
				var loadBtn = mount.querySelector('[data-load="' + field.key + '"]');
				if (loadBtn)
					loadBtn.onclick = function () {
						fetchOptions(field, false);
					};
				var connBtn = mount.querySelector('[data-conn="' + field.key + '"]');
				if (connBtn)
					connBtn.onclick = function () {
						var dialog = mount.closest('.ht-modal');
						if (dialog && dialog.parentNode) dialog.parentNode.removeChild(dialog);
						try {
							window.NaotaNav.go('mcp');
						} catch (err) {}
					};
				if (!field.options.from.length) fetchOptions(field, true);
			} else {
				el.oninput = function () {
					touched = true;
					syncHidden();
					onFieldChange(field.key);
				};
				var genBtn = field.generate && mount.querySelector('[data-gen="' + field.key + '"]');
				if (genBtn)
					genBtn.onclick = function () {
						var bytes = new Uint8Array(32);
						(window.crypto || globalThis.crypto).getRandomValues(bytes);
						el.value = Array.prototype.map
							.call(bytes, function (byte) {
								return ('0' + byte.toString(16)).slice(-2);
							})
							.join('');
						el.dataset.secret = 'shown'; // visible so the owner can copy it to the provider
						setStatus(field.key, window.t('ht.form_generated'));
						el.oninput();
					};
				var copyBtn = field.generate && mount.querySelector('[data-copy="' + field.key + '"]');
				if (copyBtn)
					copyBtn.onclick = async function () {
						if (!el.value) {
							setStatus(field.key, window.t('ht.form_nothing_to_copy'));
							return;
						}
						try {
							await navigator.clipboard.writeText(el.value);
							setStatus(field.key, window.t('ht.form_copied'));
						} catch (err) {
							el.dataset.secret = 'shown';
							if (el.select) el.select();
							setStatus(field.key, window.t('ht.form_copy_by_hand'));
						}
					};
			}
		});
		syncHidden();
		formCtl.value = fieldValue;
		// Network acknowledged on the duplicate warning ("" when none). Throws while unticked.
		formCtl.ackedNetwork = function () {
			var warning = '';
			spec.fields.forEach(function (field) {
				var dupEl = mount.querySelector('[data-dup="' + field.key + '"]');
				if (!dupEl || dupEl.hidden || !dupEl._net) return;
				var ackBox = dupEl.querySelector('[data-ack="' + field.key + '"]');
				if (!ackBox || !ackBox.checked) throw new Error(window.t('ht.dup_need_ack'));
				warning = dupEl._net;
			});
			return warning;
		};
		// Token to post: "" for an untouched edit, else JSON of the fields. Throws on a missing field.
		formCtl.token = function () {
			if (existing && !touched) return '';
			var values = {},
				absent = [];
			spec.fields.forEach(function (field) {
				var value = fieldValue(field.key);
				var required =
					field.required || (field.required_unless && !fieldValue(field.required_unless));
				var wrap = mount.querySelector('.ht-ftk[data-k="' + field.key + '"]');
				if (required && !value && !(wrap && wrap.hidden)) absent.push(field.label);
				if (field.send && value) values[field.key] = value;
			});
			if (absent.length)
				throw new Error(window.t('ht.form_missing', { fields: absent.join(', ') }));
			formCtl.ackedNetwork();
			return JSON.stringify(values);
		};
		return formCtl;
	}

	// {network: label of the core channel that serves it}
	function coveredNetworks() {
		var map = {};
		_channels.forEach(function (channel) {
			if (channel.pack) return;
			(channel.networks || []).forEach(function (net) {
				if (!map[net]) map[net] = channel.nhan || channel.id;
			});
		});
		return map;
	}

	// Query string for webhook info of a declared form (webhook_params: param -> field).
	function webhookParams(channel, form) {
		var params = (channel.token_form && channel.token_form.webhook_params) || {};
		return Object.keys(params)
			.map(function (param) {
				var value = form ? form.value(params[param]) : '';
				return value ? '&' + encodeURIComponent(param) + '=' + encodeURIComponent(value) : '';
			})
			.join('');
	}

	async function openAddAccount(options) {
		options = options || {};
		// From the Chatbot tab the channel catalogue may not be loaded yet; load it first.
		if (!_channels.length) {
			try {
				await loadAccounts();
			} catch (err) {}
		}
		var botChannels = _channels.filter(function (channel) {
			return channel.kind === 'bot';
		});
		var otherChannels = _channels.filter(function (channel) {
			return channel.kind !== 'bot';
		});
		var picked = botChannels.length ? botChannels[0].id : '';
		var username = '',
			extra = {},
			formApi = null,
			notice = null;
		var dialog = el(
			'<div class="ht-modal"><div class="ht-form">' +
				'<h3>' +
				esc(window.t('ht.them_tk')) +
				'</h3>' +
				'<label>' +
				esc(window.t('ht.lb_loai_kenh')) +
				'</label>' +
				'<div class="cb-kenh">' +
				botChannels
					.map(function (channel) {
						return (
							'<button class="cb-kenh-o' +
							(channel.id === picked ? ' on' : '') +
							'" data-k="' +
							esc(channel.id) +
							'" type="button">' +
							'<span class="cb-kenh-logo">' +
							(Icons.kenh ? Icons.kenh(channel.logo, { size: '26px' }) : '') +
							'</span>' +
							'<b>' +
							esc(channel.nhan) +
							'</b><small>' +
							esc(channel.tom_tat || '') +
							'</small></button>'
						);
					})
					.join('') +
				'</div>' +
				(otherChannels.length
					? '<div class="ht-kenh-khac">' +
						otherChannels
							.map(function (channel) {
								return (
									'<div class="ht-src"><span class="ht-src-ic">' +
									(Icons.kenh ? Icons.kenh(channel.logo, { size: '18px' }) : '') +
									'</span>' +
									'<span class="ht-src-text"><strong>' +
									esc(channel.nhan) +
									'</strong><small>' +
									esc(channel.tom_tat || '') +
									' ' +
									esc(
										channel.kind === 'account'
											? window.t('ht.kenh_noi_o_ket_noi')
											: window.t('ht.kenh_sap_co'),
									) +
									'</small></span>' +
									(channel.kind === 'account'
										? '<button type="button" class="s-btn-ghost ht-di-ket-noi">' +
											esc(window.t('ht.mo_ket_noi')) +
											'</button>'
										: '') +
									'</div>'
								);
							})
							.join('') +
						'</div>'
					: '') +
				'<div class="cb-hint ht-card-hint" id="htCardHint" hidden></div>' +
				'<div id="htTokenPart">' +
				'<label id="htTokenLabel"></label>' +
				'<div id="htFormTK" hidden></div>' +
				'<div class="cb-row" id="htTokenRow"><input id="htToken" ' +
				SECRET +
				' placeholder="' +
				esc(window.t('cb.ph_token')) +
				'">' +
				'<button class="s-btn-ghost" id="htCheck" type="button">' +
				esc(window.t('cb.kiem_tra')) +
				'</button></div>' +
				'<div class="cb-hint" id="htTokenNote"></div>' +
				'<div class="cb-hint ht-webhook" id="htWebhook" hidden></div>' +
				'<label>' +
				esc(window.t('ht.lb_nhan_tk')) +
				'</label>' +
				'<input id="htLabel" placeholder="' +
				esc(window.t('ht.ph_nhan_tk')) +
				'">' +
				'</div>' +
				'<div class="ht-form-acts">' +
				'<button class="s-btn-ghost ht-close" type="button">' +
				esc(window.t('common.cancel')) +
				'</button>' +
				'<button class="s-btn ht-save" type="button">' +
				esc(window.t('common.save')) +
				'</button>' +
				'</div></div></div>',
		);
		document.body.appendChild(dialog);
		var close = function () {
			if (dialog.parentNode) dialog.parentNode.removeChild(dialog);
		};
		dialog.onmousedown = function (evt) {
			if (evt.target === dialog) close();
		};
		dialog.querySelector('.ht-close').onclick = close;
		dialog.querySelectorAll('.ht-di-ket-noi').forEach(function (btn) {
			btn.onclick = function () {
				close();
				try {
					window.NaotaNav.go('mcp');
				} catch (err) {}
			};
		});
		// Vietnamese UI links to docs/, other languages to docs/en/.
		function guideLink(channel) {
			var guide = (channel && channel.huong_dan) || {};
			var isVi = window.NaotaI18n && window.NaotaI18n.lang() === 'vi';
			var link = isVi ? guide.vi || guide.en : guide.en || guide.vi;
			if (!link) return '';
			return (
				'https://github.com/vuongtex/naota/blob/main/docs/' + (isVi && guide.vi ? '' : 'en/') + link
			);
		}
		function applyChannel(channelId) {
			picked = channelId;
			username = '';
			extra = {};
			var channel = channelOf(channelId);
			var labelEl = dialog.querySelector('#htTokenLabel');
			labelEl.textContent = 'Token ' + channel.nhan;
			// Guide link on the label (the hint below is replaced by the Check result).
			var guide = guideLink(channel);
			if (guide)
				labelEl.insertAdjacentHTML(
					'beforeend',
					' · <a class="ht-guide" href="' +
						esc(guide) +
						'" target="_blank" rel="noopener">' +
						esc(window.t('ht.huong_dan')) +
						' ↗</a>',
				);
			// Internal API: the key is generated on save, nothing to paste.
			dialog.querySelector('#htTokenRow').hidden =
				!!channel.khoa_tu_sinh || !!(channel.token_form && channel.token_form.fields);
			// Declared form replaces the token input; the hint stays.
			var formHost = dialog.querySelector('#htFormTK');
			formHost.hidden = !(channel.token_form && channel.token_form.fields);
			formApi = formHost.hidden
				? null
				: drawTokenForm(
						formHost,
						channel.token_form,
						null,
						function (fieldKey) {
							var params = channel.token_form.webhook_params || {};
							if (
								Object.keys(params).some(function (param) {
									return params[param] === fieldKey;
								})
							)
								showWebhook(channel);
						},
						coveredNetworks(),
					);
			if (!formApi) formHost.innerHTML = '';
			if (channel.khoa_tu_sinh) labelEl.textContent = window.t('ht.khoa_lb');
			dialog.querySelector('#htLabel').placeholder = window.t(
				channel.khoa_tu_sinh ? 'ht.ph_nhan_api' : 'ht.ph_nhan_tk',
			);
			var tokenHint =
				(channel.lay_token || '') + (channel.khoa_tu_sinh ? '' : ' ' + window.t('cb.token_rieng'));
			// Declared forms have no Check result, so the how-to moves behind an (i) on the label.
			if (notice && notice.parentNode) notice.parentNode.removeChild(notice);
			notice = null;
			if (formApi && tokenHint.trim()) {
				labelEl.insertAdjacentHTML('beforeend', ' ' + infoBtn());
				labelEl.insertAdjacentHTML('afterend', infoBody(esc(tokenHint.trim())));
				notice = labelEl.nextElementSibling;
			}
			dialog.querySelector('#htTokenNote').textContent = formApi ? '' : tokenHint;
			// Channels with their own Connections card (Messenger) stop here and link to it, so a Page is
			// never connected twice; that card keeps the token fallback.
			var hintEl = dialog.querySelector('#htCardHint');
			hintEl.hidden = !channel.the_ket_noi;
			hintEl.innerHTML = channel.the_ket_noi
				? esc(window.t('ht.the_ket_noi', { kenh: channel.nhan })) +
					' <button type="button" class="s-btn ht-mo-the">' +
					esc(window.t('ht.mo_the', { kenh: channel.nhan })) +
					'</button>'
				: '';
			dialog.querySelector('#htTokenPart').hidden = !!channel.the_ket_noi;
			dialog.querySelector('.ht-save').hidden = !!channel.the_ket_noi;
			var openBtn = hintEl.querySelector('.ht-mo-the');
			if (openBtn)
				openBtn.onclick = function () {
					close();
					try {
						window.NaotaNav.go('mcp');
					} catch (err) {}
					// messenger-connect.js arrives with the lazy "packs" group.
					setTimeout(function () {
						var showForm = function () {
							try {
								if (!window.NaotaMessenger) return;
								if (channel.id === 'threads') window.NaotaMessenger.openThreadsForm();
								else window.NaotaMessenger.openForm(null);
							} catch (err) {}
						};
						try {
							if (window.NaotaNapCham) window.NaotaNapCham.goi('packs', showForm);
							else showForm();
						} catch (err) {}
					}, 400);
				};
			dialog.querySelectorAll('.cb-kenh-o').forEach(function (option) {
				option.classList.toggle('on', option.dataset.k === channelId);
			});
			showWebhook(channel);
		}
		// Webhook channels: show the URL and verify token to paste at the provider; the server knows
		// the real public address behind a proxy.
		async function showWebhook(channel) {
			var slot = dialog.querySelector('#htWebhook');
			if (!slot) return;
			slot.hidden = true;
			slot.innerHTML = '';
			// Channels with their own card show the webhook there.
			if (!channel.webhook || channel.the_ket_noi) return;
			try {
				var resp = await api(
					'/channels/webhook-info?channel=' +
						encodeURIComponent(channel.id) +
						'&config_only=1' +
						webhookParams(channel, formApi),
				);
				if (picked !== channel.id) return;
				slot.innerHTML =
					'<b>' +
					esc(window.t('ht.wh_url')) +
					'</b> <code>' +
					esc(resp.webhook_url || '') +
					'</code>' +
					(resp.verify_token
						? '<br><b>' +
							esc(window.t('ht.wh_token')) +
							'</b> <code>' +
							esc(resp.verify_token) +
							'</code>'
						: '') +
					// Extra lines from the channel's webhook_info hook.
					(Array.isArray(resp.extra)
						? resp.extra
								.map(function (entry) {
									return (
										'<br><b>' +
										esc(entry && entry.label) +
										'</b> <code>' +
										esc(entry && entry.value) +
										'</code>'
									);
								})
								.join('')
						: '') +
					(resp.https
						? ''
						: '<br><span class="cb-warn">' +
							esc(window.t(resp.site_verify ? 'ht.zo_can_https' : 'ht.wh_can_https')) +
							'</span>') +
					// Server worded warning for channels whose rule is not plain HTTPS.
					(resp.warning ? '<br><span class="cb-warn">' + esc(resp.warning) + '</span>' : '') +
					(resp.site_verify ? siteCodesHtml(resp.site_codes || []) : '') +
					(resp.oauth_redirect ? oauthHtml(resp.oauth_redirect) : '');
				slot.hidden = false;
				if (resp.site_verify) wireSiteCodes(slot);
				if (resp.oauth_redirect) wireOauth(slot);
			} catch (err) {
				slot.innerHTML = '<span class="cb-warn">' + esc(err.message) + '</span>';
				slot.hidden = false;
			}
		}
		// Zalo OA checks the domain via /zalo_verifier<code>.html before accepting the webhook, which
		// happens before the account exists, so the code is saved separately.
		function siteCodesHtml(list) {
			return (
				'<div class="ht-zo-site"><b>' +
				esc(window.t('ht.zo_site_lb')) +
				'</b>' +
				'<div class="cb-row"><input id="htZoSite" placeholder="' +
				esc(window.t('ht.zo_site_ph')) +
				'">' +
				'<button class="s-btn-ghost" id="htZoSiteLuu" type="button">' +
				esc(window.t('ht.zo_site_luu')) +
				'</button></div>' +
				'<div id="htZoSiteNote">' +
				(list.length
					? esc(window.t('ht.zo_site_da', { file: '/zalo_verifier' + list[0] + '.html' }))
					: '') +
				'</div></div>'
			);
		}
		function wireSiteCodes(slot) {
			var saveBtn = slot.querySelector('#htZoSiteLuu');
			if (!saveBtn) return;
			saveBtn.onclick = async function () {
				var noteEl = slot.querySelector('#htZoSiteNote');
				var code = slot.querySelector('#htZoSite').value.trim();
				if (!code) return;
				try {
					var resp = await api('/zalo-oa/site-verification', {
						method: 'POST',
						headers: { 'Content-Type': 'application/json' },
						body: JSON.stringify({ code: code }),
					});
					noteEl.textContent = window.t('ht.zo_site_da', { file: resp.file || '' });
				} catch (err) {
					noteEl.innerHTML = '<span class="cb-warn">' + esc(err.message) + '</span>';
				}
			};
		}
		// Zalo OA: OAuth v4 + PKCE grant instead of pasting a refresh token; the token field holds the
		// app keys and the account saves itself on return.
		function oauthHtml(redirect) {
			return (
				'<div class="ht-zo-oauth"><b>' +
				esc(window.t('ht.zo_oauth_cb')) +
				'</b> <code>' +
				esc(redirect) +
				'</code>' +
				'<div><button class="s-btn" id="htZoOauth" type="button">' +
				esc(window.t('ht.zo_oauth_nut')) +
				'</button> ' +
				infoBtn() +
				'</div>' +
				infoBody(esc(window.t('ht.zo_oauth_hd'))) +
				'<div id="htZoOauthNote"></div></div>'
			);
		}
		function wireOauth(slot) {
			var oauthBtn = slot.querySelector('#htZoOauth');
			if (!oauthBtn) return;
			oauthBtn.onclick = function () {
				var noteEl = slot.querySelector('#htZoOauthNote');
				var token = dialog.querySelector('#htToken').value.trim();
				if (!token) {
					noteEl.textContent = window.t('ht.zo_oauth_can_khoa');
					return;
				}
				grantZaloAccess({
					credentials: token,
					brain: brain(),
					label: dialog.querySelector('#htLabel').value.trim(),
					note: noteEl,
					btn: oauthBtn,
					onDone: function (fields) {
						close();
						_accountsSig = '';
						loadAccounts(true);
						if (options.onXong) {
							try {
								options.onXong(fields.account || null);
							} catch (err) {}
						}
					},
				});
			};
		}
		dialog.querySelectorAll('.cb-kenh-o').forEach(function (option) {
			option.onclick = function () {
				applyChannel(option.dataset.k);
			};
		});
		if (picked) applyChannel(picked);
		else dialog.querySelector('#htTokenLabel').textContent = window.t('ht.khong_kenh_token');
		dialog.querySelector('#htCheck').onclick = async function () {
			var token = dialog.querySelector('#htToken').value.trim();
			var noteEl = dialog.querySelector('#htTokenNote');
			var channel = channelOf(picked);
			if (!token) {
				noteEl.textContent = window.t('cb.dan_token');
				return;
			}
			noteEl.textContent = window.t('cb.dang_hoi', { kenh: channel.nhan });
			try {
				var resp = await api('/channels/verify-token', {
					method: 'POST',
					body: fd({ channel: picked, token: token }),
				});
				username = resp.username || '';
				extra = { vao_duoc_nhom: resp.vao_duoc_nhom, account_type: resp.account_type || '' };
				noteEl.innerHTML =
					ic('check', { cls: 'ic-ok' }) +
					' ' +
					esc(window.t('cb.dung_bot')) +
					' <b>' +
					esc((channel.tien_to_ten || '') + username) +
					'</b> (' +
					esc(resp.bot_name || '') +
					')' +
					// Group opt out applies only to a basic Zalo Bot; other channels have no groups.
					(resp.vao_duoc_nhom === false && picked === 'zalo'
						? '<br><span class="cb-warn">' +
							esc(
								window.t('cb.zalo_khong_nhom', {
									goi: resp.account_type || window.t('cb.goi_co_ban'),
								}),
							) +
							'</span>'
						: '');
				var labelEl = dialog.querySelector('#htLabel');
				if (labelEl && !labelEl.value.trim()) labelEl.value = resp.bot_name || username;
			} catch (err) {
				noteEl.innerHTML = '<span class="cb-warn">' + esc(err.message) + '</span>';
			}
		};
		dialog.querySelector('.ht-save').onclick = async function () {
			var token,
				ackFlag = '';
			try {
				token = formApi ? formApi.token() : dialog.querySelector('#htToken').value.trim();
				if (formApi) ackFlag = formApi.ackedNetwork();
			} catch (err) {
				return alert(err.message);
			}
			var channel = channelOf(picked);
			if (!picked) return alert(window.t('ht.khong_kenh_token'));
			if (!token && !channel.khoa_tu_sinh)
				return alert(
					window.t('cb.dan_token_kenh', { kenh: channel.nhan }) +
						'\n\n' +
						(channel.lay_token || ''),
				);
			var created = null,
				secret = '';
			try {
				var resp = await api('/channels/accounts', {
					method: 'POST',
					body: fd({
						channel: picked,
						token: token,
						label: dialog.querySelector('#htLabel').value.trim(),
						bot_username: username,
						// New accounts belong to the brain they were added from, or they would float across brains.
						brain: brain(),
						dup_ack: ackFlag,
					}),
				});
				created = resp.account || (resp.id ? { id: resp.id, channel: picked } : null);
				secret = resp.secret || '';
			} catch (err) {
				return alert(window.t('ht.loi_doi') + ' ' + err.message);
			}
			close();
			_accountsSig = '';
			loadAccounts(true);
			if (secret) showSecretKey(secret);
			if (options.onXong) {
				try {
					options.onXong(created);
				} catch (err) {}
			}
		};
	}

	// Zalo OA grant: open the tab first (popups after an await are blocked), point it at Zalo
	// once the server holds the keys, poll until Zalo redirects back, then save.
	// ctx: credentials, accountId, brain, label, note, btn, onDone.
	async function grantZaloAccess(ctx) {
		var noteEl = ctx.note,
			button = ctx.btn;
		function showWarn(message) {
			noteEl.innerHTML = '<span class="cb-warn">' + esc(message) + '</span>';
			button.disabled = false;
		}
		var popup = null;
		try {
			popup = window.open('about:blank', '_blank');
		} catch (err) {
			popup = null;
		}
		button.disabled = true;
		noteEl.textContent = window.t('ht.zo_oauth_dang');
		var init = { method: 'POST', headers: { 'Content-Type': 'application/json' } };
		var resp;
		try {
			resp = await api(
				'/zalo-oa/oauth/start',
				Object.assign(
					{
						body: JSON.stringify({
							credentials: ctx.credentials || '',
							account_id: ctx.accountId || '',
							brain: ctx.brain || '',
							label: ctx.label || '',
						}),
					},
					init,
				),
			);
		} catch (err) {
			if (popup) {
				try {
					popup.close();
				} catch (ignored) {}
			}
			return showWarn(err.message);
		}
		if (popup) {
			try {
				popup.location.href = resp.url;
			} catch (err) {
				popup = null;
			}
		}
		noteEl.innerHTML =
			esc(window.t('ht.zo_oauth_cho')) +
			(popup
				? ''
				: ' <a href="' +
					esc(resp.url) +
					'" target="_blank" rel="noopener">' +
					esc(window.t('ht.zo_oauth_mo')) +
					' ↗</a>');
		var deadline = Date.now() + 15 * 60 * 1000;
		while (Date.now() < deadline && noteEl.isConnected) {
			await new Promise(function (resolve) {
				setTimeout(resolve, 2000);
			});
			var status;
			try {
				status = await api('/zalo-oa/oauth/result?state=' + encodeURIComponent(resp.state));
			} catch (err) {
				return showWarn(err.message);
			}
			if (status.status === 'pending') continue;
			if (status.status !== 'ready') return showWarn(status.error || window.t('ht.zo_oauth_het'));
			noteEl.textContent = window.t('ht.zo_oauth_luu', {
				oa: status.oa_name || status.oa_id || '',
			});
			var fallback;
			try {
				fallback = await api(
					'/zalo-oa/oauth/finish',
					Object.assign({ body: JSON.stringify({ state: resp.state }) }, init),
				);
			} catch (err) {
				return showWarn(err.message);
			}
			button.disabled = false;
			if (ctx.onDone) ctx.onDone(fallback);
			return;
		}
		button.disabled = false;
		if (noteEl.isConnected) noteEl.textContent = window.t('ht.zo_oauth_het');
	}

	// Generated key shown once; NAOSO stores only its hash.
	function showSecretKey(secret) {
		var dialog = el(
			'<div class="ht-modal"><div class="ht-form">' +
				'<h3>' +
				esc(window.t('ht.khoa_moi')) +
				'</h3>' +
				'<div class="cb-row"><input id="htKhoa" readonly value="' +
				esc(secret) +
				'">' +
				'<button class="s-btn-ghost" id="htKhoaCopy" type="button">' +
				esc(window.t('ht.khoa_chep')) +
				'</button></div>' +
				'<div class="cb-hint cb-warn">' +
				esc(window.t('ht.khoa_mot_lan')) +
				'</div>' +
				'<div class="ht-form-acts"><button class="s-btn ht-close" type="button">' +
				esc(window.t('ht.khoa_da_luu')) +
				'</button></div>' +
				'</div></div>',
		);
		document.body.appendChild(dialog);
		dialog.querySelector('.ht-close').onclick = function () {
			if (dialog.parentNode) dialog.parentNode.removeChild(dialog);
		};
		dialog.querySelector('#htKhoaCopy').onclick = async function () {
			var copied = await copyText(secret);
			this.textContent = window.t(copied ? 'ht.khoa_da_chep' : 'ht.khoa_chep_tay');
			if (!copied) dialog.querySelector('#htKhoa').select();
		};
	}

	// Numeric per account settings (account_settings_spec) on the edit form.
	function accountOptionsHtml(channel, meta) {
		return (channel.cai_dat_tk || [])
			.map(function (field) {
				var value = meta[field.key] != null ? meta[field.key] : field.default;
				return (
					'<label>' +
					esc(field.nhan) +
					'</label><input class="ht-cai-dat" type="number" inputmode="numeric" data-k="' +
					esc(field.key) +
					'" min="' +
					esc(field.min) +
					'" max="' +
					esc(field.max) +
					'" value="' +
					esc(value) +
					'">'
				);
			})
			.join('');
	}

	function openEditAccount(account) {
		var channel = channelOf(account.channel);
		var username = '';
		var autoKey = !!channel.khoa_tu_sinh;
		var meta = account.meta || {};
		var formBased = !!(channel.token_form && channel.token_form.fields);
		// Generated key channels: key prefix, Rotate and limits instead of a token field. Declared
		// forms render here prefilled from the saved account.
		var keyHtml = formBased
			? '<div id="htFormTK"></div>' + accountOptionsHtml(channel, meta)
			: autoKey
				? '<label>' +
					esc(window.t('ht.khoa_lb')) +
					'</label>' +
					'<div class="cb-row"><code id="htKhoaDau">' +
					esc((meta.key_prefix || '') + '…') +
					'</code>' +
					'<button class="s-btn-ghost" id="htXoayKhoa" type="button">' +
					esc(window.t('ht.khoa_xoay')) +
					'</button></div>' +
					'<div class="cb-hint">' +
					esc(window.t('ht.khoa_tran')) +
					'</div>' +
					accountOptionsHtml(channel, meta)
				: '<label>Token ' +
					esc(channel.nhan) +
					' ' +
					esc(window.t('cb.token_de_trong')) +
					'</label>' +
					'<div class="cb-row"><input id="htToken" ' +
					SECRET +
					' placeholder="' +
					esc(window.t('cb.ph_token')) +
					'">' +
					'<button class="s-btn-ghost" id="htCheck" type="button">' +
					esc(window.t('cb.kiem_tra')) +
					'</button></div>' +
					'<div class="cb-hint" id="htTokenNote">' +
					(account.external_id
						? esc(window.t('cb.dang_dung')) +
							' ' +
							esc((account.tien_to_ten || '') + account.external_id)
						: '') +
					'</div>' +
					// Zalo OA: fix a dead refresh token by granting again with the saved keys.
					(account.channel === 'zalo_oa'
						? '<div class="cb-hint ht-zo-oauth"><div>' +
							'<button class="s-btn-ghost" id="htZoOauth" type="button">' +
							esc(window.t('ht.zo_oauth_lai')) +
							'</button> ' +
							infoBtn() +
							'</div>' +
							infoBody(esc(window.t('ht.zo_oauth_lai_hd'))) +
							'<div id="htZoOauthNote"></div></div>'
						: '') +
					accountOptionsHtml(channel, meta);
		var dialog = el(
			'<div class="ht-modal"><div class="ht-form">' +
				'<h3>' +
				esc(window.t('ht.sua_tk')) +
				' - ' +
				esc(account.label) +
				'</h3>' +
				'<label>' +
				esc(window.t('ht.lb_nhan_tk')) +
				'</label>' +
				'<input id="htLabel" value="' +
				esc(account.label) +
				'">' +
				keyHtml +
				(account.bot_id
					? '<div class="cb-hint">' +
						esc(window.t('ht.tk_doi_token_bot', { bot: account.bot_name })) +
						'</div>'
					: '') +
				// Change the owning brain, so a misplaced account need not be deleted (which loses its history).
				(account.kind === 'bot'
					? '<label>' +
						esc(window.t('ht.lb_brain_tk')) +
						'</label>' +
						'<select id="htBrain"></select>' +
						'<div class="cb-hint">' +
						esc(window.t('ht.hint_brain_tk')) +
						'</div>'
					: '') +
				'<div class="ht-form-acts">' +
				// Accounts with a bot have no card, so their delete button lives here.
				(account.kind === 'bot'
					? '<button class="s-btn-ghost ht-xoa-tk" type="button">' +
						esc(window.t('ht.xoa_kenh')) +
						'</button>'
					: '') +
				'<button class="s-btn-ghost ht-close" type="button">' +
				esc(window.t('common.cancel')) +
				'</button>' +
				'<button class="s-btn ht-save" type="button">' +
				esc(window.t('common.save')) +
				'</button>' +
				'</div></div></div>',
		);
		document.body.appendChild(dialog);
		var formApi = formBased
			? drawTokenForm(
					dialog.querySelector('#htFormTK'),
					channel.token_form,
					account,
					null,
					coveredNetworks(),
				)
			: null;
		var close = function () {
			if (dialog.parentNode) dialog.parentNode.removeChild(dialog);
		};
		dialog.onmousedown = function (evt) {
			if (evt.target === dialog) close();
		};
		dialog.querySelector('.ht-close').onclick = close;
		var deleteBtn = dialog.querySelector('.ht-xoa-tk');
		if (deleteBtn)
			deleteBtn.onclick = function () {
				close();
				deleteAccount(account);
			};
		fillBrainSelect(dialog.querySelector('#htBrain'), account.brain || '');
		var rotateBtn = dialog.querySelector('#htXoayKhoa');
		if (rotateBtn)
			rotateBtn.onclick = async function () {
				if (!confirm(window.t('ht.khoa_xn_xoay'))) return;
				try {
					var resp = await api(
						'/channels/accounts/' + encodeURIComponent(account.id) + '/rotate-key',
						{
							method: 'POST',
							body: fd({}),
						},
					);
					var headEl = dialog.querySelector('#htKhoaDau');
					if (headEl && resp.account && resp.account.meta)
						headEl.textContent = (resp.account.meta.key_prefix || '') + '…';
					meta = (resp.account && resp.account.meta) || meta;
					if (resp.secret) showSecretKey(resp.secret);
				} catch (err) {
					alert(window.t('ht.loi_doi') + ' ' + err.message);
				}
			};
		var oauthBtn = dialog.querySelector('#htZoOauth');
		if (oauthBtn)
			oauthBtn.onclick = function () {
				grantZaloAccess({
					credentials: dialog.querySelector('#htToken').value.trim(),
					accountId: account.id,
					note: dialog.querySelector('#htZoOauthNote'),
					btn: oauthBtn,
					onDone: function () {
						close();
						_accountsSig = '';
						loadAccounts(true);
						if (_tab === 'bot' || _tab === 'kenh') drawTab();
					},
				});
			};
		if (dialog.querySelector('#htCheck'))
			dialog.querySelector('#htCheck').onclick = async function () {
				var token = dialog.querySelector('#htToken').value.trim();
				var noteEl = dialog.querySelector('#htTokenNote');
				if (!token) {
					noteEl.textContent = window.t('cb.dan_token');
					return;
				}
				noteEl.textContent = window.t('cb.dang_hoi', { kenh: channel.nhan });
				try {
					var resp = await api('/channels/verify-token', {
						method: 'POST',
						body: fd({ channel: account.channel, token: token, account_id: account.id }),
					});
					username = resp.username || '';
					noteEl.innerHTML =
						ic('check', { cls: 'ic-ok' }) +
						' ' +
						esc(window.t('cb.dung_bot')) +
						' <b>' +
						esc((channel.tien_to_ten || '') + username) +
						'</b> (' +
						esc(resp.bot_name || '') +
						')';
				} catch (err) {
					noteEl.innerHTML = '<span class="cb-warn">' + esc(err.message) + '</span>';
				}
			};
		dialog.querySelector('.ht-save').onclick = async function () {
			try {
				var brainSel = dialog.querySelector('#htBrain');
				var tokenInput = dialog.querySelector('#htToken');
				var payload = {
					label: dialog.querySelector('#htLabel').value.trim(),
					token: formApi ? formApi.token() : tokenInput ? tokenInput.value.trim() : '',
					bot_username: username,
				};
				if (formApi && payload.token) payload.dup_ack = formApi.ackedNetwork();
				if (brainSel) payload.brain = brainSel.value; // no input (account kind) means leave unchanged
				var settingEls = dialog.querySelectorAll('.ht-cai-dat');
				if (settingEls.length) {
					var settings = {};
					settingEls.forEach(function (input) {
						settings[input.dataset.k] = input.value.trim();
					});
					payload.settings = JSON.stringify(settings);
				}
				await api('/channels/accounts/' + encodeURIComponent(account.id) + '/update', {
					method: 'POST',
					body: fd(payload),
				});
			} catch (err) {
				return alert(window.t('ht.loi_doi') + ' ' + err.message);
			}
			close();
			_accountsSig = '';
			loadAccounts(true);
			if (_tab === 'bot' || _tab === 'kenh') drawTab();
		};
	}

	// Import old messages for an account; shared by the card and the Zalo chip on bot cards.
	async function importHistory(account, btn) {
		if (
			!confirm(
				window.t('ht.xn_nhap_cu', { ten: account.label || account.external_id || account.id }),
			)
		)
			return;
		var origHtml = btn ? btn.innerHTML : '';
		if (btn) {
			btn.disabled = true;
			btn.textContent = window.t('ht.dang_nhap_cu');
		}
		try {
			var resp = await api(
				'/channels/accounts/' + encodeURIComponent(account.id) + '/import-history',
				{
					method: 'POST',
					body: fd({ channel: account.channel }),
				},
			);
			var report = resp.so_tin
				? window.t('ht.da_nhap_cu', { tin: resp.so_tin, chat: resp.so_cuoc_chat })
				: window.t('ht.khong_co_tin_cu');
			if (resp.het_tran) report += '\n' + window.t('ht.nhap_cu_het_tran');
			alert(report);
		} catch (err) {
			alert(window.t('ht.loi_nhap_cu') + ' ' + err.message);
		}
		if (btn) {
			btn.disabled = false;
			btn.innerHTML = origHtml;
		}
		_accountsSig = '';
		loadAccounts(true);
	}

	// Edit a channel by id (chip on a bot card); load the catalogue first if needed.
	async function editChannel(accountId) {
		var find = function () {
			return _accounts.filter(function (entry) {
				return entry.id === accountId;
			})[0];
		};
		var account = find();
		if (!account) {
			try {
				await loadAccounts();
			} catch (err) {}
			account = find();
		}
		if (account && account.sua_duoc) openEditAccount(account);
	}

	// Open this page from elsewhere with a tab or filters preset. options.conv: one chat id (a
	// report's #ht=<id> link); filters are set aside so it is listed and opened on draw.
	function openFrom(options) {
		_pendingOpen = options || {};
		var targetConv = parseInt(_pendingOpen.conv, 10);
		if (targetConv > 0) {
			_pendingOpen = {};
			_chon = targetConv;
			_msgs = [];
			_conv = null;
			_threadSig = '';
			_headSig = '';
		}
		var tabId = normalizeTab(_pendingOpen.tab || '');
		_tab = TABS.indexOf(tabId) >= 0 ? tabId : 'inbox';
		if (_host && document.body.contains(_host)) {
			drawTabs();
			drawTab();
			return;
		}
		try {
			var navStore = window.Alpine && Alpine.store('nav');
			if (navStore && navStore.go) navStore.go('conversations');
		} catch (err) {}
	}

	window.NaotaConversations = {
		render: render,
		mo: openFrom,
		chonTab: selectTab,
		themTaiKhoan: openAddAccount,
		suaKenh: editChannel,
		tenBrain: brainLabel,
		nhapTinCu: importHistory,
	};
})();
