/* chat-ask.js - the ask-back block with choices in the Naota chat.

   Naota may end an answer with a hidden block:
     <!-- NAOTA_ASK: {"question":"...","header":"...","options":[{"label":"..","desc":".."}]} -->
   This file takes the block out, draws a row of chips under the answer bubble and handles the clicks.
   Clicking a chip sends exactly that label, like any message the user would type.

   It follows the path the NAOTA_METRICS block already uses (app.js). It needs NO MCP hub and no engine, so it works
   on every brain through the system prompt alone.

   Safety: every piece of text in the block was written by the model, so all of it is escaped before going into HTML.
   Note: the em dash character must not appear anywhere here. */
(function () {
	'use strict';

	// Visible text comes from the dictionary. In a browser that is window.t (i18n/index.js loads before every module
	// like this one). Under node, where tests require() this file directly, `window` is NOT DECLARED, so reading
	// window.t throws a ReferenceError instead of giving undefined: it has to be checked with typeof. There vi.json is
	// read directly, so the function still returns real words rather than a bare key.
	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var template = require('./i18n/vi.json')[key] || key;
			return String(template).replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch (e) {
			return key;
		}
	}

	var ASK_RE = /<!--\s*NAOTA_ASK:\s*([\s\S]*?)\s*-->/;
	var MAX_OPTS = 4;
	var MAX_LABEL = 40;
	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}

	// Shorten a label to MAX_LABEL characters. The "…" is added only when something was really cut off (a label exactly
	// at the limit stays as it is, with no extra mark).
	function cut(value) {
		var text = String(value || '');
		if (text.length <= MAX_LABEL) return text;
		return text.slice(0, MAX_LABEL - 1) + '…';
	}

	function trimmed(value) {
		return String(value == null ? '' : value).trim();
	}

	function choices(block) {
		var listed = block && Array.isArray(block.options) ? block.options : [];
		return listed
			.filter(function (item) {
				return item && typeof item.label === 'string' && item.label.trim();
			})
			.slice(0, MAX_OPTS)
			.map(function (item) {
				return { label: cut(String(item.label).trim()), desc: trimmed(item.desc) };
			});
	}

	// Take the NAOTA_ASK block out of the text. `clean` ALWAYS comes back without it (even when its JSON is broken):
	// a malformed block must never swallow Naota's answer.
	//
	// Labels are cut HERE, at the data layer, not when drawing. The chip is what the user READS before clicking, the
	// last check before its text goes out as their message. Cutting only when drawing would make a click send the
	// uncut original, so a label past the limit would show one way and be sent another; hidden text (for example
	// produced by an injected source) could then slip out in the user's name without them ever seeing all of it.
	// Cutting here keeps what is shown and what is sent ALWAYS the same.
	function extract(text) {
		if (typeof text !== 'string') return { clean: '', ask: null };
		var found = text.match(ASK_RE);
		if (!found) return { clean: text, ask: null };
		var clean = text
			.replace(ASK_RE, '')
			.replace(/\n{3,}/g, '\n\n')
			.trim();
		var ask = null;
		try {
			var block = JSON.parse(found[1]);
			var options = choices(block);
			var question = block && typeof block.question === 'string' ? block.question.trim() : '';
			if (question && options.length) {
				ask = { question: question, header: trimmed(block && block.header), options: options };
			}
		} catch (e) {}
		return { clean: clean, ask: ask };
	}

	function chipHtml(option, index) {
		// The label was already cut in extract(), so the drawn text and the sent text are the same string; it is not
		// cut again here. desc becomes a second line inside the chip (a title shows only on hover, and phones have no
		// hover, so it used to be unreadable there).
		var detail = option.desc
			? '<span class="nt-ask-chip-desc">' + esc(option.desc) + '</span>'
			: '';
		return (
			'<button class="nt-ask-chip" type="button" data-i="' +
			index +
			'" title="' +
			esc(option.desc || option.label) +
			'"><span class="nt-ask-chip-label">' +
			esc(option.label) +
			'</span>' +
			detail +
			'</button>'
		);
	}

	// Draw the chip row at the end of the Naota message's .bubble.
	// live=false draws it already frozen (used when history is restored).
	function render(msgEl, ask, live) {
		if (!msgEl || !ask || !ask.options || !ask.options.length) return null;
		var host = msgEl.querySelector('.bubble') || msgEl;
		var previous = host.querySelector('.nt-ask');
		if (previous) previous.parentNode.removeChild(previous); // a re-render replaces the row instead of stacking
		var box = document.createElement('div');
		box.className = live ? 'nt-ask' : 'nt-ask nt-ask-done';
		var tag = ask.header ? '<span class="nt-ask-tag">' + esc(ask.header) + '</span>' : '';
		var other =
			'<button class="nt-ask-chip nt-ask-other" type="button" data-other="1">' +
			esc(tw('cask.other')) +
			'</button>';
		box.innerHTML =
			'<div class="nt-ask-q">' +
			tag +
			esc(ask.question) +
			'</div><div class="nt-ask-row">' +
			ask.options.map(chipHtml).join('') +
			other +
			'</div>';
		box._ask = ask; // kept to read the label on click (labels in here are already cut)
		host.appendChild(box);
		return box;
	}

	// Freeze every live chip row. Called when a new message goes out (a chip click or typed text): answering an old
	// question further up the history would derail the conversation.
	function freezeAll() {
		if (typeof document === 'undefined') return;
		var live = document.querySelectorAll('.nt-ask:not(.nt-ask-done)');
		Array.prototype.forEach.call(live, function (row) {
			row.classList.add('nt-ask-done');
		});
	}

	function onChipClick(e) {
		var chip = e.target.closest ? e.target.closest('.nt-ask-chip') : null;
		if (!chip) return;
		var box = chip.closest('.nt-ask');
		if (!box || box.classList.contains('nt-ask-done')) return; // history: a click does nothing
		e.preventDefault();
		if (chip.dataset.other) {
			// "Something else" means the user types; nothing is sent
			var input = document.getElementById('chatInput');
			if (input) input.focus();
			return;
		}
		var picked = box._ask && box._ask.options[+chip.dataset.i];
		if (!picked) return;
		chip.classList.add('nt-ask-picked'); // marked BEFORE sending: NaotaSend freezes the whole row
		if (typeof window.NaotaSend === 'function') window.NaotaSend(picked.label);
	}

	if (typeof document !== 'undefined') document.addEventListener('click', onChipClick);
	if (typeof window !== 'undefined') {
		window.NaotaAsk = { extract: extract, render: render, freezeAll: freezeAll };
	}
	if (typeof module !== 'undefined' && module.exports) {
		module.exports = { extract: extract, render: render };
	}
})();
