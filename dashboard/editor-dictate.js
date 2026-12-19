/* editor-dictate.js: a microphone button for the file editors; what you say appears at the cursor.

   Why: retyping an email draft by hand is slow, so the editor gets the same "talk instead of type" mic the chat box
   already has. No second recognizer lives here. The speech side is dictate.js (Web Speech for the live text, the
   server ear once recording stops, then POST /stt/fix rewrites the sentence with its context); this file only puts
   the resulting words into an editor.

   - Rendered (WYSIWYG) editor: the words are inserted at the caret inside a marked span while you speak (live on a
     computer, all at the end on a phone, the same as the chat). When recording ends the span turns into plain text.
   - Plain textarea (source view, .txt and other text files): the same thing, using the selection offsets.
   - While recording the editor is read-only, so nothing typed can land in the middle of the dictated words.
   - No X button: pressing the mic a second time stops and keeps what was said. Recording is capped at five
     minutes, like the chat.

   insertPlain has no side effects, which lets the node tests call it. */
(function () {
	'use strict';

	var RECORD_LIMIT_MS = 300000;
	var NOTE_MS = 2500;
	var ERROR_NOTE_MS = 6000;
	var CONTEXT_LINES = 4;
	var CONTEXT_LINE_CHARS = 300;
	var hasWindow = typeof window !== 'undefined';

	function label(key) {
		return hasWindow && window.t ? window.t(key) : key;
	}
	function iconHtml(name) {
		return hasWindow && window.ic ? window.ic(name) : '';
	}
	function asText(value) {
		return String(value == null ? '' : value);
	}

	// The textarea text once `spoken` sits between `before` and `after`, with a single space added on whichever side
	// the words would otherwise run together. Gives {value, caret}.
	function insertPlain(before, spoken, after) {
		var left = asText(before);
		var right = asText(after);
		var words = asText(spoken).trim();
		if (words === '') return { value: left + right, caret: left.length };
		var needsGapBefore = left !== '' && !/\s$/.test(left);
		var upToCaret = (needsGapBefore ? left + ' ' : left) + words;
		var needsGapAfter = right !== '' && !/^[\s.,!?;:)]/.test(right);
		return { value: upToCaret + (needsGapAfter ? ' ' + right : right), caret: upToCaret.length };
	}

	// The last few non-empty lines before the cursor, handed to the rewrite as context.
	function contextLines(text) {
		var lines = [];
		String(text || '')
			.split(/\n+/)
			.forEach(function (line) {
				var trimmed = line.trim();
				if (trimmed) lines.push(trimmed);
			});
		return lines.slice(-CONTEXT_LINES).map(function (line) {
			return line.length > CONTEXT_LINE_CHARS ? line.slice(-CONTEXT_LINE_CHARS) : line;
		});
	}

	var noteBox = null;
	var noteTimer = 0;
	// A small status bubble at the bottom of the page.
	function note(message, isError) {
		if (typeof document === 'undefined') return;
		if (noteBox === null) {
			noteBox = document.createElement('div');
			noteBox.className = 'ni-status';
			document.body.appendChild(noteBox);
		}
		noteBox.textContent = message;
		noteBox.className = isError ? 'ni-status show ni-err' : 'ni-status show';
		clearTimeout(noteTimer);
		noteTimer = setTimeout(hideNote, isError ? ERROR_NOTE_MS : NOTE_MS);
	}
	function hideNote() {
		if (noteBox) noteBox.className = 'ni-status';
	}

	// A space before the dictated words when the text before them does not end in whitespace.
	function spokenText(before, text) {
		if (!text) return '';
		var gap = before && !/\s$/.test(before) ? ' ' : '';
		return gap + String(text).trim();
	}

	// Fires an input event so autosave and the word count notice the change.
	function announceInput(node) {
		try {
			node.dispatchEvent(new Event('input', { bubbles: true }));
		} catch (err) {
			/* very old browser */
		}
	}

	var ICON_FOR = { idle: 'mic', transcribing: 'loader' };
	var TITLE_FOR = { idle: 'dict.btn', transcribing: 'dict.busy' };

	// opts: host (the button goes here, in front of .ne-count when present), target() -> {kind: "wys"|"ta", el} for
	// the box in use right now, onChange() once the words are in (autosave, word count). Gives {button, stop, destroy}.
	function attach(opts) {
		var speech = hasWindow && window.NaotaDictate;
		var button = document.createElement('button');
		button.type = 'button';
		button.className = 'ne-mic';
		var phase = 'idle';
		var session = null;
		var transcript = '';
		var place = null;
		var capTimer = 0;

		function render() {
			var title = label(TITLE_FOR[phase] || 'dict.stop');
			button.classList.toggle('is-rec', phase === 'listening');
			button.disabled = phase === 'transcribing';
			button.innerHTML = iconHtml(ICON_FOR[phase] || 'square');
			button.title = title;
			button.setAttribute('aria-label', title);
			button.setAttribute('aria-pressed', String(phase !== 'idle'));
		}

		function textareaPlace(area) {
			var from = area.selectionStart;
			var to = area.selectionEnd;
			if (from == null) {
				from = area.value.length;
				to = from;
			}
			var spot = { kind: 'ta', el: area, ro: area.readOnly };
			spot.before = area.value.slice(0, from);
			spot.after = area.value.slice(to);
			return spot;
		}

		// The caret range inside `box`, or a fresh empty paragraph at its end when the caret is elsewhere.
		function caretRange(box) {
			var selection = window.getSelection && window.getSelection();
			var inside =
				selection &&
				selection.rangeCount &&
				box.contains(selection.getRangeAt(0).commonAncestorContainer);
			if (inside) return selection.getRangeAt(0).cloneRange();
			var para = document.createElement('p');
			box.appendChild(para);
			var fresh = document.createRange();
			fresh.setStart(para, 0);
			fresh.collapse(true);
			return fresh;
		}

		function richPlace(box) {
			var range = caretRange(box);
			range.deleteContents();
			var marker = document.createElement('span');
			marker.className = 'ne-dict-live';
			range.insertNode(marker);
			var leading = document.createRange();
			leading.setStart(box, 0);
			leading.setEndBefore(marker);
			var spot = { kind: 'wys', el: box, span: marker };
			spot.before = leading.toString();
			spot.ce = box.getAttribute('contenteditable');
			return spot;
		}

		// The spot the words will go to, decided when the button is pressed.
		function pickPlace() {
			var where = opts.target && opts.target();
			if (!where || !where.el) return null;
			return where.kind === 'ta' ? textareaPlace(where.el) : richPlace(where.el);
		}

		// Live preview of what has been heard so far.
		function preview(text) {
			if (place && place.kind === 'ta') {
				place.el.value = insertPlain(place.before, text, place.after).value;
			} else if (place && place.span.isConnected) {
				place.span.textContent = spokenText(place.before, text);
			}
		}

		function settleTextarea(spot, text) {
			var area = spot.el;
			area.readOnly = spot.ro;
			var merged = insertPlain(spot.before, text, spot.after);
			area.value = merged.value;
			try {
				area.focus();
				area.setSelectionRange(merged.caret, merged.caret);
			} catch (err) {
				/* focus is a nicety */
			}
			announceInput(area);
		}

		function settleRich(spot, text) {
			var box = spot.el;
			if (spot.ce == null) box.removeAttribute('contenteditable');
			else box.setAttribute('contenteditable', spot.ce);
			var marker = spot.span;
			if (!marker.isConnected) return;
			var plain = document.createTextNode(spokenText(spot.before, text));
			marker.parentNode.replaceChild(plain, marker);
			try {
				var after = document.createRange();
				after.setStartAfter(plain);
				after.collapse(true);
				var selection = window.getSelection();
				selection.removeAllRanges();
				selection.addRange(after);
				box.focus();
			} catch (err) {
				/* caret placement is a nicety */
			}
			announceInput(box);
		}

		// Recording is over: the final words become normal text and the editor accepts typing again.
		function finish(text) {
			var spot = place;
			place = null;
			if (spot === null) return;
			if (spot.kind === 'ta') settleTextarea(spot, text);
			else settleRich(spot, text);
			if (!opts.onChange) return;
			try {
				opts.onChange();
			} catch (err) {
				/* the words are already in */
			}
		}

		function failureKey(code) {
			var onIOS = !!(speech && speech.isIOS && speech.isIOS());
			if (code === 'denied') return onIOS ? 'dict.denied_ios' : 'dict.denied';
			if (code === 'service') return onIOS ? 'dict.service_ios' : 'dict.service';
			if (code === 'unsupported') return 'dict.unsupported';
			if (code !== 'nothing') return 'dict.failed';
			return speech && speech.nothingKey ? speech.nothingKey() : 'dict.nothing';
		}

		function lock(spot) {
			if (spot.kind === 'ta') spot.el.readOnly = true;
			else spot.el.setAttribute('contenteditable', 'false');
		}

		function begin() {
			if (!speech) {
				note(label('dict.unsupported'), true);
				return;
			}
			place = pickPlace();
			if (!place) return;
			lock(place);
			transcript = '';
			var showLive = !(speech.isPhoneUA && speech.isPhoneUA());
			var current = speech.create({
				context: function () {
					return contextLines(place ? place.before : '');
				},
				onText: function (text, isFinal) {
					if (session !== current) return;
					transcript = String(text || '');
					if (showLive && !isFinal && phase === 'listening') preview(transcript);
				},
				onState: function (next) {
					if (session !== current) return;
					var previous = phase;
					phase = next;
					render();
					if (next !== 'idle') return;
					clearTimeout(capTimer);
					session = null;
					if (previous !== 'idle') finish(transcript);
					transcript = '';
				},
				onError: function (code) {
					note(label(failureKey(code)), true);
				},
			});
			session = current;
			clearTimeout(capTimer);
			capTimer = setTimeout(function () {
				if (session === current) current.stop();
			}, RECORD_LIMIT_MS);
			current.start();
		}

		// Pressing the button must not move the caret out of the editor.
		button.onmousedown = function (event) {
			event.preventDefault();
		};
		button.onclick = function () {
			if (!session) begin();
			else if (phase === 'listening') session.stop();
		};
		render();

		var counter = opts.host ? opts.host.querySelector('.ne-count') : null;
		if (counter) opts.host.insertBefore(button, counter);
		else if (opts.host) opts.host.appendChild(button);

		function stop() {
			if (session) session.stop();
		}
		// The editor is closing: stop listening but keep whatever was heard.
		function destroy() {
			clearTimeout(capTimer);
			var active = session;
			session = null;
			try {
				if (active) active.cancel();
			} catch (err) {
				/* already stopped */
			}
			if (place) finish(transcript);
			phase = 'idle';
		}

		return { button: button, stop: stop, destroy: destroy };
	}

	var exported = { attach: attach, insertPlain: insertPlain, contextLines: contextLines };
	if (hasWindow) window.NaotaEditorDictate = exported;
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
