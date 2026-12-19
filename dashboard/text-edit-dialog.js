/* text-edit-dialog.js - a roomy box for writing or correcting a short text (2026-11-19).

   The owner asked on 19/11/2026: "popup làm lại khi sửa để mở rộng ra dễ sửa". Editing a learned
   note, an assistant lesson or the one line describing a document used to go through the
   browser's prompt(): one narrow line where a 300 character note slides sideways and the start
   of the sentence disappears. This box gives the text a proper area that grows with it, a
   character counter, the note kinds as chips, and Cancel / Save buttons.

   Desktop: centred over the page. Phone (600px or narrower): a sheet rising from the bottom with
   the buttons under the thumb, tracking the visible part of the screen while the keyboard is
   open (body.kb-open and --vv-* come from mobile-chat.js).

   NaotaTextEdit.open({
     title, value, max, placeholder, hint,         // the texts shown
     kinds: [{value, label}], kind, kindLabel,     // optional: pick-one chips under the text
     saveLabel, allowEmpty,                        // allowEmpty: saving an empty text is allowed
     singleLine,                                   // one short line (a chat's name): Enter saves
     save(text, kind) -> Promise<"" | error text>  // on failure the box stays open with the error
   }) -> Promise<boolean>                          // true after a save, false when closed unsaved

   Ctrl/Cmd+Enter saves and Escape closes. A tap outside closes only if nothing changed, so a
   stray tap never discards a long edit. The pure helpers are exported for node tests. */
(function (root) {
	'use strict';

	// ---- pure helpers, testable under node ----
	const counterText = (len, max) => (max ? len + '/' + max : String(len));

	const counterState = (len, max) => {
		if (!max || len < max * 0.9) return '';
		return len < max ? 'near' : 'full';
	};

	const asText = (value) => String(value == null ? '' : value);

	/** The text and kind a save would send, or null when there is nothing to save (no change, or
	 * an empty text where empty is not allowed). */
	function pending(start, text, startKind, kind, emptyOk) {
		const trimmed = asText(text).trim();
		const unchanged = trimmed === asText(start).trim() && (kind || '') === (startKind || '');
		if ((!trimmed && !emptyOk) || unchanged) return null;
		return { text: trimmed, kind: kind || '' };
	}

	const api = { counterText, counterState, pending };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (!root || typeof document === 'undefined') return;
	root.NaotaTextEdit = api;

	// Lookups that fall back quietly when the page helpers are missing or throw.
	function guarded(work, fallback) {
		try {
			return work();
		} catch (e) {
			return fallback;
		}
	}
	const tr = (key, vars) => guarded(() => (root.t ? root.t(key, vars) : key), key);
	const icon = (name) => guarded(() => (root.ic ? root.ic(name) : ''), '');
	const onApple = () =>
		guarded(() => /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || ''), false);
	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const escapeHtml = (value) => asText(value).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);

	let shown = null; // the box on screen: {wrap, finish}

	function kindChips(options, kinds, selected) {
		if (!kinds.length) return '';
		const chips = kinds.map((entry) => {
			const on = entry.value === selected;
			return (
				'<button type="button" class="ted-kind' +
				(on ? ' on' : '') +
				'" role="radio" aria-checked="' +
				on +
				'" data-kind="' +
				escapeHtml(entry.value) +
				'">' +
				escapeHtml(entry.label) +
				'</button>'
			);
		});
		const groupLabel = escapeHtml(options.kindLabel || '');
		return (
			'<div class="ted-kinds" role="radiogroup" aria-label="' +
			groupLabel +
			'">' +
			chips.join('') +
			'</div>'
		);
	}

	function boxHtml(options, kinds, selected, max) {
		const oneLine = options.singleLine;
		const title = escapeHtml(options.title);
		const closeText = escapeHtml(tr('ted.close'));
		const lines = oneLine ? 1 : 6;
		const limit = max ? ' maxlength="' + max + '"' : '';
		const shortcut = oneLine
			? ''
			: '<span class="ted-keys">' +
				escapeHtml(tr('ted.keys', { key: onApple() ? 'Cmd' : 'Ctrl' })) +
				'</span>';
		return [
			'<div class="ted-scrim"></div>',
			'<div class="ted-box" role="dialog" aria-modal="true" aria-label="' + title + '">',
			'<div class="ted-grip"></div>',
			'<div class="ted-head"><span class="ted-title">' + title + '</span>',
			'<button type="button" class="ted-x" aria-label="' +
				closeText +
				'" title="' +
				closeText +
				'">',
			icon('x') + '</button></div>',
			options.hint ? '<div class="ted-hint">' + escapeHtml(options.hint) + '</div>' : '',
			'<textarea class="ted-in" rows="' + lines + '"' + limit,
			' placeholder="' + escapeHtml(options.placeholder || '') + '"></textarea>',
			kindChips(options, kinds, selected),
			'<div class="ted-err" role="status" hidden></div>',
			'<div class="ted-foot"><span class="ted-count" aria-live="polite"></span>' + shortcut,
			'<button type="button" class="ted-cancel">' + escapeHtml(tr('ted.cancel')) + '</button>',
			'<button type="button" class="ted-save">' +
				escapeHtml(options.saveLabel || tr('ted.save')) +
				'</button>',
			'</div></div>',
		].join('');
	}

	function open(opts) {
		const options = opts || {};
		if (shown) shown.finish(false);
		return new Promise((resolve) => {
			const original = asText(options.value);
			const kinds = options.kinds || [];
			const originalKind = kinds.length ? options.kind || kinds[0].value : '';
			const max = Number(options.max) || 0;
			const focusedBefore = document.activeElement;
			let kind = originalKind;
			let saving = false;

			const wrap = document.createElement('div');
			wrap.className = options.singleLine ? 'ted-wrap ted-one' : 'ted-wrap';
			wrap.innerHTML = boxHtml(options, kinds, kind, max);
			document.body.append(wrap);
			const find = (selector) => wrap.querySelector(selector);
			const field = find('.ted-in');
			const counter = find('.ted-count');
			const errorLine = find('.ted-err');
			const saveButton = find('.ted-save');
			field.value = original;

			const change = (canBeEmpty) => pending(original, field.value, originalKind, kind, canBeEmpty);
			const fitHeight = () => {
				field.style.height = 'auto';
				field.style.height = field.scrollHeight + 2 + 'px';
			};
			function update() {
				const used = field.value.length;
				const level = counterState(used, max);
				counter.textContent = counterText(used, max);
				counter.className = level ? 'ted-count ' + level : 'ted-count';
				saveButton.disabled = saving || !change(options.allowEmpty);
				fitHeight();
			}
			function setError(message) {
				errorLine.hidden = !message;
				errorLine.textContent = message || '';
			}
			function finish(done) {
				if (shown && shown.wrap === wrap) shown = null;
				document.removeEventListener('keydown', onKey, true);
				wrap.remove();
				// Give the keyboard back to whatever had it, when that is still on the page.
				guarded(
					() => focusedBefore && document.body.contains(focusedBefore) && focusedBefore.focus(),
				);
				resolve(done);
			}
			const save = async () => {
				const outgoing = change(options.allowEmpty);
				if (!outgoing || saving) return;
				saving = true;
				update();
				saveButton.textContent = tr('ted.saving');
				let problem;
				try {
					problem = options.save ? await options.save(outgoing.text, outgoing.kind) : '';
				} catch (e) {
					problem = String((e && e.message) || e);
				}
				if (!wrap.isConnected) return;
				saving = false;
				saveButton.textContent = options.saveLabel || tr('ted.save');
				if (!problem) return finish(true);
				setError(problem);
				update();
				field.focus();
			};
			function onKey(event) {
				if (!wrap.isConnected) return;
				if (event.key === 'Escape') {
					event.preventDefault();
					event.stopPropagation();
					return finish(false);
				}
				const wantsSave = event.ctrlKey || event.metaKey || options.singleLine;
				if (event.key === 'Enter' && wantsSave && !event.isComposing) {
					event.preventDefault();
					save();
				}
			}
			function pickKind(chip) {
				kind = chip.dataset.kind;
				for (const other of wrap.querySelectorAll('.ted-kind')) {
					other.classList.toggle('on', other === chip);
					other.setAttribute('aria-checked', String(other === chip));
				}
				update();
			}

			const dismiss = () => finish(false);
			find('.ted-x').onclick = dismiss;
			find('.ted-cancel').onclick = dismiss;
			// A tap on the dimmed page closes only when nothing would be lost.
			find('.ted-scrim').onclick = () => (change(true) ? field.focus() : finish(false));
			saveButton.onclick = save;
			field.addEventListener('input', () => {
				setError('');
				update();
			});
			for (const chip of wrap.querySelectorAll('.ted-kind')) chip.onclick = () => pickKind(chip);
			document.addEventListener('keydown', onKey, true);

			shown = { wrap, finish };
			update();
			// Put the caret at the end: the owner mostly adds to or trims the end of the text.
			requestAnimationFrame(() => {
				if (!wrap.isConnected) return;
				guarded(() => {
					field.focus();
					field.setSelectionRange(field.value.length, field.value.length);
				});
				fitHeight();
			});
		});
	}

	api.open = open;
	api.close = () => {
		if (shown) shown.finish(false);
	};
})(typeof window !== 'undefined' ? window : null);
