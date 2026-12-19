/* Group chat judge: the screens.

   The judge has no settings of its own any more. Choosing "Auto-judge" under who the bot answers
   is enough: it picks how eager to be, whether to look things up or lean on its role, and learns
   from how the group reacts. The owner is left with two jobs, both on real data: press Right or
   Wrong on a decision, and press "Make bot owner" on one of their own messages so the bot takes
   their teaching.

   chatbots.js calls two pieces:
     - formHtml(): one explaining line in the bot FORM, visible only with "Auto-judge" chosen.
     - openPanel(bot): the "Judge" PANEL of a bot, with every recent decision (silent ones too),
       Right/Wrong buttons to teach it, learnt cases, lessons and a Forget all button. The bot
       card offers this panel for every bot (12/11/2026); `openPanel(bot, { idle: true, onEdit })`
       adds a top line saying the judge does not run for this bot, with a button to the bot form.

   Spec: bo-phan-xu-nhom. Every visible word comes from the dictionary (`rp.*` keys). Silence
   codes and labels map to full keys in the tables below; no key is glued together. */
(function () {
	'use strict';

	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}

	function nodeFrom(markup) {
		var holder = document.createElement('div');
		holder.innerHTML = markup.trim();
		return holder.firstChild;
	}

	function tt(key, vars) {
		return window.t(key, vars);
	}

	// The (i) helper of info-tip.js. Without it (node tests) explanations are drawn open.
	function infoHelper() {
		return typeof window !== 'undefined' && window.NaotaInfo;
	}

	function infoBtn() {
		var info = infoHelper();
		return info ? info.btn(tt('info.more')) : '';
	}

	function infoBody(markup) {
		var info = infoHelper();
		if (info) return info.body(markup);
		return '<div class="info-body">' + markup + '</div>';
	}

	function currentLocale() {
		var i18n = window.NaotaI18n;
		return (i18n && i18n.locale()) || 'vi-VN';
	}

	function whenText(seconds) {
		if (!seconds) return '';
		try {
			return new Date(seconds * 1000).toLocaleString(currentLocale());
		} catch (err) {
			return '';
		}
	}

	async function call(url, init) {
		var reply = await fetch(url, init || {});
		var body;
		try {
			body = await reply.json();
		} catch (err) {
			body = {};
		}
		var failed = !reply.ok || body.ok === false;
		if (failed) throw new Error((body && body.error) || tt('cb.loi_ma', { ma: reply.status }));
		return body;
	}

	function formOf(fields) {
		var form = new FormData();
		var source = fields || {};
		Object.keys(source).forEach(function (name) {
			var value = source[name];
			if (value !== null && value !== undefined) form.append(name, value);
		});
		return form;
	}

	function postForm(url, fields) {
		return call(url, { method: 'POST', body: formOf(fields) });
	}

	var SILENCE_LABELS = {
		no_signal: 'rp.code_no_signal',
		junk: 'rp.code_junk',
		addressed_other: 'rp.code_addressed_other',
		no_grounding: 'rp.code_no_grounding',
		rate_limited: 'rp.code_rate_limited',
		rate_limited_user: 'rp.code_rate_limited',
		just_spoke: 'rp.code_just_spoke',
		policy_error: 'rp.code_policy_error',
		owner_typing: 'rp.code_owner_typing',
		judge_silent: 'rp.code_judge_silent',
		below_threshold: 'rp.code_below_threshold',
		agent_silent: 'rp.code_agent_silent',
		taken_over: 'rp.code_taken_over',
	};
	var VERDICT_LABELS = {
		correct: 'rp.label_correct',
		missed: 'rp.label_missed',
		intruded: 'rp.label_intruded',
		taught: 'rp.label_taught',
	};
	var CASE_SOURCES = {
		auto: 'rp.source_auto',
		owner: 'rp.source_owner',
		bootstrap: 'rp.source_bootstrap',
	};

	// Readable name of a silence code, or the code itself when it is unknown. The inbox uses it
	// for its "Bot stayed silent: ..." line.
	function codeLabel(code) {
		var key = SILENCE_LABELS[code];
		if (key) return tt(key);
		return String(code || '');
	}

	// The single explaining line inside the bot form. chatbots.js shows or hides `#cbRpBox`
	// with the "Auto-judge" choice; only the name shows, the detail opens from (i).
	function formHtml() {
		var detail = infoBody(esc(tt('rp.auto_note')));
		return (
			'<div id="cbRpBox" class="cb-hint cb-rp-note" style="display:none">' +
			esc(tt('rp.menu')) +
			infoBtn() +
			detail +
			'</div>'
		);
	}

	// Short line for the bot card, empty when the bot is not in Auto-judge mode.
	function summary(b) {
		if (!b || b.reply_when !== 'auto') return '';
		return tt('rp.tt_on');
	}

	function chip(kind, text) {
		return '<span class="cb-rp-chip ' + kind + '">' + esc(text) + '</span>';
	}

	function verdictChip(spoke) {
		return chip(spoke ? 'ok' : 'off', tt(spoke ? 'rp.verdict_reply' : 'rp.verdict_silent'));
	}

	function twoDecimals(n) {
		return Number(n).toFixed(2);
	}

	function scoreText(row) {
		if (row.score == null) return '';
		var limit = row.threshold != null ? ' / ' + twoDecimals(row.threshold) : '';
		return twoDecimals(row.score) + limit;
	}

	function linkButton(cls, attrs, label) {
		return (
			'<button type="button" class="cb-rp-lnk ' + cls + '"' + attrs + '>' + esc(label) + '</button>'
		);
	}

	function thumbButtons(spoke) {
		var upTip = tt(spoke ? 'rp.thumb_up_reply' : 'rp.thumb_up_silent');
		var downTip = tt(spoke ? 'rp.thumb_down_reply' : 'rp.thumb_down_silent');
		return (
			' ' +
			linkButton('rp-thumb', ' data-t="up" title="' + esc(upTip) + '"', tt('rp.thumb_up')) +
			linkButton('rp-thumb', ' data-t="down" title="' + esc(downTip) + '"', tt('rp.thumb_down'))
		);
	}

	function caseRow(item) {
		var source = tt(CASE_SOURCES[item.source] || 'rp.source_auto');
		return (
			'<div class="cb-rp-row" data-case="' +
			item.id +
			'"><div class="cb-rp-h">' +
			verdictChip(item.correct_verdict === 'reply') +
			' ' +
			chip('', source) +
			' ' +
			linkButton('rp-case-del', '', tt('rp.case_del')) +
			'</div><div class="cb-rp-t">' +
			esc(item.text || '') +
			'</div></div>'
		);
	}

	function lessonItem(lesson) {
		return '<li>' + esc(lesson.text) + '</li>';
	}

	function section(titleKey, items, filled, emptyKey) {
		var head = '<div class="cb-sub">' + esc(tt(titleKey)) + '</div>';
		if (items.length) return head + filled(items);
		return head + '<div class="cb-hint">' + esc(tt(emptyKey)) + '</div>';
	}

	// The panel of one bot. `opts.idle`: the bot is not in Auto-judge mode, so the judge never
	// runs for it. `opts.onEdit`: opens the bot form.
	async function openPanel(bot, opts) {
		opts = opts || {};
		var box = nodeFrom(
			'<div class="cb-modal"><div class="cb-form cb-rp-form"><h3>' +
				esc(tt('rp.title', { name: bot.name })) +
				'</h3>' +
				'<div class="cb-rp-body"><div class="pg-loading">' +
				esc(tt('common.loading')) +
				'</div></div><div class="cb-form-acts">' +
				'<button class="s-btn-ghost" id="rpForget" type="button">' +
				esc(tt('rp.forget')) +
				'</button><button class="s-btn" id="rpClose" type="button">' +
				esc(tt('common.close')) +
				'</button></div></div></div>',
		);
		document.body.appendChild(box);
		var view = box.querySelector('.cb-rp-body');
		var base = '/chatbots/' + encodeURIComponent(bot.id) + '/reply-policy';
		var silentOnly = false;
		var data = null;

		function closePanel() {
			if (box.parentNode) box.parentNode.removeChild(box);
		}
		box.onmousedown = function (e) {
			if (e.target === box) closePanel();
		};
		box.querySelector('#rpClose').onclick = closePanel;

		async function reload() {
			var query = '?limit=100' + (silentOnly ? '&only_silent=true' : '');
			try {
				data = await call(base + query);
			} catch (err) {
				view.textContent = tt('rp.load_err') + ' ' + err.message;
				return;
			}
			render();
		}

		// The judge only works in groups for an Auto-judge bot. Say that first rather than show an
		// empty list nobody can explain; how to switch it on opens from (i).
		function idleHtml() {
			if (!opts.idle) return '';
			var editButton = opts.onEdit
				? '<button type="button" class="s-btn-ghost rp-edit">' +
					esc(tt('common.edit')) +
					'</button>'
				: '';
			var line = '<span>' + esc(tt('rp.idle')) + infoBtn() + '</span>' + editButton;
			return '<div class="cb-rp-idle">' + line + '</div>' + infoBody(esc(tt('rp.idle_h')));
		}

		// Bot owners (`trainer_ids`) are stored as sender ids only. Their names come from the
		// decisions on screen; an id with no recent message still shows, so it can be removed.
		function owners() {
			return (data.config && data.config.trainer_ids) || [];
		}

		function isOwner(senderId) {
			return owners().indexOf(senderId) !== -1;
		}

		function ownerName(senderId) {
			var match = (data.decisions || []).find(function (row) {
				return row.sender_id === senderId && row.sender;
			});
			return match ? match.sender : tt('rp.owner_unknown');
		}

		async function saveOwners(ids) {
			var policy = JSON.stringify({ trainer_ids: ids });
			await postForm('/chatbots/' + encodeURIComponent(bot.id) + '/update', {
				reply_policy: policy,
			});
			await reload();
		}

		function ownerEntry(senderId) {
			var removeTip =
				' data-sid="' + esc(senderId) + '" title="' + esc(tt('rp.owner_remove_tip')) + '"';
			return (
				'<span class="cb-rp-own">' +
				chip('ok', ownerName(senderId)) +
				' ' +
				linkButton('rp-unowner', removeTip, tt('rp.owner_remove')) +
				'</span>'
			);
		}

		// No owner yet: one open paragraph with the consequence and what to press. With owners: a
		// list and the note behind (i), because a phone has little room for text.
		function ownersBlock() {
			var ids = owners();
			var head =
				'<div class="cb-rp-owners"><div class="cb-sub">' +
				esc(tt('rp.owner_lb')) +
				(ids.length ? infoBtn() : '') +
				'</div>';
			var bodyHtml = ids.length
				? '<div class="cb-rp-ownlist">' +
					ids.map(ownerEntry).join('') +
					'</div>' +
					infoBody(esc(tt('rp.owner_h')))
				: '<div class="cb-hint">' + esc(tt('rp.owner_none')) + '</div>';
			return head + bodyHtml + '</div>';
		}

		function senderBits(row) {
			if (!row.sender_id) return '';
			if (isOwner(row.sender_id)) return ' ' + chip('ok', tt('rp.owner_badge'));
			var attrs =
				' data-sid="' + esc(row.sender_id) + '" title="' + esc(tt('rp.is_owner_tip')) + '"';
			return ' ' + linkButton('rp-owner', attrs, tt('rp.is_owner'));
		}

		function decisionRow(row) {
			var spoke = row.verdict === 'reply';
			var score = scoreText(row);
			var why = row.silence_code ? codeLabel(row.silence_code) : row.reason || '';
			var tag = '';
			if (row.label) {
				var tagKind = row.label === 'correct' ? 'ok' : 'warn';
				tag = ' ' + chip(tagKind, tt(VERDICT_LABELS[row.label] || 'rp.label_correct'));
			}
			var header =
				'<div class="cb-rp-h">' +
				verdictChip(spoke) +
				' <b>' +
				esc(row.sender || '') +
				'</b>' +
				senderBits(row) +
				' <span class="cb-rp-ts">' +
				esc(whenText(row.ts)) +
				'</span></div>';
			var meta =
				'<div class="cb-rp-m">' +
				esc(why) +
				(score ? ' · ' + esc(score) : '') +
				tag +
				(row.candidate ? thumbButtons(spoke) : '') +
				'</div>';
			return (
				'<div class="cb-rp-row" data-id="' +
				row.id +
				'">' +
				header +
				'<div class="cb-rp-t">' +
				esc(row.text || '') +
				'</div>' +
				meta +
				'</div>'
			);
		}

		function statsLine() {
			var counts = data.stats || {};
			var shown = {};
			['decisions', 'silent', 'labeled', 'cases', 'lessons'].forEach(function (name) {
				shown[name] = counts[name] || 0;
			});
			return '<div class="cb-sum">' + esc(tt('rp.stats', shown)) + '</div>';
		}

		function decisionsList() {
			var rows = data.decisions || [];
			var inner = rows.length
				? rows.map(decisionRow).join('')
				: '<div class="cb-empty">' +
					esc(opts.idle ? tt('rp.empty_idle') : tt('rp.empty')) +
					'</div>';
			return '<div class="cb-rp-list">' + inner + '</div>';
		}

		function rolePart() {
			if (!data.role_profile) return '';
			return (
				'<div class="cb-sub">' +
				esc(tt('rp.role_lb')) +
				'</div><pre class="cb-rp-pre">' +
				esc(data.role_profile) +
				'</pre>'
			);
		}

		// Wraps a click handler so a failed request ends in an alert, never an unhandled promise.
		function guarded(work) {
			return async function () {
				try {
					await work();
				} catch (err) {
					window.alert(err.message);
				}
			};
		}

		function onEach(selector, makeHandler) {
			view.querySelectorAll(selector).forEach(function (button) {
				button.onclick = guarded(function () {
					return makeHandler(button);
				});
			});
		}

		function wire() {
			var edit = view.querySelector('.rp-edit');
			if (edit)
				edit.onclick = function () {
					closePanel();
					opts.onEdit();
				};
			var toggle = view.querySelector('#rpSolo');
			if (toggle)
				toggle.onchange = function () {
					silentOnly = toggle.checked;
					reload();
				};
			onEach('.rp-thumb', async function (button) {
				var decisionId = button.closest('.cb-rp-row').dataset.id;
				await postForm(base + '/label', { decision_id: decisionId, thumb: button.dataset.t });
				await reload();
			});
			onEach('.rp-owner', function (button) {
				return saveOwners(owners().concat([button.dataset.sid]));
			});
			onEach('.rp-unowner', function (button) {
				var dropped = button.dataset.sid;
				return saveOwners(
					owners().filter(function (id) {
						return id !== dropped;
					}),
				);
			});
			onEach('.rp-case-del', async function (button) {
				var caseId = button.closest('.cb-rp-row').dataset['case'];
				await call(base + '/cases/' + encodeURIComponent(caseId) + '/delete', { method: 'POST' });
				await reload();
			});
		}

		function render() {
			var parts = [
				idleHtml(),
				statsLine(),
				// What Right and Wrong mean opens from (i) after the panel hint.
				'<div class="cb-hint">' + esc(tt('rp.panel_h')) + infoBtn() + '</div>',
				infoBody(esc(tt('rp.thumb_hint'))),
				ownersBlock(),
				'<label class="cb-rp-learn"><input type="checkbox" id="rpSolo"' +
					(silentOnly ? ' checked' : '') +
					'> ' +
					esc(tt('rp.only_silent')) +
					'</label>',
				decisionsList(),
				section(
					'rp.lessons',
					data.lessons || [],
					function (lessons) {
						return '<ul class="cb-rp-ul">' + lessons.map(lessonItem).join('') + '</ul>';
					},
					'rp.no_lessons',
				),
				section(
					'rp.cases',
					data.cases || [],
					function (cases) {
						return '<div class="cb-rp-list">' + cases.map(caseRow).join('') + '</div>';
					},
					'rp.no_cases',
				),
				rolePart(),
			];
			view.innerHTML = parts.join('');
			wire();
		}

		box.querySelector('#rpForget').onclick = guarded(async function () {
			if (!window.confirm(tt('rp.forget_confirm'))) return;
			await postForm(base + '/forget', {});
			await reload();
		});
		await reload();
	}

	window.NaotaReplyPolicy = {
		formHtml: formHtml,
		summary: summary,
		openPanel: openPanel,
		codeLabel: codeLabel,
	};
})();
