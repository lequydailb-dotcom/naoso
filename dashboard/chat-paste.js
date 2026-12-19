/* chat-paste.js - what happens when long text is pasted into a chat box.

   The main chat and the team chat used to turn every paste longer than 1,500 characters or 25 lines into a
   van-ban-dan-*.txt chip, without asking. A Vietnamese report reaches that size quickly, and then the owner could
   not see what had been pasted. Now a paste within INLINE_CHARS and INLINE_LINES lands as ordinary text. Only when
   it goes past either limit does a dialog show the full text and offer three choices: paste into the chat, attach
   it as a .txt, or cancel. Nothing gets converted behind the owner's back.

   app.js (main chat) and teams.js (team chat) both use it. The pure part (isLong) runs under node in
   tests/js/test_chat_paste.js. This file holds no em dash. */
(function (root) {
	'use strict';
	var INLINE_CHARS = 12000;
	var INLINE_LINES = 150;

	// English text used when the dictionary has no entry yet
	var FALLBACK = {
		'paste.title': 'Preview pasted text',
		'paste.note':
			'{chars} characters · {lines} lines. Paste it into the chat or attach it as a file. Nothing is cut.',
		'paste.preview': 'Full pasted text',
		'paste.cancel': 'Cancel',
		'paste.attach': 'Attach .txt',
		'paste.inline': 'Paste into chat',
	};

	function normalise(text) {
		return String(text == null ? '' : text).replace(/\r\n?/g, '\n');
	}
	function lineCount(text) {
		return normalise(text).split('\n').length;
	}
	function isLong(text) {
		var flat = normalise(text);
		if (flat.length > INLINE_CHARS) return true;
		return lineCount(flat) > INLINE_LINES;
	}

	function tr(key, vars) {
		if (typeof window !== 'undefined' && typeof window.t === 'function') {
			var said = window.t(key, vars);
			if (said && said !== key) return said;
		}
		return String(FALLBACK[key] || key).replace(/\{(\w+)\}/g, function (_, name) {
			return vars && vars[name] != null ? String(vars[name]) : '';
		});
	}

	function make(tag, className) {
		var node = document.createElement(tag);
		if (className) node.className = className;
		return node;
	}

	// Show all of the text and let the owner decide. onInline(text) or onFile(text) runs once the dialog has
	// closed; Cancel, Escape or a click outside the dialog closes it and changes nothing.
	function offer(text, onInline, onFile) {
		if (typeof document === 'undefined') return false;
		text = normalise(text);
		var returnFocus = document.activeElement;
		var layer = make('div', 'nt-paste-overlay');
		var dialog = make('div', 'nt-paste-dialog');
		dialog.setAttribute('role', 'dialog');
		dialog.setAttribute('aria-modal', 'true');
		dialog.setAttribute('aria-label', tr('paste.title'));
		var heading = make('h2');
		heading.textContent = tr('paste.title');
		var summary = make('p');
		summary.textContent = tr('paste.note', {
			chars: text.length.toLocaleString(),
			lines: lineCount(text).toLocaleString(),
		});
		// read-only textarea, so the text appears exactly as pasted and is never parsed as HTML
		var preview = make('textarea', 'nt-paste-preview');
		preview.value = text;
		preview.readOnly = true;
		preview.setAttribute('aria-label', tr('paste.preview'));
		var actions = make('div', 'nt-paste-actions');

		var dismiss = function () {
			document.removeEventListener('keydown', onKey, true);
			layer.remove();
			if (returnFocus && returnFocus.focus) returnFocus.focus();
		};
		var addButton = function (label, className, then) {
			var btn = make('button', className);
			btn.type = 'button';
			btn.textContent = label;
			btn.addEventListener('click', function () {
				dismiss();
				if (then) then(text);
			});
			actions.appendChild(btn);
			return btn;
		};
		// Tab and Shift+Tab wrap around inside the dialog
		var trapTab = function (e) {
			var stops = [preview].concat(Array.prototype.slice.call(actions.querySelectorAll('button')));
			var first = stops[0];
			var last = stops[stops.length - 1];
			var here = document.activeElement;
			var target = e.shiftKey ? (here === first ? last : null) : here === last ? first : null;
			if (!target) return;
			e.preventDefault();
			target.focus();
		};
		function onKey(e) {
			if (e.key === 'Escape') {
				e.preventDefault();
				e.stopPropagation();
				dismiss();
			} else if (e.key === 'Tab') {
				trapTab(e);
			}
		}
		addButton(tr('paste.cancel'), 'gcard-btn ghost', null);
		addButton(tr('paste.attach'), 'gcard-btn ghost', onFile);
		var pasteButton = addButton(tr('paste.inline'), 'gcard-btn', onInline);
		[heading, summary, preview, actions].forEach(function (part) {
			dialog.appendChild(part);
		});
		layer.appendChild(dialog);
		layer.addEventListener('click', function (e) {
			if (e.target === layer) dismiss();
		});
		document.body.appendChild(layer);
		document.addEventListener('keydown', onKey, true);
		pasteButton.focus();
		return true;
	}

	// Insert the text at the caret position the paste happened at, as the browser itself would have.
	function insertAt(input, range, value) {
		if (!input || !input.isConnected) return;
		input.focus();
		input.setRangeText(value, range.start, range.end, 'end');
		input.dispatchEvent(new Event('input', { bubbles: true }));
	}

	function twoDigits(n) {
		return String(n).padStart(2, '0');
	}

	// The File behind "Attach .txt", named as before: van-ban-dan-HHMMSS.txt.
	function textFile(text) {
		var now = new Date();
		var stamp =
			twoDigits(now.getHours()) + twoDigits(now.getMinutes()) + twoDigits(now.getSeconds());
		var body = new Blob([text], { type: 'text/plain' });
		return new File([body], 'van-ban-dan-' + stamp + '.txt', { type: 'text/plain' });
	}

	var api = {
		INLINE_CHARS: INLINE_CHARS,
		INLINE_LINES: INLINE_LINES,
		isLong: isLong,
		lineCount: lineCount,
		offer: offer,
		insertAt: insertAt,
		textFile: textFile,
	};
	if (root) root.NaotaPaste = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : null);
