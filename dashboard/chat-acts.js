/* chat-acts.js - the small row of buttons under every message in the Naota chat.

   Each bubble has a row underneath. A USER message gets: time sent, rewind, quote, copy. A NAOTA
   message gets: time sent, quote, copy, pin to the table of contents, read aloud. The row is
   HIDDEN (opacity 0) and only shows on hover on a computer, or after tapping the message on a
   phone (.acts-on).

   This file holds only the PURE part (no real DOM needed) so node can test it:
     node dashboard/test_chat_acts.js
   The event wiring stays in app.js because it needs sendMessage / chatInput.

   Note: no em dash character anywhere. */
(function () {
	'use strict';

	// Day names by Date#getDay(), Sunday first.
	var WEEKDAY_KEYS = [
		'cact.thu_cn',
		'cact.thu_2',
		'cact.thu_3',
		'cact.thu_4',
		'cact.thu_5',
		'cact.thu_6',
		'cact.thu_7',
	];
	function inBrowser() {
		return typeof window !== 'undefined';
	}

	// Runs both in the browser and under node (the tests require it). Node has no window, hence
	// no ic(): an empty string keeps the logic testable without loading the icon layer. In the
	// browser icons.js is already loaded (index.html guarantees the order, a test watches it).
	var ic =
		inBrowser() && window.ic
			? window.ic
			: function () {
					return '';
				};

	// Visible words come from the dictionary: window.t in the browser (i18n/index.js loads first),
	// vi.json read directly under node so the node build still shows real words instead of bare
	// keys. Same reasoning as ic() above.
	function tw(key) {
		if (typeof window !== 'undefined' && window.t) return window.t(key);
		try {
			return require('./i18n/vi.json')[key] || key;
		} catch (e) {
			return key;
		}
	}

	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}

	function twoDigits(n) {
		return n < 10 ? '0' + n : String(n);
	}

	// Messages saved before this version carry no timestamp: return null so the time is HIDDEN.
	// Never fall back to the current time, that would be making the number up.
	function toDate(ts) {
		if (!ts) return null;
		var date = new Date(ts);
		return isNaN(date.getTime()) ? null : date;
	}

	function fmtTime(ts) {
		var date = toDate(ts);
		if (!date) return '';
		return twoDigits(date.getHours()) + ':' + twoDigits(date.getMinutes());
	}

	function fmtTimeFull(ts) {
		var date = toDate(ts);
		if (!date) return '';
		var day = [twoDigits(date.getDate()), twoDigits(date.getMonth() + 1), date.getFullYear()];
		return tw(WEEKDAY_KEYS[date.getDay()]) + ', ' + day.join('/') + ' ' + fmtTime(ts);
	}

	function actButton(act, titleKey, face) {
		return (
			'<button class="msg-act" type="button" data-act="' +
			act +
			'" title="' +
			esc(tw(titleKey)) +
			'">' +
			face +
			'</button>'
		);
	}

	// role: "user" | "naota".
	//
	// A NAOTA message keeps only time and copy among the basics. The "Answer the question above
	// again" button was REMOVED: it sat right next to copy, the most used action under an answer,
	// so one slip reran the whole turn, cost money and could lose the answer being read. To ask
	// again, type the question again or press "Rewind" on your own question bubble, still there.
	//
	// canResend=false when there is no TEXT to send again (an image-only message without words);
	// the rewind button is then left out instead of a button that does nothing. Leaving the
	// argument out still draws it, so older callers behave as before.
	function actsHtml(role, ts, canResend) {
		var isUser = role === 'user';
		var shown = fmtTime(ts);
		var parts = ['<div class="msg-acts">'];
		if (shown) {
			parts.push(
				'<span class="msg-time" title="' + esc(fmtTimeFull(ts)) + '">' + esc(shown) + '</span>',
			);
		}
		var hasText = canResend !== false;
		// "Send again" and "Edit" merged into ONE Rewind button: it removes this message and
		// everything below, puts the question back in the composer to edit or resend, and the
		// conversation continues from there. Resending is rewind and press send.
		if (hasText && isUser) parts.push(actButton('rewind', 'cact.rewind', '↺'));
		// Quote puts this passage above the composer to ask a follow-up without retyping. Both
		// sides have it, and a slip is harmless (it only adds a chip). An image-only user
		// message has no text to quote, so it goes, like rewind.
		if (hasText || !isUser) parts.push(actButton('quote', 'cact.quote', ic('quote')));
		parts.push(actButton('copy', 'cact.copy', '⧉'));
		// Under an answer: PIN to the chat's table of contents (the "≡ n/m" button) and a SPEAKER
		// to read it aloud. Pin only shows once the bubble has a message id (CSS
		// .msg-naota[data-mid]): an answer still streaming is not saved yet, so it cannot be
		// pinned.
		if (role === 'naota') {
			parts.push(actButton('pin', 'cact.pin', ic('pin')));
			parts.push(actButton('speak', 'cact.speak', ic('volume-2')));
		}
		parts.push('</div>');
		return parts.join('');
	}

	function isUserMsg(el) {
		if (!el || !el.classList) return false;
		return el.classList.contains('msg-user');
	}

	function pick(given, name) {
		if (given) return given;
		if (name === 'doc') return typeof document !== 'undefined' ? document : null;
		if (name === 'nav') return typeof navigator !== 'undefined' ? navigator : null;
		return inBrowser() ? window : {};
	}

	// Copy text to the clipboard; shared by the main chat, the Team chat and the code block Copy
	// button. The clipboard API needs a secure context, so on plain HTTP (a LAN, a VPS without
	// https) or with the permission blocked it falls back to a hidden textarea and execCommand.
	// Resolves true when copied and false when every way failed; never rejects. `env` (doc, nav,
	// win) is for tests only.
	function copy(text, env) {
		var given = env || {};
		var doc = pick(given.doc, 'doc');
		var nav = pick(given.nav, 'nav');
		var win = pick(given.win, 'win');
		var value = String(text == null ? '' : text);
		function viaTextarea() {
			if (!doc || !doc.body) return false;
			var area = doc.createElement('textarea');
			area.value = value;
			area.style.cssText = 'position:fixed;opacity:0';
			doc.body.appendChild(area);
			area.select();
			var done;
			try {
				done = doc.execCommand('copy') !== false;
			} catch (e) {
				done = false;
			}
			area.remove();
			return done;
		}
		try {
			var clip = nav && nav.clipboard;
			if (clip && clip.writeText && win.isSecureContext) {
				return Promise.resolve(clip.writeText(value)).then(function () {
					return true;
				}, viaTextarea);
			}
		} catch (e) {
			// fall through to the textarea
		}
		return Promise.resolve().then(viaTextarea);
	}

	// Enter in a chat composer, shared by the main chat and the Team chat.
	//  - A Vietnamese IME (or any IME) can fire keydown Enter before compositionend; sending and
	//    clearing the box then lets the browser commit the composed letters into the empty box.
	//    Some browsers report isComposing unreliably, so callers also track compositionstart and
	//    compositionend themselves (trackComposition) and pass that flag.
	//  - On a touch screen (the MAIN pointer is a finger) Enter stays a new line like every
	//    messaging app: an on-screen keyboard has no Shift+Enter, so sending on Enter would make
	//    multi-line messages impossible. Judged by pointer: coarse rather than screen width, so a
	//    touch laptop with a mouse still sends on Enter.
	//  - On a computer Shift+Enter is a new line.
	// `win` is for tests only.
	function touchMain(win) {
		var view = win || (inBrowser() ? window : null);
		try {
			if (!view || !view.matchMedia) return false;
			return !!view.matchMedia('(pointer: coarse)').matches;
		} catch (e) {
			return false;
		}
	}
	function enterSends(e, composing, win) {
		if (!e || composing) return false;
		if (e.isComposing || e.keyCode === 229) return false;
		if (e.key !== 'Enter' || e.shiftKey) return false;
		return !touchMain(win);
	}
	// Follows compositionstart/compositionend on `root` (the input itself, or a container whose
	// inputs are redrawn: the events bubble). Returns a function telling whether an IME
	// composition is in progress.
	function trackComposition(root) {
		var composing = false;
		if (root && root.addEventListener) {
			root.addEventListener('compositionstart', function () {
				composing = true;
			});
			root.addEventListener('compositionend', function () {
				composing = false;
			});
		}
		return function () {
			return composing;
		};
	}

	// What the user selected INSIDE `el` (a chat message), trimmed; "" when nothing is selected
	// there. Quoting a message with part of it selected quotes only that part (main and Team
	// chat). `win` is for tests only.
	function selectedIn(el, win) {
		var view = win || (inBrowser() ? window : null);
		try {
			var selection = view && view.getSelection && view.getSelection();
			if (!el || !selection || selection.isCollapsed || !selection.rangeCount) return '';
			if (!el.contains(selection.getRangeAt(0).commonAncestorContainer)) return '';
			return String(selection.toString() || '').trim();
		} catch (e) {
			// no selection API
		}
		return '';
	}

	// Long user messages fold to ten lines with "Show more" (main and Team chat): over
	// CLAMP_LINES lines or CLAMP_CHARS characters. The text sits in `.utext` (class `clamped`
	// while folded) and the toggle is a `button.clamp-more` in the same bubble; the single
	// delegated listener below serves every chat container.
	var CLAMP_LINES = 10;
	var CLAMP_CHARS = 900;
	function isLongText(text) {
		var body = String(text == null ? '' : text);
		if (!body) return false;
		return body.length > CLAMP_CHARS || body.split('\n').length > CLAMP_LINES;
	}
	function clampLabel(open) {
		return tw(open ? 'app.show_less' : 'app.show_more');
	}
	function clampButtonHtml(open) {
		return '<button class="clamp-more" type="button">' + esc(clampLabel(open)) + '</button>';
	}
	// Opens or folds the long message this button belongs to; true when it is open afterwards.
	function toggleClamp(btn) {
		var bubble = (btn.closest && btn.closest('.bubble, .tm-bubble')) || btn.parentNode;
		var body = bubble && bubble.querySelector('.utext');
		if (!body) return false;
		body.classList.toggle('clamped');
		var open = !body.classList.contains('clamped');
		btn.textContent = clampLabel(open);
		return open;
	}
	if (typeof document !== 'undefined' && document.addEventListener) {
		document.addEventListener('click', function (e) {
			var target = e.target;
			if (target && target.classList && target.classList.contains('clamp-more')) {
				toggleClamp(target);
			}
		});
	}

	var exported = {
		copy: copy,
		isLongText: isLongText,
		clampButtonHtml: clampButtonHtml,
		toggleClamp: toggleClamp,
		selectedIn: selectedIn,
		enterSends: enterSends,
		touchMain: touchMain,
		trackComposition: trackComposition,
		fmtTime: fmtTime,
		fmtTimeFull: fmtTimeFull,
		actsHtml: actsHtml,
		isUserMsg: isUserMsg,
	};

	if (inBrowser()) window.NaotaActs = exported;
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
