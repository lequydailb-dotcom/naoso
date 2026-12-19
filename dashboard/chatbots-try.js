// ============================================================
// Naota - the "Try bot" panel.
//
// The owner writes a message the way a customer would (in a private chat or a group) and sees what the bot WOULD
// do: answer or keep quiet, and why (through the same gate, reply judge and Agent a real message passes), plus the
// answer text and the documents behind it. Nothing reaches Zalo or Telegram and nothing is stored: see
// chatbot_runtime.try_message on the server. All visible text comes from the dictionary (keys `try.*`).
//
// chatbots.js calls it as window.NaotaTryBot.open(bot, { groups: bool }).
// ============================================================
(function () {
	'use strict';

	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return HTML_ESCAPES[ch];
		});
	}
	function fromHtml(markup) {
		var holder = document.createElement('div');
		holder.innerHTML = markup.trim();
		return holder.firstChild;
	}
	function say(key, vars) {
		return window.t(key, vars);
	}
	function icon(name) {
		return window.Icons ? window.Icons.ic(name) : '';
	}
	function infoHelper() {
		return typeof window !== 'undefined' && window.NaotaInfo;
	}
	// The (i) button from info-tip.js hides the explanation; with no helper loaded (Node tests) it shows open.
	function infoButton() {
		var helper = infoHelper();
		return helper ? helper.btn(say('info.more')) : '';
	}
	function infoPanel(markup) {
		var helper = infoHelper();
		return helper ? helper.body(markup) : '<div class="info-body">' + markup + '</div>';
	}

	// note code from the server -> dictionary key of its explanation
	var NOTE_KEYS = {
		readonly_tools: 'try.note_readonly',
		group_assumed_allowed: 'try.note_group',
		person_assumed_allowed: 'try.note_person',
		telegram_privacy: 'try.note_tg',
	};

	function fixed2(value) {
		return Number(value).toFixed(2);
	}

	function explain(result) {
		var policy = window.NaotaReplyPolicy;
		var label = result.stage === 'judge' && policy ? policy.codeLabel(result.code) : '';
		var text = [label, result.reason].filter(Boolean).join(': ');
		if (result.score == null) return text;
		var limit = result.threshold != null ? ' / ' + fixed2(result.threshold) : '';
		return text + ' (' + fixed2(result.score) + limit + ')';
	}

	function baseName(filePath) {
		return String(filePath || '')
			.split(/[\\/]/)
			.pop();
	}

	function verdictHtml(result) {
		var mood = 'circle-stop';
		var key = 'try.would_silent';
		if (result.would_reply) {
			mood = 'message-circle';
			key = 'try.would_reply';
		} else if (result.escalate) {
			mood = 'bell';
			key = 'try.would_escalate';
		}
		var tone = result.would_reply ? 'yes' : 'no';
		return (
			'<div class="cb-try-verdict ' +
			tone +
			'">' +
			icon(mood) +
			' <b>' +
			esc(say(key)) +
			'</b></div>'
		);
	}

	function noteHtml(code) {
		var warning = code === 'telegram_privacy';
		return (
			'<div class="cb-try-note' +
			(warning ? ' warn' : '') +
			'">' +
			icon(warning ? 'triangle-alert' : 'info') +
			'<span>' +
			esc(say(NOTE_KEYS[code])) +
			'</span></div>'
		);
	}

	function whyHtml(key, reason) {
		return '<div class="cb-try-why">' + esc(say(key, { why: reason })) + '</div>';
	}

	function renderResult(result) {
		if (!result.ok) {
			var message = esc(result.error || say('try.err'));
			return '<div class="cb-err">' + icon('triangle-alert') + ' ' + message + '</div>';
		}
		var parts = [verdictHtml(result)];
		var reason = explain(result);
		if (reason && !result.would_reply) parts.push(whyHtml('try.why', reason));
		if (result.would_reply && result.text) {
			parts.push('<div class="cb-try-ans">' + esc(result.text) + '</div>');
			if (reason && result.stage === 'answered' && result.score != null) {
				parts.push(whyHtml('try.judge_said', reason));
			}
		}
		var used = result.sources || [];
		if (used.length) {
			var list = used.map(baseName).join(', ');
			parts.push(
				'<div class="cb-try-src">' +
					icon('file-text') +
					' ' +
					esc(say('try.sources', { list: list })) +
					'</div>',
			);
		}
		(result.notes || []).forEach(function (code) {
			if (NOTE_KEYS[code]) parts.push(noteHtml(code));
		});
		return parts.join('');
	}

	function placeChoice(groups) {
		if (!groups) return '';
		return [
			'<div class="cb-try-where">',
			'<label><input type="radio" name="cbTryWhere" value="private" checked> ' +
				esc(say('try.private')) +
				'</label>',
			'<label><input type="radio" name="cbTryWhere" value="group"> ' +
				esc(say('try.group')) +
				'</label>',
			'</div>',
			'<label class="cb-try-tag" hidden><input type="checkbox" id="cbTryTag"> ' +
				esc(say('try.tagged')) +
				'</label>',
		].join('');
	}

	function panelHtml(bot, groups) {
		return [
			'<div class="cb-modal"><div class="cb-form cb-try-form">',
			'<h3>' + esc(say('try.title', { name: bot.name || '' })) + infoButton() + '</h3>',
			infoPanel(esc(say('try.hint'))),
			placeChoice(groups),
			'<textarea id="cbTryText" rows="3" maxlength="2000" placeholder="' +
				esc(say('try.ph')) +
				'"></textarea>',
			'<div class="cb-try-out" aria-live="polite"></div>',
			'<div class="cb-form-acts">',
			'<button class="s-btn-ghost" id="cbTryClose" type="button">' +
				esc(say('common.close')) +
				'</button>',
			'<button class="s-btn" id="cbTryGo" type="button">' +
				icon('play') +
				' ' +
				esc(say('try.go')) +
				'</button>',
			'</div></div></div>',
		].join('');
	}

	async function ask(bot, form) {
		try {
			var url = '/chatbots/' + encodeURIComponent(bot.id) + '/try';
			var response = await fetch(url, { method: 'POST', body: form });
			try {
				return await response.json();
			} catch (e) {
				return { ok: false, error: say('cb.loi_ma', { ma: response.status }) };
			}
		} catch (e) {
			return { ok: false, error: say('app.err_net') };
		}
	}

	function open(bot, opts) {
		var groups = !!(opts && opts.groups);
		var panel = fromHtml(panelHtml(bot, groups));
		document.body.appendChild(panel);
		var close = function () {
			if (panel.parentNode) panel.parentNode.removeChild(panel);
		};
		panel.onmousedown = function (e) {
			if (e.target === panel) close();
		};
		panel.querySelector('#cbTryClose').onclick = close;
		var input = panel.querySelector('#cbTryText');
		var output = panel.querySelector('.cb-try-out');
		var goButton = panel.querySelector('#cbTryGo');
		var tagRow = panel.querySelector('.cb-try-tag');
		var chatType = function () {
			var picked = panel.querySelector('input[name="cbTryWhere"]:checked');
			return picked ? picked.value : 'private';
		};
		panel.querySelectorAll('input[name="cbTryWhere"]').forEach(function (radio) {
			radio.onchange = function () {
				if (tagRow) tagRow.hidden = chatType() !== 'group';
			};
		});

		var running = false;
		async function run() {
			var text = input.value.trim();
			if (!text) {
				input.focus();
				return;
			}
			if (running) return;
			running = true;
			goButton.disabled = true;
			output.innerHTML = '<div class="cb-try-wait">' + esc(say('try.running')) + '</div>';
			var tagged = tagRow && !tagRow.hidden && panel.querySelector('#cbTryTag').checked;
			var form = new FormData();
			form.append('text', text);
			form.append('chat_type', chatType());
			form.append('mentioned', tagged ? '1' : '');
			var result = await ask(bot, form);
			output.innerHTML = renderResult(result || {});
			running = false;
			goButton.disabled = false;
		}
		goButton.onclick = run;
		input.addEventListener('keydown', function (e) {
			if (e.key !== 'Enter' || !(e.ctrlKey || e.metaKey)) return;
			e.preventDefault();
			run();
		});
		input.focus();
	}

	window.NaotaTryBot = { open: open };
})();
