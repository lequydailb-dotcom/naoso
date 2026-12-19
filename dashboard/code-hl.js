/* code-hl.js: syntax colouring for the CODE EDITING box (a textarea), shared by the docked
   editor (console.js) and the centred pop-out editor (file-editor.js).

   window.NaotaCodeHL = { attach(textarea, lang), langFromPath(path), highlight(code, lang) }

   Approach: the textarea is NOT swapped for a contenteditable, because that would lose the
   browser's undo, external Vietnamese input methods and every familiar shortcut. Instead a
   coloured <pre> sits UNDER the textarea, whose text is transparent while its caret stays
   visible. People type into the real textarea as before and see the colours through it. For
   the two layers to line up, font, size, line height, padding and wrapping must be IDENTICAL;
   style.css gives .jvhl-view and .jvhl-ta the same set of properties for that.

   Why not reuse `highlight` from chat-render.js: that one targets code blocks in chat and
   treats everything as a C-like language, so HTML comes out badly ("class" coloured as a
   keyword, tag and attribute names left plain), and HTML is what people open to edit most.
   So markup, CSS and JSON get their own readers here; every other language is still handed
   to the shared highlighter instead of duplicating it.

   Note: no em dash characters anywhere in this file. */
(function () {
	'use strict';

	// Above this size colouring is skipped: every keystroke rebuilds the whole HTML, which
	// stutters on files of a few hundred thousand characters. Editing still works, in one colour.
	var MAX_HIGHLIGHT_CHARS = 300000;
	// From this size on, repaint on a short timer instead of on every animation frame.
	var DEBOUNCE_FROM_CHARS = 60000;
	var DEBOUNCE_MS = 120;

	function esc(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
	}

	function token(kind, text) {
		return '<span class="tok-' + kind + '">' + esc(text) + '</span>';
	}

	// ------------------------------------------------------------ language from file extension
	var EXTENSIONS = {
		html: 'html htm xhtml',
		xml: 'xml svg rss xsl',
		css: 'css scss less',
		js: 'js mjs cjs jsx ts tsx',
		json: 'json jsonc webmanifest',
		py: 'py pyw',
		yaml: 'yaml yml',
		ini: 'toml ini conf cfg env properties',
		sh: 'sh bash zsh',
		sql: 'sql',
		go: 'go',
		rust: 'rs',
		java: 'java',
		c: 'c h cpp hpp',
		cs: 'cs',
		php: 'php',
		ruby: 'rb',
		lua: 'lua',
		ps1: 'ps1',
		bat: 'bat cmd',
	};
	var LANG_OF_EXT = {};
	Object.keys(EXTENSIONS).forEach(function (lang) {
		EXTENSIONS[lang].split(' ').forEach(function (ext) {
			LANG_OF_EXT[ext] = lang;
		});
	});

	/** File extension to language name, or "" when the file should stay plain (.md, .txt,
	 *  .csv, .log...). Markdown is left plain on purpose: it opens in the WYSIWYG editor whose
	 *  toolbar writes into the textarea without an input event, so the colour layer would drift. */
	function langFromPath(filePath) {
		var name = String(filePath || '').replace(/\/+$/, '');
		name = name.slice(name.lastIndexOf('/') + 1);
		var dot = name.lastIndexOf('.');
		if (dot === -1) return '';
		var ext = name.slice(dot + 1).toLowerCase();
		return LANG_OF_EXT[ext] || '';
	}

	// ------------------------------------------------------------ markup (html, xml, svg)
	var ATTR_TOKEN = /([^\s=/>"']+)|(=)|("[^"]*"|'[^']*')|([\s\S])/g;

	// Attribute area of one tag: names, "=", quoted or bare values.
	function paintAttributes(text) {
		var html = '';
		var afterEquals = false;
		var hit;
		ATTR_TOKEN.lastIndex = 0;
		while ((hit = ATTR_TOKEN.exec(text))) {
			var bare = hit[1],
				quoted = hit[3];
			if (bare != null || quoted != null) {
				// A bare word right after "=" is an unquoted value, otherwise an attribute name.
				var asValue = quoted != null || afterEquals;
				html += token(asValue ? 's' : 'a', bare != null ? bare : quoted);
				afterEquals = false;
			} else if (hit[2] != null) {
				html += '=';
				afterEquals = true;
			} else {
				// Whitespace or stray characters keep the pending "=" state.
				html += esc(hit[4]);
			}
		}
		return html;
	}

	// Index of the ">" that closes a tag, ignoring any ">" inside quotes (alt="a > b").
	function tagCloseIndex(code, from) {
		var quote = '';
		for (var pos = from; pos < code.length; pos++) {
			var ch = code.charAt(pos);
			if (quote) {
				if (ch === quote) quote = '';
			} else if (ch === '"' || ch === "'") {
				quote = ch;
			} else if (ch === '>') {
				return pos;
			}
		}
		return code.length;
	}

	// End (exclusive) of a construct that runs to `marker`, or the end of the text.
	function endAfter(code, marker, from) {
		var at = code.indexOf(marker, from);
		return at === -1 ? code.length : at + marker.length;
	}

	var TAG_START = /^<(\/?)([a-zA-Z][\w:.-]*)/;

	function paintMarkup(code) {
		var size = code.length;
		var parts = [];
		var cursor = 0;
		while (cursor < size) {
			var open = code.indexOf('<', cursor);
			if (open === -1) {
				parts.push(esc(code.slice(cursor)));
				break;
			}
			parts.push(esc(code.slice(cursor, open)));

			var head = code.substr(open, 9);
			if (head.slice(0, 4) === '<!--') {
				cursor = endAfter(code, '-->', open + 4);
				parts.push(token('c', code.slice(open, cursor)));
				continue;
			}
			if (head.toLowerCase() === '<!doctype' || head.slice(0, 2) === '<?') {
				cursor = endAfter(code, '>', open);
				parts.push(token('k', code.slice(open, cursor)));
				continue;
			}

			var tag = TAG_START.exec(code.slice(open, open + 80));
			if (!tag) {
				parts.push('&lt;');
				cursor = open + 1;
				continue;
			}
			var closing = tag[1],
				tagName = tag[2];
			var attrsFrom = open + tag[0].length;
			var gt = tagCloseIndex(code, attrsFrom);
			var after = Math.min(gt + 1, size);
			parts.push(token('t', '<' + closing + tagName));
			parts.push(paintAttributes(code.slice(attrsFrom, gt)));
			parts.push(token('t', code.slice(gt, after)));
			cursor = after;

			// The body of <style> and <script> is another language; colour it with that reader.
			var lowerName = tagName.toLowerCase();
			var embedded = lowerName === 'style' || lowerName === 'script';
			if (!closing && embedded && code.charAt(gt) === '>') {
				var bodyEnd = code.toLowerCase().indexOf('</' + lowerName, cursor);
				if (bodyEnd === -1) bodyEnd = size;
				var body = code.slice(cursor, bodyEnd);
				parts.push(lowerName === 'style' ? paintCss(body) : delegate(body, 'js'));
				cursor = bodyEnd;
			}
		}
		return parts.join('');
	}

	// ------------------------------------------------------------ CSS
	// The ORDER of the alternatives matters; swapping two breaks things at once:
	//   * the property-name branch (looks ahead for ":") must precede the identifier branch,
	//     otherwise "top" is taken as plain text and loses its colour;
	//   * the identifier branch must precede numbers, so "h1" and ".col-12" stay whole;
	//     without it the "-12" of ".col-12" would show as an orange chunk inside a class name;
	//   * numbers use `-?\b\d`, not `\b-?\d`: with \b first, "-4px" never matches, because a
	//     minus sign and a space are both non-word characters with no boundary between them.
	var CSS_BRANCHES = [
		String.raw`(\/\*[\s\S]*?\*\/)`,
		String.raw`("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')`,
		String.raw`(@[\w-]+)`,
		String.raw`([-\w]+)(?=\s*:)`,
		String.raw`(#[0-9a-fA-F]{3,8}\b)`,
		String.raw`(-?[A-Za-z_][\w-]*)`,
		String.raw`(-?\b\d*\.?\d+(?:px|em|rem|%|vh|vw|s|ms|deg|fr|ch|pt)?\b)`,
		String.raw`([\s\S])`,
	];
	var RE_CSS = new RegExp(CSS_BRANCHES.join('|'), 'g');
	// Token class per capture group of RE_CSS; null means plain escaped text.
	var CSS_KINDS = ['c', 's', 'k', 'a', 'n', null, 'n', null];

	// Run `pattern` over `code` and let `render` turn each match into HTML.
	function scan(pattern, code, render) {
		var html = '';
		var hit;
		pattern.lastIndex = 0;
		while ((hit = pattern.exec(code)) !== null) {
			html += render(hit);
			if (pattern.lastIndex === hit.index) pattern.lastIndex += 1;
		}
		return html;
	}

	function paintCss(code) {
		return scan(RE_CSS, code, function (hit) {
			for (var group = 1; group < CSS_KINDS.length; group++) {
				if (hit[group] == null) continue;
				var kind = CSS_KINDS[group - 1];
				return kind ? token(kind, hit[group]) : esc(hit[group]);
			}
			return esc(hit[CSS_KINDS.length]);
		});
	}

	// ------------------------------------------------------------ JSON
	var RE_JSON = new RegExp(
		[
			String.raw`("(?:\\.|[^"\\])*")(\s*:)?`,
			String.raw`(-?\b\d+(?:\.\d+)?(?:[eE][+-]?\d+)?\b)`,
			String.raw`(\btrue\b|\bfalse\b|\bnull\b)`,
			String.raw`([\s\S])`,
		].join('|'),
		'g',
	);

	function paintJson(code) {
		return scan(RE_JSON, code, function (hit) {
			var text = hit[1],
				colon = hit[2];
			// A string right before ":" is a KEY and gets its own colour, easier to scan.
			if (text != null) return colon != null ? token('a', text) + esc(colon) : token('s', text);
			if (hit[3] != null) return token('n', hit[3]);
			if (hit[4] != null) return token('k', hit[4]);
			return esc(hit[5]);
		});
	}

	// ------------------------------------------------------------ every other language
	// Handed to chat-render.js's highlighter (the one used for chat code blocks) so each rule
	// lives in one place. If it is not loaded, or throws, the text comes back plain.
	function delegate(code, lang) {
		var shared = typeof window !== 'undefined' ? window.NaotaHighlight : null;
		if (typeof shared !== 'function') return esc(code);
		try {
			return shared(code, lang);
		} catch (e) {
			return esc(code);
		}
	}

	var OWN_READERS = { html: paintMarkup, xml: paintMarkup, css: paintCss, json: paintJson };

	function highlight(source, lang) {
		var text = source == null ? '' : String(source);
		var name = String(lang || '').toLowerCase();
		var reader = Object.prototype.hasOwnProperty.call(OWN_READERS, name) ? OWN_READERS[name] : null;
		return reader ? reader(text) : delegate(text, name);
	}

	// ------------------------------------------------------------ textarea overlay
	/** Wrap a textarea with the colour layer. Returns {refresh, detach}, or null when skipped
	 *  (no language, file too big, no DOM, or already attached). */
	function attach(field, lang) {
		var usable =
			field &&
			field.parentNode &&
			!field.__jvhl &&
			lang &&
			(field.value || '').length <= MAX_HIGHLIGHT_CHARS;
		if (!usable || typeof document === 'undefined') return null;

		var host = field.parentNode;
		var wrap = document.createElement('div');
		var view = document.createElement('pre');
		wrap.className = 'jvhl';
		view.className = 'jvhl-view';
		view.setAttribute('aria-hidden', 'true');
		host.insertBefore(wrap, field);
		wrap.append(view, field);
		field.classList.add('jvhl-ta');

		// The host usually scrolls itself (.ne-src has overflow:auto). Scrolling now happens in
		// the textarea, so a scrolling host would add a second, nested scrollbar. The old value
		// is restored on detach.
		var hostOverflow = host.style.overflow;
		host.style.overflow = 'hidden';

		var frame = 0;
		var timer = 0;

		function syncScroll() {
			view.scrollTop = field.scrollTop;
			view.scrollLeft = field.scrollLeft;
		}
		function paint() {
			// The extra "\n" reserves room for the last line.
			view.innerHTML = highlight(field.value, lang) + '\n';
			syncScroll();
		}
		function paintNextFrame() {
			frame = 0;
			paint();
		}
		function schedule() {
			if ((field.value || '').length >= DEBOUNCE_FROM_CHARS) {
				clearTimeout(timer);
				timer = setTimeout(paint, DEBOUNCE_MS);
			} else if (!frame) {
				frame = requestAnimationFrame(paintNextFrame);
			}
		}

		var listeners = [
			['input', schedule],
			['change', schedule],
			['scroll', syncScroll],
		];
		function toggleListeners(method) {
			listeners.forEach(function (pair) {
				field[method](pair[0], pair[1]);
			});
		}
		function detach() {
			toggleListeners('removeEventListener');
			clearTimeout(timer);
			if (frame) cancelAnimationFrame(frame);
			field.classList.remove('jvhl-ta');
			field.__jvhl = undefined;
			host.style.overflow = hostOverflow;
			if (wrap.parentNode) wrap.parentNode.insertBefore(field, wrap);
			wrap.remove();
		}

		toggleListeners('addEventListener');
		paint();
		field.__jvhl = { refresh: paint, detach: detach };
		return field.__jvhl;
	}

	if (typeof window !== 'undefined') {
		window.NaotaCodeHL = { attach: attach, langFromPath: langFromPath, highlight: highlight };
	}
	if (typeof module !== 'undefined' && module.exports) {
		module.exports = { langFromPath: langFromPath, highlight: highlight };
	}
})();
