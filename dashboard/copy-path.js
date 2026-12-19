/* copy-path.js: the one clipboard helper of the dashboard, exposed as window.NaotaCopy.

   Screens used to carry their own navigator.clipboard.writeText code (artifact frame, domain page,
   Ollama page, account page...) and each copy missed something: one had no fallback when the
   browser refused, another wrote "copied" into btn.textContent and wiped the SVG icon of the button.

   Two ways to copy, tried in order:
   1. navigator.clipboard, which only exists in a secure context (https or localhost);
   2. a hidden <textarea> plus document.execCommand("copy"), the only way left when Naota is served
      over plain http on a LAN or on a VPS without a domain, which is how most people really use it.
   If both fail the text is shown in a prompt() for the user to select by hand: ugly, but better
   than a click that silently does nothing. */
(function () {
	'use strict';

	var FLASH_MS = 1200;
	var OK_CLASS = 'da-chep';
	var FAIL_CLASS = 'chep-loi';
	var OFFSCREEN_STYLE =
		'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0;padding:0;border:0';

	function iconHtml(name) {
		try {
			return window.ic ? window.ic(name) : '';
		} catch (err) {
			return '';
		}
	}

	function label(key, fallback) {
		try {
			var text = window.t && window.t(key);
			return text && text !== key ? text : fallback;
		} catch (err) {
			return fallback;
		}
	}

	function apiAvailable() {
		return !!navigator.clipboard && !!window.isSecureContext;
	}

	function copyWithApi(text) {
		if (!apiAvailable()) return Promise.reject();
		try {
			return Promise.resolve(navigator.clipboard.writeText(text));
		} catch (err) {
			return Promise.reject(err);
		}
	}

	/** Fallback for plain http. It must run inside the click itself (nothing awaited before it),
	 *  because execCommand is only allowed while the browser still counts it as a user gesture. */
	function copyWithTextarea(text) {
		var area = document.createElement('textarea');
		area.value = text;
		area.setAttribute('readonly', '');
		// Kept off screen rather than display:none, which would make select() impossible.
		area.style.cssText = OFFSCREEN_STYLE;
		document.body.appendChild(area);
		var copied;
		try {
			area.select();
			area.setSelectionRange(0, area.value.length); // iOS Safari ignores a bare select()
			copied = document.execCommand('copy');
		} catch (err) {
			copied = false;
		}
		area.remove();
		return copied;
	}

	/** Briefly show a tick (or a warning) on the clicked button, then put it back as it was.
	 *  innerHTML is saved, not textContent, since these buttons are nearly always an SVG icon. */
	function flash(button, copied) {
		if (!button) return;
		var data = button.dataset;
		if (data.copyOriginal === undefined) data.copyOriginal = button.innerHTML;
		var original = data.copyOriginal;
		var mark = iconHtml(copied ? 'check' : 'triangle-alert');
		if (mark) button.innerHTML = mark;
		button.classList.add(copied ? OK_CLASS : FAIL_CLASS);
		button.title = copied
			? label('common.copied', 'Copied')
			: label('common.copy_fail', 'Could not copy');
		clearTimeout(button._copyFlashTimer);
		button._copyFlashTimer = setTimeout(function () {
			button.innerHTML = original;
			delete data.copyOriginal;
			button.classList.remove(OK_CLASS, FAIL_CLASS);
			if (data.copyTitle) button.title = data.copyTitle;
		}, FLASH_MS);
	}

	/** Copy `text`; `button` (optional) is the button that was clicked and gets the tick.
	 *  Resolves to true or false for callers that care about the outcome. */
	function copyText(text, button) {
		var value = text === null || text === undefined ? '' : String(text);
		if (value === '') return Promise.resolve(false);
		// Remember the real tooltip before the first flash overwrites it.
		if (button && button.dataset.copyTitle === undefined && button.title) {
			button.dataset.copyTitle = button.title;
		}
		function fallback() {
			var copied = copyWithTextarea(value);
			flash(button, copied);
			if (!copied) {
				try {
					window.prompt(label('common.copy_manual', 'Copy this by hand:'), value);
				} catch (err) {}
			}
			return copied;
		}
		// Without the API (plain http) go straight to the fallback while still inside the click:
		// detouring through a rejected promise first can cost the user-gesture permission.
		if (!apiAvailable()) return Promise.resolve(fallback());
		return copyWithApi(value)
			.then(function () {
				flash(button, true);
				return true;
			})
			.catch(fallback);
	}

	window.NaotaCopy = copyText;
})();
