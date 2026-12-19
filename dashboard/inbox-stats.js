/* The Stats tab of the Chatbot page (Chatbot v5).
 *
 * The period comes from the date range picker (date-range.js): today, the last 7 / 30 / 90 days, last month, and so
 * on, or days picked on the calendar. The tab shows, from GET /conversations/insights:
 *   - a band with what the A.I. did for the owner (answers, its share of all answers, the time it freed, answers sent
 *     while the owner rests);
 *   - four tiles (customers served and how many are new, first-answer speed of the A.I. against the owner's, the
 *     owner's own answers, chats waiting for the owner);
 *   - customer messages per hour of the day;
 *   - A.I. answers per account and per bot.
 *
 * Hand replies on one account used to drag down the A.I. share of another, so an account picker narrows the tab to one
 * account (remembered in this browser), and the per-account list puts A.I. and hand replies side by side with the
 * A.I. share.
 *
 * The bar also carries the one-tap morning report switch (`morningHtml`, morning_report.py).
 *
 * The pure builders (`tilesHtml`, `barsHtml`, `fmtWait` and the rest) are exported for the node tests. Keys `ib.st_*`. */
(function () {
	'use strict';

	// What conversations.js hands over: api, fd, toast, ic, logo, goWho.
	var inbox = null;
	var tabBody = null;
	var insights = null;
	var loadError = '';

	// Browser storage, ignored where there is none (private mode, the node tests).
	function readStored(key) {
		try {
			return window.localStorage.getItem(key);
		} catch (e) {
			return null;
		}
	}

	function writeStored(key, value) {
		try {
			if (value === null) window.localStorage.removeItem(key);
			else window.localStorage.setItem(key, value);
		} catch (e) {
			/* no storage */
		}
	}

	// The period: a quick range ({preset}) or calendar days ({from, to}) from date-range.js, remembered so the tab opens
	// on the period the owner last looked at.
	var KEY = 'naota.stats.range';
	var period = { preset: 'd7' };
	try {
		var stored = JSON.parse(readStored(KEY) || 'null');
		if (stored && (stored.preset || stored.from)) period = stored;
	} catch (e) {
		/* unreadable: keep the default */
	}
	// The account picked, an inbox account key "<channel>:<id>"; "" is every account.
	var ACC_KEY = 'naota.stats.account';
	var account = readStored(ACC_KEY) || '';

	function t(key, vars) {
		return window.t(key, vars);
	}

	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}

	function noIcon() {
		return '';
	}

	// Seconds in words: seconds under a minute, minutes under an hour, hours with one decimal above.
	function fmtWait(s) {
		if (s == null || isNaN(s)) return '-';
		if (s < 60) return t('ib.st_sec', { n: Math.round(s) });
		if (s < 3600) return t('ib.st_min', { n: Math.round(s / 60) });
		return t('ib.st_hour', { n: Math.round(s / 360) / 10 });
	}

	// Change against the period before. `lowerBetter`: for a wait, shorter is the good news.
	function delta(now, before, lowerBetter) {
		var comparable = before != null && now != null && before;
		if (!comparable) {
			var fresh = before === 0 && !!now;
			return { text: before === 0 && now ? t('ib.st_new') : '', good: null, fresh: fresh };
		}
		var percent = Math.round(((now - before) / before) * 100);
		if (!percent) return { text: t('ib.st_same'), good: null };
		return {
			text: (percent > 0 ? '+' : '') + percent + '%',
			good: lowerBetter ? percent < 0 : percent > 0,
		};
	}

	// Minutes the owner did not spend typing: one per answer the A.I. sent. An estimate, as the page's note says.
	var MIN_PER_ANSWER = 1;

	function savedText(ai) {
		var minutes = Math.max(0, Number(ai) || 0) * MIN_PER_ANSWER;
		if (minutes < 60) return t('ib.st_min', { n: minutes });
		return t('ib.st_hour', { n: Math.round(minutes / 6) / 10 });
	}

	function fmtNum(n) {
		return Number(n || 0).toLocaleString('vi-VN');
	}

	// "+12% vs the period before", or only "nothing the period before" (never "... vs the period before" twice).
	function vsText(change) {
		return change.fresh ? change.text : t('ib.st_vs', { d: change.text });
	}

	// The A.I.'s share of all answers in whole percent, 0 when nobody answered.
	function shareOf(ai, human) {
		var fromAi = Number(ai) || 0;
		var total = fromAi + (Number(human) || 0);
		return total ? Math.round((fromAi / total) * 100) : 0;
	}

	function trendClass(change) {
		if (change.good === true) return ' up';
		return change.good === false ? ' down' : '';
	}

	// The band on top: what the chatbot did for the owner in the period, in three numbers.
	function heroHtml(d, icon) {
		var draw = icon || noIcon;
		var now = d.now || {};
		var before = d.before || {};
		var ai = Number(now.ai) || 0;
		var change = delta(ai, Number(before.ai) || 0, false);
		var title = ai ? t('ib.st_hero', { ai: fmtNum(ai) }) : t('ib.st_hero_none');
		var trend = change.text
			? '<span class="st-d' + trendClass(change) + '">' + esc(vsText(change)) + '</span>'
			: '';
		var figure = function (value, labelKey) {
			return '<div><b>' + value + '</b><span>' + esc(t(labelKey)) + '</span></div>';
		};
		return (
			'<section class="st-hero"><div class="st-hero-h"><span class="st-hero-ic">' +
			draw('sparkles') +
			'</span><span class="st-hero-tt"><b>' +
			esc(title) +
			'</b>' +
			trend +
			'</span></div><div class="st-hero-k">' +
			figure(shareOf(ai, Number(now.human) || 0) + '%', 'ib.st_share_l') +
			figure(esc(savedText(ai)), 'ib.st_saved_l') +
			figure(esc(fmtNum(now.ai_rest)), 'ib.st_rest_l') +
			'</div></section>'
		);
	}

	// Four tiles: customers served (and how many are new), how soon the first answer comes (A.I. against the owner),
	// what the owner answered personally, and the chats waiting for the owner right now (opens the Needs you list).
	function tilesHtml(d, icon) {
		var draw = icon || noIcon;
		var now = d.now || {};
		var before = d.before || {};
		var tile = function (iconName, key, value, sub, extraClass, attrs) {
			return (
				'<div class="st-tile' +
				(extraClass || '') +
				'"' +
				(attrs || '') +
				'><span class="st-k">' +
				draw(iconName) +
				' ' +
				esc(t(key)) +
				'</span><span class="st-v">' +
				value +
				'</span>' +
				(sub || '') +
				'</div>'
			);
		};
		var note = function (text) {
			return '<span class="st-d">' + esc(text) + '</span>';
		};
		var ownChange = delta(Number(now.human) || 0, Number(before.human) || 0, false);
		var speed =
			'<span class="st-sp"><span class="st-sp-ai">' +
			esc(t('ib.st_speed_ai', { t: fmtWait(now.wait_ai) })) +
			'</span><span class="st-sp-you">' +
			esc(t('ib.st_speed_you', { t: fmtWait(now.wait_human) })) +
			'</span></span>';
		return (
			tile(
				'users',
				'ib.st_chats',
				esc(fmtNum(now.chats)),
				now.new_chats ? note(t('ib.st_new_chats', { n: fmtNum(now.new_chats) })) : '',
			) +
			tile('zap', 'ib.st_speed', speed, '', ' st-speed') +
			tile(
				'hand',
				'ib.st_you',
				esc(fmtNum(now.human)),
				ownChange.text ? note(vsText(ownChange)) : '',
			) +
			tile(
				'inbox',
				'ib.st_needs',
				esc(fmtNum(d.needs_you)),
				'',
				d.needs_you ? ' st-go' : '',
				' role="button" tabindex="0" data-go="you"',
			)
		);
	}

	function panel(extraClass, heading, inner) {
		return (
			'<section class="st-panel' + extraClass + '"><h3>' + heading + '</h3>' + inner + '</section>'
		);
	}

	function hint(text) {
		return '<p class="ib-hint">' + esc(text) + '</p>';
	}

	// The owner's rest hours, drawn in the A.I.'s colour: 21:00 to 07:00.
	function isRestHour(hour) {
		return hour >= 21 || hour < 7;
	}

	// Customer messages per hour of the day: 24 columns, rest hours marked, the busiest hour named above the chart.
	function hoursHtml(hours) {
		var perHour = hours && hours.length === 24 ? hours : [];
		var top = perHour.reduce(function (best, v) {
			return Math.max(best, v || 0);
		}, 0);
		var title = esc(t('ib.st_hours'));
		if (!top) return panel(' st-hours', title, hint(t('ib.st_empty')));
		var peak = perHour.indexOf(top);
		var columns = perHour
			.map(function (v, hour) {
				var cls = 'st-col' + (isRestHour(hour) ? ' rest' : '') + (hour === peak ? ' peak' : '');
				var height = v ? Math.max(4, Math.round((v / top) * 100)) : 0;
				var tip = esc(t('ib.st_hour_t', { h: hour, n: v || 0 }));
				return (
					'<span class="' +
					cls +
					'" title="' +
					tip +
					'"><span style="height:' +
					height +
					'%"></span></span>'
				);
			})
			.join('');
		return panel(
			' st-hours',
			title + '<small>' + esc(t('ib.st_peak', { a: peak, b: (peak + 1) % 24 })) + '</small>',
			'<div class="st-cols" role="img" aria-label="' +
				title +
				'">' +
				columns +
				'</div>' +
				'<div class="st-cols-x" aria-hidden="true"><span>0h</span><span>6h</span><span>12h</span>' +
				'<span>18h</span><span>23h</span></div>' +
				'<p class="st-legend"><span class="st-lg rest"></span>' +
				esc(t('ib.st_rest_lg')) +
				'</p>',
		);
	}

	function nameCell(row) {
		return '<span class="st-nm">' + (row.logo || '') + '<span>' + esc(row.label) + '</span></span>';
	}

	// `rows`: [{label, logo, value, title}] sorted by value. One series, one hue, the value written at the bar's end.
	function barsHtml(title, rows, empty) {
		var top = rows.reduce(function (best, row) {
			return Math.max(best, row.value);
		}, 0);
		var lines = rows.map(function (row) {
			var width = top ? Math.max(2, Math.round((row.value / top) * 100)) : 0;
			return (
				'<div class="st-row" title="' +
				esc(row.title || '') +
				'">' +
				nameCell(row) +
				'<span class="st-track"><span class="st-fill" style="width:' +
				width +
				'%"></span></span>' +
				'<span class="st-num">' +
				esc(row.value) +
				'</span></div>'
			);
		});
		return panel('', esc(title), rows.length ? lines.join('') : hint(empty));
	}

	// Per account: A.I. and hand replies as one two-colour bar, the A.I. share at the end. `rows`: [{label, logo, ai,
	// human, title}], most answers first.
	function accountsHtml(rows) {
		var top = rows.reduce(function (best, row) {
			return Math.max(best, (row.ai || 0) + (row.human || 0));
		}, 0);
		var widthOf = function (n) {
			return top ? Math.round((n / top) * 100) : 0;
		};
		var lines = rows.map(function (row) {
			var ai = row.ai || 0;
			var hand = row.human || 0;
			return (
				'<div class="st-acc" title="' +
				esc(row.title || '') +
				'"><div class="st-acc-h">' +
				nameCell(row) +
				'<b>' +
				shareOf(ai, hand) +
				'%</b></div><span class="st-track st-split">' +
				'<span class="st-fill" style="width:' +
				widthOf(ai) +
				'%"></span>' +
				'<span class="st-fill hu" style="width:' +
				widthOf(hand) +
				'%"></span></span>' +
				'<span class="st-acc-n">' +
				esc(t('ib.st_acc_n', { ai: fmtNum(ai), you: fmtNum(hand) })) +
				'</span></div>'
			);
		});
		var legend =
			'<p class="st-legend"><span class="st-lg"></span>' +
			esc(t('ib.st_lg_ai')) +
			'<span class="st-lg hu"></span>' +
			esc(t('ib.st_lg_hand')) +
			'</p>';
		var inner = rows.length ? lines.join('') + legend : hint(t('ib.st_empty'));
		return panel(' st-accs', esc(t('ib.st_by_acc')), inner);
	}

	// The account picker: every account the inbox knows, with "every account" first. Nothing to pick with one.
	function accountPickerHtml(accounts, cur) {
		if (!accounts || accounts.length < 2) return '';
		var options = accounts.map(function (a) {
			return (
				'<option value="' +
				esc(a.id) +
				'"' +
				(a.id === cur ? ' selected' : '') +
				'>' +
				esc(a.name || a.id) +
				'</option>'
			);
		});
		return '<option value="">' + esc(t('ib.st_acc_all')) + '</option>' + options.join('');
	}

	// The one-tap morning report (morning_report.py): a box to tick, the send time, "Send now", and the explanation
	// behind the (i). `st` is GET /conversations/morning-report: {on, at, pos, allowed, zalo, zalo_ready, zalo_why}.
	// `pos` adds yesterday's POS sales (a second box, off by default, shown once the report is on). `zalo` sends a copy
	// to the owner's own Zalo (a third box, off by default); `zalo_ready` and `zalo_why` tell whether the owner's Zalo
	// bot can reach them, the reason shown as the box's title.
	function morningHtml(st) {
		st = st || {};
		var tip = window.NaotaInfo;
		var blocked = st.allowed === false;
		var hiddenWhenOff = st.on ? '' : ' hidden';
		var checked = function (on) {
			return on ? ' checked' : '';
		};
		var explanation =
			esc(t('ib.mr_info')) +
			'<br><br>' +
			esc(t('ib.mr_pos_info')) +
			'<br><br>' +
			esc(t('ib.mr_zalo_info'));
		var about = tip
			? tip.btn(t('info.more')) + tip.body(explanation)
			: '<span class="info-body">' + explanation + '</span>';
		return (
			'<span class="st-mr"><label class="st-mr-on"' +
			(blocked ? ' title="' + esc(t('ib.st_mr_blocked')) + '"' : '') +
			'><input type="checkbox" class="st-mr-cb"' +
			checked(st.on) +
			(blocked ? ' disabled' : '') +
			'> <b>' +
			esc(t('ib.st_mr_on')) +
			'</b></label>' +
			'<input type="time" class="st-mr-at" value="' +
			esc(st.at || '07:00') +
			'" min="04:00" max="11:59" aria-label="' +
			esc(t('ib.st_mr_at')) +
			'"' +
			hiddenWhenOff +
			'>' +
			'<label class="st-mr-pos"' +
			hiddenWhenOff +
			'><input type="checkbox" class="st-mr-pos-cb"' +
			checked(st.pos) +
			'> ' +
			esc(t('ib.st_mr_pos')) +
			'</label>' +
			'<label class="st-mr-zalo"' +
			hiddenWhenOff +
			(st.zalo_why ? ' title="' + esc(st.zalo_why) + '"' : '') +
			'><input type="checkbox" class="st-mr-zalo-cb"' +
			checked(st.zalo) +
			(st.zalo_ready === false && !st.zalo ? ' disabled' : '') +
			'> ' +
			esc(t('ib.st_mr_zalo')) +
			'</label>' +
			'<button type="button" class="st-mr-send">' +
			esc(t('ib.st_mr_send')) +
			'</button>' +
			about +
			'</span>'
		);
	}

	var MORNING_URL = '/conversations/morning-report';

	// The toast after a save, about the one setting that changed.
	function savedToast(fields, r) {
		if ('zalo' in fields) {
			if (!r.zalo) return t('ib.st_mr_zalo_off');
			return r.zalo_ready === false ? r.zalo_why : t('ib.st_mr_zalo_on');
		}
		if ('pos' in fields) return r.pos ? t('ib.st_mr_pos_on') : t('ib.st_mr_pos_off');
		return r.on ? t('ib.st_mr_saved_on', { at: r.at }) : t('ib.st_mr_saved_off');
	}

	function sentToast(r) {
		var zalo = r && r.zalo;
		if (!zalo) return t('ib.st_mr_sent');
		return zalo.sent
			? t('ib.st_mr_sent_zalo')
			: t('ib.st_mr_sent_nozalo', { why: zalo.error || '' });
	}

	async function loadMorning() {
		var box = tabBody && tabBody.querySelector('.st-mr-box');
		if (!box) return;
		var st;
		try {
			st = await inbox.api(MORNING_URL);
		} catch (e) {
			box.innerHTML = '';
			return;
		}
		box.innerHTML = morningHtml(st);
		var cb = box.querySelector('.st-mr-cb');
		var at = box.querySelector('.st-mr-at');
		var send = box.querySelector('.st-mr-send');
		var posBox = box.querySelector('.st-mr-pos');
		var posCb = box.querySelector('.st-mr-pos-cb');
		var zBox = box.querySelector('.st-mr-zalo');
		var zCb = box.querySelector('.st-mr-zalo-cb');
		// Show what the server kept, which may differ from what was sent.
		function apply(r) {
			cb.checked = !!r.on;
			at.value = r.at || '07:00';
			at.hidden = !r.on;
			posCb.checked = !!r.pos;
			posBox.hidden = !r.on;
			zCb.checked = !!r.zalo;
			zBox.hidden = !r.on;
			zCb.disabled = r.zalo_ready === false && !r.zalo;
			if (r.zalo_why) zBox.title = r.zalo_why;
			else zBox.removeAttribute('title');
		}
		async function save(fields) {
			try {
				var body = inbox.fd(Object.assign({ action: 'save' }, fields));
				var r = await inbox.api(MORNING_URL, { method: 'POST', body: body });
				apply(r);
				inbox.toast(savedToast(fields, r));
			} catch (e) {
				inbox.toast(e.message);
			}
		}
		var flag = function (input) {
			return input.checked ? '1' : '0';
		};
		cb.onchange = function () {
			save({ on: flag(cb), at: at.value });
		};
		at.onchange = function () {
			if (at.value) save({ at: at.value });
		};
		posCb.onchange = function () {
			save({ pos: flag(posCb) });
		};
		zCb.onchange = function () {
			save({ zalo: flag(zCb) });
		};
		send.onclick = async function () {
			send.disabled = true;
			try {
				var r = await inbox.api(MORNING_URL, {
					method: 'POST',
					body: inbox.fd({ action: 'send' }),
				});
				inbox.toast(sentToast(r));
			} catch (e) {
				inbox.toast(e.message);
			}
			send.disabled = false;
		};
	}

	function goTarget(e) {
		return e.target.closest && e.target.closest('[data-go]');
	}

	function render(body, ctx) {
		inbox = ctx;
		tabBody = body;
		body.innerHTML =
			'<div class="ib-v5 st-wrap"><div class="st-bar"><button type="button" class="st-range" ' +
			'aria-haspopup="dialog" aria-label="' +
			esc(t('ib.st_period')) +
			'"></button>' +
			'<select class="st-accsel" aria-label="' +
			esc(t('ib.st_acc_pick')) +
			'" hidden></select>' +
			'<span class="st-dates"></span><span class="st-mr-box"></span></div>' +
			'<div class="st-body"><div class="ht-empty">' +
			esc(t('common.loading')) +
			'</div></div></div>';
		var rangeBtn = body.querySelector('.st-range');
		rangeBtn.onclick = function () {
			if (!window.NaotaDateRange) return;
			window.NaotaDateRange.open(rangeBtn, period, function (picked) {
				period = picked || { preset: 'd7' };
				writeStored(KEY, JSON.stringify(period));
				load();
			});
		};
		var accountSel = body.querySelector('.st-accsel');
		accountSel.onchange = function () {
			account = accountSel.value || '';
			writeStored(ACC_KEY, account);
			load();
		};
		// The "waiting for you" tile opens the Needs you list, by mouse or by keyboard.
		body.addEventListener('click', function (e) {
			var tile = goTarget(e);
			if (tile) inbox.goWho(tile.dataset.go);
		});
		body.addEventListener('keydown', function (e) {
			var tile = goTarget(e);
			if (!tile || (e.key !== 'Enter' && e.key !== ' ')) return;
			e.preventDefault();
			inbox.goWho(tile.dataset.go);
		});
		load();
		loadMorning();
	}

	function insightsUrl(days) {
		var range = days ? 'from=' + days.from + '&to=' + days.to : 'days=7';
		return (
			'/conversations/insights?' +
			range +
			(account ? '&account=' + encodeURIComponent(account) : '')
		);
	}

	async function load() {
		if (!tabBody) return;
		var picker = window.NaotaDateRange;
		var days = picker ? picker.dates(period) : null;
		var rangeBtn = tabBody.querySelector('.st-range');
		var datesBox = tabBody.querySelector('.st-dates');
		if (rangeBtn) {
			var label = picker ? picker.label(period) : t('ib.st_period');
			rangeBtn.innerHTML =
				inbox.ic('calendar') + ' <span>' + esc(label) + '</span> ' + inbox.ic('chevron-down');
		}
		if (datesBox) {
			datesBox.textContent =
				days && period.preset ? picker.label({ from: days.from, to: days.to }) : '';
		}
		try {
			insights = await inbox.api(insightsUrl(days));
			loadError = '';
			// An account that no longer exists falls back to every account, as the server already did.
			if (account && insights && insights.account !== account) {
				account = '';
				writeStored(ACC_KEY, null);
			}
			var accountSel = tabBody.querySelector('.st-accsel');
			if (accountSel) {
				accountSel.innerHTML = accountPickerHtml(insights.accounts, account);
				accountSel.hidden = !accountSel.innerHTML;
			}
		} catch (e) {
			loadError = e.message;
		}
		paint();
	}

	// Rows for accountsHtml: accounts with at least one answer, most answers first.
	function accountRows(d, now) {
		var known = {};
		(d.accounts || []).forEach(function (a) {
			known[a.id] = a;
		});
		var counts = now.by_account || {};
		return Object.keys(counts)
			.map(function (key) {
				var c = counts[key];
				var meta = known[key] || {};
				return {
					label: meta.name || key,
					logo: inbox.logo(meta.channel || key.split(':')[0], '18px'),
					ai: c.ai || 0,
					human: c.human || 0,
					title: t('ib.st_ch_t', { ai: c.ai || 0, you: c.human || 0, kh: c.customer || 0 }),
				};
			})
			.filter(function (row) {
				return row.ai || row.human;
			})
			.sort(function (x, y) {
				return y.ai + y.human - (x.ai + x.human);
			});
	}

	// Rows for barsHtml: A.I. answers per bot, most first.
	function botRows(d, now, before) {
		var counts = now.by_bot || {};
		var earlier = before.by_bot || {};
		return Object.keys(counts)
			.map(function (key) {
				return {
					label: (d.bot_names || {})[key] || key,
					value: counts[key],
					title: t('ib.st_bot_t', { n: counts[key], b: earlier[key] || 0 }),
				};
			})
			.sort(function (x, y) {
				return y.value - x.value;
			});
	}

	function paint() {
		var box = tabBody && tabBody.querySelector('.st-body');
		if (!box) return;
		if (loadError) {
			box.innerHTML =
				'<div class="ht-empty">' + esc(t('ht.loi_tai')) + ' ' + esc(loadError) + '</div>';
			return;
		}
		var d = insights || {};
		var now = d.now || {};
		var accs = accountRows(d, now);
		box.innerHTML =
			heroHtml(d, inbox.ic) +
			'<div class="st-tiles">' +
			tilesHtml(d, inbox.ic) +
			'</div>' +
			hoursHtml(now.hours) +
			'<div class="st-panels">' +
			accountsHtml(accs) +
			barsHtml(t('ib.st_by_bot'), botRows(d, now, d.before || {}), t('ib.st_empty')) +
			'</div>' +
			hint(t('ib.st_note') + ' ' + t('ib.st_est'));
	}

	window.NaotaInboxStats = {
		render: render,
		heroHtml: heroHtml,
		tilesHtml: tilesHtml,
		hoursHtml: hoursHtml,
		barsHtml: barsHtml,
		fmtWait: fmtWait,
		delta: delta,
		savedText: savedText,
		accountsHtml: accountsHtml,
		accountPickerHtml: accountPickerHtml,
		shareOf: shareOf,
		vsText: vsText,
		morningHtml: morningHtml,
	};
})();
