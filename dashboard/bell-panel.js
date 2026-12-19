/* bell-panel.js: what the bell's panel draws.

   The old three tabs (Mine / News / Filter) are now ONE list grouped by day, with a filter button above it.
     - Four kinds, each with its coloured dot: needs you (red), job results (green), reminders (blue) and news
       from Naota (purple).
     - Each notice is one column: a small top line (dot, kind, time, unread dot, the ... button), then the title
       and the line under it across the full width. A notice that needs you also carries its main button.
     - The ... menu holds what used to sit on the card itself: mark read, "useful, keep telling me" and "no need to
       tell me this kind" (Naota Core learns from both through /inbox/react), and delete (hide, for news).
     - The filter menu ends with Naota Core's two views: the notices it kept quiet, and its settings (each group's
       mode, the rules, undo), which used to be the Filter tab.
   Read notices still drop out of the list; a "Show N read" link at the bottom brings them back.

   notifications.js owns the data, the counts and every action, and calls NaotaBellPanel.draw(api) whenever the
   open panel needs drawing. This file only draws and routes the clicks; it loads lazily (group "bellpanel" in
   nap-cham.js). */
(function () {
	'use strict';

	var FILTERS = ['all', 'need', 'done', 'remind', 'news'];
	// A long list shows 20 at a time with "Load N more" under it (design-style.md: 20 a page).
	var PAGE_SIZE = 20;
	var GROUP_ORDER = [
		'reminder',
		'suggest',
		'question',
		'chatbot',
		'connection',
		'incident',
		'job',
		'agent',
		'team',
		'answer',
		'cost',
		'update',
		'other',
	];
	var MODE_ORDER = ['all', 'important', 'urgent', 'off'];
	var DAILY_BUDGETS = [5, 8, 12, 20, 0];
	// Every key is written out in full so the i18n check can find each one.
	var GROUP_KEY = {
		reminder: 'noti.grp_reminder',
		suggest: 'noti.grp_suggest',
		question: 'noti.grp_question',
		chatbot: 'noti.grp_chatbot',
		connection: 'noti.grp_connection',
		incident: 'noti.grp_incident',
		job: 'noti.grp_job',
		agent: 'noti.grp_agent',
		team: 'noti.grp_team',
		answer: 'noti.grp_answer',
		cost: 'noti.grp_cost',
		update: 'noti.grp_update',
		other: 'noti.grp_other',
	};
	var MODE_KEY = {
		all: 'noti.mode_all',
		important: 'noti.mode_important',
		urgent: 'noti.mode_urgent',
		off: 'noti.mode_off',
	};
	var FILTER_KEY = {
		all: 'noti.cat_all',
		need: 'noti.cat_need',
		done: 'noti.cat_done',
		remind: 'noti.cat_remind',
		news: 'noti.cat_news',
	};
	var FILTER_DESC = {
		all: 'noti.cd_all',
		need: 'noti.cd_need',
		done: 'noti.cd_done',
		remind: 'noti.cd_remind',
		news: 'noti.cd_news',
	};
	var FILTER_ICON = {
		all: 'list',
		need: 'circle-alert',
		done: 'circle-check',
		remind: 'alarm-clock',
		news: 'sparkles',
	};
	var KIND_SHORT = {
		need: 'noti.cs_need',
		done: 'noti.cs_done',
		remind: 'noti.cs_remind',
		news: 'noti.cs_news',
	};
	var NEWS_KIND = {
		update: 'noti.kind_update',
		community: 'noti.kind_community',
		marketing: 'noti.kind_marketing',
		security: 'noti.kind_security',
	};
	var DAY_MS = 86400000;
	var ISO_DATE = /^(\d{4})-(\d{2})-(\d{2})/;
	var LOCAL_DATE = /^(\d{2})\/(\d{2})\/(\d{4})(?:\s+(\d{2}):(\d{2}))?/;

	// What notifications.js hands over on every draw: its state plus the helpers and actions.
	var api = null;

	function t(key, vars) {
		return window.t(key, vars);
	}
	function esc(value) {
		return api.esc(value);
	}
	function icon(name) {
		return typeof window.ic === 'function' ? window.ic(name) : '';
	}
	function byId(id) {
		return document.getElementById(id);
	}

	// ----- time -----

	function epochSeconds(year, month, day, hour, minute) {
		return new Date(year, month - 1, day, hour, minute).getTime() / 1000;
	}

	// A news item's date ("2026-11-29" or "29/11/2026 14:05") in epoch seconds; 0 without one. A bare
	// date counts as noon that day.
	function newsTs(item) {
		var text = String(item.published_at || '');
		var iso = ISO_DATE.exec(text);
		if (iso) return epochSeconds(+iso[1], +iso[2], +iso[3], 12, 0);
		var local = LOCAL_DATE.exec(text);
		if (!local) return 0;
		return epochSeconds(+local[3], +local[2], +local[1], +(local[4] || 12), +(local[5] || 0));
	}

	// The day heading for a timestamp in seconds: today, yesterday or earlier.
	function dayOf(ts) {
		if (!ts) return 'noti.day_older';
		var now = new Date();
		var midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
		var at = new Date(ts * 1000).getTime();
		if (at >= midnight) return 'noti.day_today';
		return at >= midnight - DAY_MS ? 'noti.day_yesterday' : 'noti.day_older';
	}

	// ----- the list -----

	// The list's rows, newest first: inbox notices of the chosen kind plus the news. In Naota Core's quiet view
	// only the notices it filtered, otherwise only the ones it let through.
	function collectRows(S, quietView) {
		var picked = [];
		S.thu.forEach(function (x) {
			if (!!x.filtered !== quietView) return;
			var cat = api.catOf(x);
			if (!quietView && S.f !== 'all' && cat !== S.f) return;
			picked.push({ src: 'inbox', it: x, ts: Number(x.ts) || 0, unread: !x.read, cat: cat });
		});
		var withNews = !quietView && (S.f === 'all' || S.f === 'news');
		if (withNews) {
			S.items.forEach(function (x) {
				if (!S.an.has(String(x.id))) {
					picked.push({ src: 'news', it: x, ts: newsTs(x), unread: api.chuaDoc(x), cat: 'news' });
				}
			});
		}
		return picked.sort(function (a, b) {
			return b.ts - a.ts;
		});
	}

	// The words on a notice's main button: where it takes you.
	function goLabel(it) {
		if (it.channel === 'store:updates') return t('noti.go_store');
		if (/^chatbot-chat:/.test(String(it.channel || ''))) return t('noti.go_reply');
		if (it.source === 'mytask' || it.source === 'habit') return t('noti.go_task');
		return t(it.session_id ? 'noti.go_chat' : 'noti.go_core');
	}

	// Why Naota Core kept a notice quiet.
	function quietReason(it) {
		if (it.why === 'repeat') return 'noti.why_repeat';
		return it.why === 'muted' ? 'noti.why_muted' : 'noti.why_mode';
	}

	function menuItem(action, iconName, label, on) {
		var cls = on ? ' class="on"' : '';
		return (
			'<button type="button" role="menuitem" data-pa="' +
			action +
			'"' +
			cls +
			'>' +
			icon(iconName) +
			esc(label) +
			'</button>'
		);
	}

	// The ... menu of one row.
	function popHtml(row) {
		var entries = row.unread ? [menuItem('read', 'check', t('noti.mk_read'))] : [];
		if (row.src === 'news') {
			entries.push(menuItem('hide', 'eye-off', t('noti.mk_hide')));
		} else {
			var axis = (row.it.reaction || {}).axis;
			entries.push(
				menuItem('needed', 'bell', t('noti.mk_useful'), axis === 'needed'),
				menuItem('not_needed', 'bell-off', t('noti.mk_mute'), axis === 'not_needed'),
				'<button type="button" role="menuitem" class="red" data-pa="delete">' +
					icon('trash-2') +
					esc(t('noti.dismiss')) +
					'</button>',
			);
		}
		return '<div class="noti-pop" role="menu">' + entries.join('') + '</div>';
	}

	// The top line of a row: dot or sparkle, kind, time, unread dot and the ... button.
	function rowTopHtml(row, kind, when, menuOpen) {
		var more = esc(t('noti.more'));
		var unreadDot = row.unread
			? '<span class="noti-udot" aria-label="' + esc(t('noti.unread_dot')) + '"></span>'
			: '';
		return (
			'<div class="noti-row-top">' +
			(row.src === 'news' ? icon('sparkles') : '<span class="noti-kd"></span>') +
			'<span class="noti-kn">' +
			esc(kind) +
			'</span>' +
			(when ? '<span class="noti-time">· ' + esc(when) + '</span>' : '') +
			'<span class="noti-sp"></span>' +
			unreadDot +
			'<button type="button" class="noti-more" data-noti-more aria-haspopup="menu" aria-expanded="' +
			menuOpen +
			'" aria-label="' +
			more +
			'" title="' +
			more +
			'">' +
			(icon('ellipsis') || '&middot;&middot;&middot;') +
			'</button></div>'
		);
	}

	function rowHtml(row, S) {
		var it = row.it;
		var news = row.src === 'news';
		var kind = news ? t(NEWS_KIND[it.kind] || 'noti.kind_update') : t(KIND_SHORT[row.cat]);
		var title = news
			? it.title || t('noti.card_untitled')
			: api.plainLinks(it.title) || t('noti.msg_title');
		var sub = news ? it.summary || '' : api.dongPhu(it);
		var when = news ? it.published_at || '' : api.thoiGian(it.ts);
		var key = row.src + ':' + it.id;
		var why = !news && it.filtered ? quietReason(it) : '';
		var menuOpen = S.pop === key;
		var menu = menuOpen ? popHtml(row) : '';
		var classes = 'noti-row c-' + row.cat + (row.unread ? ' unread' : '') + (news ? ' news' : '');
		var action =
			!news && row.cat === 'need' && row.unread
				? '<div class="noti-row-act"><button type="button" class="noti-go" data-noti-go>' +
					esc(goLabel(it)) +
					'</button></div>'
				: '';
		var reactNote = !news && S.note[it.id];
		return (
			'<article class="' +
			classes +
			'" tabindex="0" role="button" data-row="' +
			esc(key) +
			'">' +
			rowTopHtml(row, kind, when, menuOpen) +
			'<div class="noti-row-t">' +
			esc(title) +
			'</div>' +
			(sub ? '<div class="noti-row-s">' + esc(sub) + '</div>' : '') +
			(why ? '<span class="noti-why">' + esc(t(why)) + '</span>' : '') +
			action +
			(reactNote ? '<p class="noti-react-note">' + esc(reactNote) + '</p>' : '') +
			menu +
			'</article>'
		);
	}

	// The heading of a sub view, with its back button.
	function subHead(key) {
		return (
			'<div class="noti-sub-head"><button type="button" class="noti-text-btn" data-noti-back>' +
			icon('chevron-left') +
			esc(t('noti.back')) +
			'</button><b>' +
			esc(t(key)) +
			'</b></div>'
		);
	}

	function emptyHtml(S, quietView) {
		var hint = quietView
			? ''
			: '<span>' + esc(t(S.f === 'all' ? 'noti.empty_all' : 'noti.empty_cat')) + '</span>';
		return (
			'<div class="noti-empty"><span class="noti-empty-ic">' +
			icon('check') +
			'</span><b>' +
			esc(t(quietView ? 'noti.filtered_empty' : 'noti.empty_title')) +
			'</b>' +
			hint +
			'</div>'
		);
	}

	// One page of rows with a day heading wherever the day changes, and "Load N more" when rows are left.
	function pageHtml(visible, S) {
		var limit = S.limit || PAGE_SIZE;
		var lastDay = '';
		var html = '';
		visible.slice(0, limit).forEach(function (row) {
			var day = dayOf(row.ts);
			if (day !== lastDay) {
				html += '<div class="noti-day">' + esc(t(day)) + '</div>';
				lastDay = day;
			}
			html += rowHtml(row, S);
		});
		var left = visible.length - limit;
		if (left > 0) {
			html +=
				'<button class="noti-load-more" id="notificationLoadMore" type="button">' +
				esc(t('noti.load_more', { count: Math.min(PAGE_SIZE, left) })) +
				'</button>';
		}
		return html;
	}

	function listHtml(S) {
		var quietView = S.view === 'filtered';
		var every = collectRows(S, quietView);
		// Naota Core files what it quiets as already read, so its view lists all of them, read or not.
		var visible = every.filter(function (row) {
			return quietView || row.unread || S.xemDaDoc;
		});
		var readCount = quietView
			? 0
			: every.filter(function (row) {
					return !row.unread;
				}).length;
		var html =
			(quietView ? subHead('noti.filtered_title') : '') +
			(S.flash ? '<p class="noti-flash" role="status">' + esc(S.flash) + '</p>' : '');
		html += visible.length ? pageHtml(visible, S) : emptyHtml(S, quietView);
		if (S.xemDaDoc || readCount) {
			var toggle = S.xemDaDoc ? t('noti.hide_read') : t('noti.show_read', { count: readCount });
			html +=
				'<button class="noti-text-btn noti-read-toggle" type="button" data-noti-xemdadoc>' +
				esc(toggle) +
				'</button>';
		}
		return html;
	}

	// ----- the filter menu -----

	function optionHtml(attrs, cls, iconName, label, sub, count, on) {
		return (
			'<button type="button" role="menuitemradio" aria-checked="' +
			!!on +
			'" class="noti-opt ' +
			cls +
			(on ? ' on' : '') +
			'" ' +
			attrs +
			'>' +
			'<span class="noti-opt-ic">' +
			icon(iconName) +
			'</span><span class="noti-opt-t">' +
			esc(label) +
			'<small>' +
			esc(sub) +
			'</small></span>' +
			(count ? '<span class="noti-opt-n">' + count + '</span>' : '') +
			'</button>'
		);
	}

	function menuHtml(S) {
		var quietCount = S.thu.filter(function (x) {
			return x.filtered;
		}).length;
		var kinds = FILTERS.map(function (f) {
			var on = S.f === f && S.view === 'list';
			return optionHtml(
				'data-f="' + f + '"',
				'c-' + f,
				FILTER_ICON[f],
				t(FILTER_KEY[f]),
				t(FILTER_DESC[f]),
				api.unreadOf(f),
				on,
			);
		});
		return (
			kinds.join('') +
			'<div class="noti-opt-sep"></div>' +
			optionHtml(
				'data-noti-filtered',
				'c-quiet',
				'bell-off',
				t('noti.m_filtered'),
				t('noti.m_filtered_d'),
				quietCount,
				S.view === 'filtered',
			) +
			optionHtml(
				'data-noti-settings',
				'c-quiet',
				'settings',
				t('noti.m_settings'),
				t('noti.m_settings_d'),
				0,
				S.view === 'filter',
			)
		);
	}

	// ----- Naota Core's settings (once the Filter tab): each group's mode, the rules, recent changes -----

	function getFresh(url) {
		return fetch(url, { cache: 'no-store' }).then(function (res) {
			return res.json();
		});
	}

	async function loadPolicy() {
		var statsLater = getFresh('/push/stats').catch(function () {
			return null;
		});
		try {
			api.state.policy = await getFresh('/notify/policy');
		} catch (e) {
			api.state.policy = { ok: false };
		}
		api.state.pushStats = await statsLater;
		api.render();
	}

	function budgetOptions(current) {
		return DAILY_BUDGETS.map(function (n) {
			var label = n ? t('noti.push_budget_n', { n: n }) : t('noti.push_budget_none');
			return (
				'<option value="' +
				n +
				'"' +
				(current === n ? ' selected' : '') +
				'>' +
				esc(label) +
				'</option>'
			);
		}).join('');
	}

	// This week's push numbers and the push controls, at the top of the settings view.
	function pushStatsHtml() {
		var stats = api.state.pushStats;
		if (!stats || !stats.ok) return '';
		var week = esc(
			t('noti.push_week', { sent: stats.sent, rate: Math.round((stats.open_rate || 0) * 100) }),
		);
		var today = stats.budget
			? esc(t('noti.push_today', { n: stats.today, max: stats.budget }))
			: '';
		var leastOpened = (stats.least_opened || [])
			.map(function (kind) {
				var opened = t('noti.push_opened', { o: kind.opened, n: kind.sent });
				return '<li><span>' + esc(kind.label) + ' <small>' + esc(opened) + '</small></span></li>';
			})
			.join('');
		var digestLabel = t('noti.push_digest', { times: (stats.digest_times || []).join(', ') });
		return (
			'<p class="noti-push-stat">' +
			week +
			(today ? '<br>' + today : '') +
			'</p>' +
			'<label class="noti-fg"><span class="noti-fg-n">' +
			esc(t('noti.push_budget')) +
			'</span>' +
			'<select data-push-budget="1">' +
			budgetOptions(stats.budget) +
			'</select></label>' +
			'<label class="noti-fg"><span class="noti-fg-n">' +
			esc(digestLabel) +
			'</span>' +
			'<input type="checkbox" data-push-digest="1"' +
			(stats.digest ? ' checked' : '') +
			'></label>' +
			(leastOpened
				? '<h5>' + esc(t('noti.push_least')) + '</h5><ul class="noti-fl">' + leastOpened + '</ul>'
				: '') +
			'<h5>' +
			esc(t('noti.groups_title')) +
			'</h5>'
		);
	}

	function savePush(data) {
		var form = new FormData();
		form.append('section', 'push');
		form.append('data', JSON.stringify(data));
		fetch('/settings', { method: 'POST', body: form })
			.then(function () {
				return loadPolicy();
			})
			.catch(function () {});
	}

	async function postPolicy(url, body) {
		var request = {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body),
		};
		try {
			var answer = await (await fetch(url, request)).json();
			if (answer && answer.ok) api.state.policy = answer;
		} catch (e) {}
		api.render();
	}

	function groupSelectsHtml(policy) {
		var byGroup = {};
		(policy.groups || []).forEach(function (g) {
			byGroup[g.group] = g;
		});
		return GROUP_ORDER.filter(function (name) {
			return byGroup[name];
		})
			.map(function (name) {
				var current = byGroup[name];
				var options = MODE_ORDER.map(function (mode) {
					var chosen = current.mode === mode ? ' selected' : '';
					return (
						'<option value="' + mode + '"' + chosen + '>' + esc(t(MODE_KEY[mode])) + '</option>'
					);
				}).join('');
				var byCore =
					current.set_by === 'core' ? '<small>' + esc(t('noti.by_core')) + '</small>' : '';
				return (
					'<label class="noti-fg"><span class="noti-fg-n">' +
					esc(t(GROUP_KEY[name])) +
					byCore +
					'</span>' +
					'<select data-grp="' +
					name +
					'">' +
					options +
					'</select></label>'
				);
			})
			.join('');
	}

	function rulesHtml(policy) {
		return (policy.rules || [])
			.map(function (rule) {
				var what = t(rule.rule === 'mute' ? 'noti.rule_mute' : 'noti.rule_always');
				return (
					'<li><span>' +
					esc(rule.label || rule.sig) +
					' <small>' +
					esc(what) +
					'</small></span>' +
					'<button type="button" class="noti-text-btn" data-rule="' +
					esc(rule.key) +
					'">' +
					esc(t('noti.rule_remove')) +
					'</button></li>'
				);
			})
			.join('');
	}

	function changesHtml(policy) {
		return (policy.changes || [])
			.slice(0, 10)
			.map(function (change) {
				var tail = change.undone
					? '<small>' + esc(t('noti.undone')) + '</small>'
					: '<button type="button" class="noti-text-btn" data-undo="' +
						esc(change.id) +
						'">' +
						esc(t('noti.undo')) +
						'</button>';
				return '<li><span>' + esc(change.text || '') + '</span>' + tail + '</li>';
			})
			.join('');
	}

	// A titled list, or the "none" line when it is empty.
	function sectionHtml(titleKey, items) {
		var body = items
			? '<ul class="noti-fl">' + items + '</ul>'
			: '<p class="noti-fl-empty">' + esc(t('noti.none')) + '</p>';
		return '<h5>' + esc(t(titleKey)) + '</h5>' + body;
	}

	function settingsHtml() {
		var policy = api.state.policy;
		var heading = subHead('noti.filter_title');
		var info = window.NaotaInfo
			? window.NaotaInfo.pair(esc(t('noti.filter_info')), t('noti.filter_info_l'))
			: '';
		if (!policy) {
			loadPolicy();
			return heading + '<div class="noti-loading pg-loading">' + esc(t('noti.loading')) + '</div>';
		}
		if (!policy.ok)
			return heading + '<div class="noti-empty">' + esc(t('noti.load_fail')) + '</div>';
		return (
			heading +
			'<div class="noti-filter">' +
			info +
			pushStatsHtml() +
			groupSelectsHtml(policy) +
			sectionHtml('noti.rules_title', rulesHtml(policy)) +
			sectionHtml('noti.changes_title', changesHtml(policy)) +
			'</div>'
		);
	}

	function wireSettings(list) {
		var budget = list.querySelector('select[data-push-budget]');
		if (budget) {
			budget.addEventListener('change', function () {
				savePush({ daily_budget: parseInt(budget.value, 10) || 0 });
			});
		}
		var digest = list.querySelector('input[data-push-digest]');
		if (digest) {
			digest.addEventListener('change', function () {
				savePush({ digest: digest.checked ? 'on' : 'off' });
			});
		}
		list.querySelectorAll('select[data-grp]').forEach(function (select) {
			select.addEventListener('change', function () {
				postPolicy('/notify/policy/group', { group: select.dataset.grp, mode: select.value });
			});
		});
	}

	// ----- drawing -----

	function filterLabel(S) {
		if (S.view === 'filtered') return t('noti.m_filtered');
		return S.view === 'filter' ? t('noti.m_settings') : t(FILTER_KEY[S.f]);
	}

	function drawHeader(S) {
		var button = byId('notiFilterBtn');
		if (button) {
			button.className = 'noti-filter-btn c-' + (S.view === 'list' ? S.f : 'all');
			button.setAttribute('aria-expanded', S.menu ? 'true' : 'false');
		}
		var label = byId('notiFilterLabel');
		if (label) label.textContent = filterLabel(S);
		var menu = byId('notiFilterMenu');
		if (menu) {
			menu.hidden = !S.menu;
			menu.innerHTML = S.menu ? menuHtml(S) : '';
		}
		var readAll = byId('notificationReadAll');
		if (readAll) {
			var unreadHere = api.unreadOf(S.f);
			readAll.hidden = S.view !== 'list';
			readAll.disabled = unreadHere === 0;
			readAll.textContent = t(S.f === 'all' ? 'noti.read_all_f' : 'noti.read_all_cat');
		}
	}

	function draw(given) {
		api = given;
		var S = api.state;
		var list = byId('notificationList');
		if (!list) return;
		drawHeader(S);
		if (S.view === 'filter') {
			list.innerHTML = settingsHtml();
			wireSettings(list);
		} else {
			list.innerHTML = listHtml(S);
		}
		attachOnce();
		// The redraw replaced the pressed button, so put the keyboard back: into the open ... menu, or on the
		// ... button of the row whose menu just closed.
		var target = null;
		if (S.pop) target = list.querySelector('.noti-pop button');
		else if (S.focusKey)
			target = list.querySelector('[data-row="' + S.focusKey + '"] [data-noti-more]');
		S.focusKey = '';
		if (target && target.focus) target.focus();
	}

	// ----- clicks and keys -----

	// The notice behind a row key such as "inbox:42" or "news:abc".
	function findRow(key) {
		var colon = key.indexOf(':');
		var src = key.slice(0, colon);
		var id = key.slice(colon + 1);
		var pool = src === 'news' ? api.state.items : api.state.thu;
		var match = pool.filter(function (x) {
			return String(x.id) === id;
		})[0];
		return match ? { src: src, it: match } : null;
	}

	function openRow(found) {
		if (found.src === 'news') api.openItem(found.it);
		else api.moThu(found.it);
	}

	// One entry of a row's ... menu.
	function runAction(action, found) {
		var it = found.it;
		if (action === 'read') {
			if (found.src === 'news') api.markRead(it.id);
			else api.readInboxItem(it);
		} else if (action === 'hide') api.anTin(it.id);
		else if (action === 'delete') api.xoaThu(it);
		else api.guiPhanHoi(it, action);
	}

	// Controls outside the rows, checked in this order; the first one hit handles the click.
	var CONTROLS = [
		[
			'#notiFilterBtn',
			function (S) {
				S.menu = !S.menu;
				S.pop = null;
				api.render();
			},
		],
		[
			'[data-f]',
			function (S, el) {
				api.setFilter(el.dataset.f);
			},
		],
		[
			'[data-noti-filtered]',
			function () {
				api.setView('filtered');
			},
		],
		[
			'[data-noti-settings]',
			function (S) {
				S.policy = null;
				api.setView('filter');
			},
		],
		[
			'[data-noti-back]',
			function () {
				api.setView('list');
			},
		],
		[
			'[data-noti-xemdadoc]',
			function (S) {
				S.xemDaDoc = !S.xemDaDoc;
				api.render();
			},
		],
		[
			'#notificationLoadMore',
			function (S) {
				S.limit = (S.limit || PAGE_SIZE) + PAGE_SIZE;
				api.render();
			},
		],
		[
			'[data-rule]',
			function (S, el) {
				postPolicy('/notify/policy/rule', { key: el.dataset.rule, rule: '' });
			},
		],
		[
			'[data-undo]',
			function (S, el) {
				postPolicy('/notify/policy/undo', { id: el.dataset.undo });
			},
		],
	];

	function onClick(e) {
		var S = api.state;
		var origin = e.target;
		var closest = function (selector) {
			return origin.closest ? origin.closest(selector) : null;
		};
		for (var i = 0; i < CONTROLS.length; i++) {
			var hitEl = closest(CONTROLS[i][0]);
			if (hitEl) {
				CONTROLS[i][1](S, hitEl);
				return;
			}
		}
		var rowEl = closest('[data-row]');
		// A click anywhere outside the open filter menu closes it first.
		if (S.menu && !closest('#notiFilterMenu')) {
			S.menu = false;
			api.render();
			if (!rowEl) return;
		}
		if (!rowEl) {
			if (S.pop) {
				S.pop = null;
				api.render();
			}
			return;
		}
		var key = rowEl.dataset.row;
		var found = findRow(key);
		if (!found) return;
		if (closest('[data-noti-more]')) {
			e.stopPropagation();
			S.pop = S.pop === key ? null : key;
			api.render();
			return;
		}
		var entry = closest('[data-pa]');
		if (entry) {
			S.pop = null;
			runAction(entry.dataset.pa, found);
			return;
		}
		if (closest('.noti-pop')) return;
		S.pop = null;
		openRow(found);
	}

	function onKey(e) {
		var S = api.state;
		if (e.key === 'Escape' && (S.menu || S.pop)) {
			e.stopPropagation();
			S.focusKey = S.pop || '';
			S.menu = false;
			S.pop = null;
			api.render();
			var filterButton = byId('notiFilterBtn');
			if (!S.focusKey && filterButton) filterButton.focus();
			return;
		}
		var row = e.target.closest && e.target.closest('[data-row]');
		var activates = e.key === 'Enter' || e.key === ' ';
		// Only the row itself opens: Enter on the ... button inside it must not.
		if (!row || e.target !== row || !activates) return;
		e.preventDefault();
		var found = findRow(row.dataset.row);
		if (found) openRow(found);
	}

	// One pair of listeners on the panel, attached the first time it is drawn; each event is routed by what it
	// hit.
	var attached = false;
	function attachOnce() {
		if (attached) return;
		var panel = byId('notificationPanel');
		if (!panel) return;
		attached = true;
		panel.addEventListener('click', onClick);
		panel.addEventListener('keydown', onKey, true);
	}

	window.NaotaBellPanel = { draw: draw, _newsTs: newsTs, _dayOf: dayOf };
})();
