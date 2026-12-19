/* quote-jump.js
   Tapping the quote block at the top of a sent message brings the chat back to the exact sentence that was quoted
   and highlights it briefly (owner request, 14/11/2026).

   The quote is stored as plain markdown inside the message ("> ..."), not as a link to a message id, so the lookup is
   a text search. That keeps it working after a reload, in a reopened chat and with every engine. Only messages above
   the tapped one are searched, closest first. Both sides are reduced to lowercase letters and digits without accents
   (markdown on one side, rendered HTML on the other), then:
     - a full match in any message beats
     - a partial match, where only the opening or closing words of the quote are found (a quote cut short with an
       ellipsis, or extra words the renderer added).
   When nothing matches, older pages are fetched through the caller's loadOlder a limited number of times, then a
   short note says the source was not found.

   Callers: app.js (main chat) and teams.js (Team chat). Pure helpers are covered by tests/js/test_quote_jump.js. */
(function () {
	'use strict';

	const ANCHOR_LEN = 32; // reduced characters compared at each end for a partial match
	const LOAD_LIMIT = 8; // older pages fetched at most before giving up
	const HIGHLIGHT_NAME = 'nt-quote-hit'; // matches ::highlight(nt-quote-hit) in style.css
	const HIGHLIGHT_MS = 2600;
	// Elements whose text is never part of what a message says.
	const IGNORED_SELECTOR =
		'button, script, style, svg, input, textarea, select, .code-head, [aria-hidden="true"]';

	const translate = (key) => {
		if (typeof window !== 'undefined' && window.t) return window.t(key);
		try {
			const table = require('./i18n/vi.json');
			return table[key] || key;
		} catch (err) {
			return key;
		}
	};

	// Reducing text to letters and digits. ASCII is handled inline, the rest is memoised.

	const reducedChars = Object.create(null);

	const reduceChar = (ch) => {
		const code = ch.charCodeAt(0);
		if (code < 128) {
			const isDigit = code >= 48 && code <= 57;
			const isLower = code >= 97 && code <= 122;
			if (isDigit || isLower) return ch;
			const isUpper = code >= 65 && code <= 90;
			return isUpper ? String.fromCharCode(code + 32) : '';
		}
		let known = reducedChars[ch];
		if (known === undefined) {
			known = ch
				.toLowerCase()
				.normalize('NFD')
				.replace(/[^\p{L}\p{N}]/gu, '');
			reducedChars[ch] = known;
		}
		return known;
	};

	const fold = (value) => {
		const source = value == null ? '' : String(value);
		let result = '';
		for (const ch of source) result += reduceChar(ch);
		return result;
	};

	// Strip from markdown what never shows up as words on screen: comments, fence lines, embeds, link targets,
	// heading, quote and list markers.
	const VISIBLE_RULES = [
		[/<!--[\s\S]*?(?:-->|$)/g, ' '],
		[/^[ \t]*(?:```|~~~).*$/gm, ' '],
		[/!\[\[[^\]]*\]\]/g, ' '],
		[/!\[[^\]]*\]\([^)]*\)/g, ' '],
		[/\[\[([^\]|]+)(?:\|([^\]]+))?\]\]/g, (whole, target, alias) => alias || target],
		[/\[([^\]]*)\]\([^)]*\)/g, '$1'],
		[/^[ \t]*(?:>[ \t]?)*(?:#{1,6}[ \t]+|[-*+][ \t]+(?:\[[ xX]\][ \t]+)?|\d+[.)][ \t]+)?/gm, ''],
	];

	const visible = (markdown) => {
		let text = markdown == null ? '' : String(markdown);
		for (const [pattern, replacement] of VISIBLE_RULES) text = text.replace(pattern, replacement);
		return text;
	};

	// Locate the reduced quote inside a reduced message. Returns {start, end, exact} with end exclusive, or null.
	// With allowPartial, the first or last ANCHOR_LEN characters are enough when the whole quote is absent.
	const findSpan = (haystack, quote, allowPartial) => {
		const text = String(haystack || '');
		const wanted = String(quote || '');
		if (!text || !wanted) return null;

		const whole = text.indexOf(wanted);
		if (whole >= 0) return { start: whole, end: whole + wanted.length, exact: true };
		if (!allowPartial || wanted.length <= ANCHOR_LEN) return null;

		const opening = wanted.slice(0, ANCHOR_LEN);
		const closing = wanted.slice(-ANCHOR_LEN);
		const openAt = text.indexOf(opening);
		if (openAt < 0) {
			const closeAt = text.indexOf(closing);
			if (closeAt < 0) return null;
			const finish = closeAt + ANCHOR_LEN;
			return { start: Math.max(0, finish - wanted.length), end: finish, exact: false };
		}
		// The page may hold more words than the quote (a code label, list numbers), so allow some slack.
		const maxWidth = Math.round(wanted.length * 1.5) + 200;
		const closeAfter = text.indexOf(closing, openAt + 1);
		if (closeAfter >= 0 && closeAfter + ANCHOR_LEN - openAt <= maxWidth) {
			return { start: openAt, end: closeAfter + ANCHOR_LEN, exact: false };
		}
		return { start: openAt, end: Math.min(text.length, openAt + wanted.length), exact: false };
	};

	// DOM side: the reduced text of some elements plus, per reduced character, its text node and offset.

	const textMap = (roots, ignore) => {
		const pieces = [];
		const nodes = [];
		const offs = [];
		const lens = [];

		const collect = (textNode) => {
			const raw = textNode.data;
			let pos = 0;
			while (pos < raw.length) {
				const width = raw.codePointAt(pos) > 0xffff ? 2 : 1;
				const reduced = reduceChar(raw.substr(pos, width));
				for (let n = 0; n < reduced.length; n++) {
					nodes.push(textNode);
					offs.push(pos);
					lens.push(width);
				}
				if (reduced) pieces.push(reduced);
				pos += width;
			}
		};
		const descend = (parent) => {
			for (let child = parent.firstChild; child; child = child.nextSibling) {
				if (child.nodeType === 3) collect(child);
				else if (child.nodeType === 1 && !(child.matches && child.matches(ignore))) descend(child);
			}
		};

		for (const root of roots || []) if (root) descend(root);
		return { text: pieces.join(''), nodes, offs, lens };
	};

	const spanToRange = (map, span) => {
		const lastIdx = span.end - 1;
		const startNode = map.nodes[span.start];
		const endNode = map.nodes[lastIdx];
		if (!startNode || !endNode) return null;
		const range = startNode.ownerDocument.createRange();
		range.setStart(startNode, map.offs[span.start]);
		range.setEnd(endNode, map.offs[lastIdx] + map.lens[lastIdx]);
		return range;
	};

	// Search candidates (closest first): a full match in any of them wins, partial matches are tried afterwards.
	const locate = (candidates, quote, rootsOf, ignore) => {
		const maps = new Array(candidates.length);
		for (const partial of [false, true]) {
			for (let idx = 0; idx < candidates.length; idx++) {
				if (!maps[idx]) maps[idx] = textMap(rootsOf(candidates[idx]), ignore);
				const span = findSpan(maps[idx].text, quote, partial);
				if (!span) continue;
				const range = spanToRange(maps[idx], span);
				if (range) return { el: candidates[idx], range, exact: span.exact };
			}
		}
		return null;
	};

	// Scrolling and highlighting.

	const prefersStill = () => {
		try {
			return Boolean(
				window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches,
			);
		} catch (err) {
			return false;
		}
	};

	const findScroller = (el) => {
		let node = el ? el.parentElement : null;
		while (node) {
			let overflow = '';
			try {
				overflow = getComputedStyle(node).overflowY;
			} catch (err) {
				// element no longer in the page
			}
			const scrolls = overflow === 'auto' || overflow === 'scroll';
			if (scrolls && node.scrollHeight > node.clientHeight) return node;
			node = node.parentElement;
		}
		return document.scrollingElement || document.documentElement;
	};

	// Center the quoted words; a passage taller than 60% of the view is shown from near its top.
	const bringIntoView = (scroller, range, el) => {
		let rect = range.getBoundingClientRect();
		if (!rect || (!rect.width && !rect.height)) rect = el.getBoundingClientRect();
		const isPage = scroller === document.scrollingElement || scroller === document.documentElement;
		const frameTop = isPage ? 0 : scroller.getBoundingClientRect().top;
		const viewHeight = scroller.clientHeight || window.innerHeight;
		const margin =
			rect.height > viewHeight * 0.6 ? 48 : Math.max(16, (viewHeight - rect.height) / 2);
		const target = Math.max(0, scroller.scrollTop + (rect.top - frameTop) - margin);
		if (!scroller.scrollTo) {
			scroller.scrollTop = target;
			return;
		}
		scroller.scrollTo({ top: target, behavior: prefersStill() ? 'auto' : 'smooth' });
	};

	const highlightState = { timer: null, flashedEl: null, flashClass: '' };

	const clearHighlight = () => {
		if (highlightState.timer) {
			clearTimeout(highlightState.timer);
			highlightState.timer = null;
		}
		try {
			if (typeof CSS !== 'undefined' && CSS.highlights) CSS.highlights.delete(HIGHLIGHT_NAME);
		} catch (err) {
			// no Highlight API in this browser
		}
		if (highlightState.flashedEl) {
			highlightState.flashedEl.classList.remove(highlightState.flashClass);
			highlightState.flashedEl = null;
		}
	};

	const tryHighlight = (range) => {
		try {
			if (typeof CSS === 'undefined' || !CSS.highlights || typeof Highlight !== 'function')
				return false;
			CSS.highlights.set(HIGHLIGHT_NAME, new Highlight(range));
			return true;
		} catch (err) {
			return false;
		}
	};

	// Prefer the CSS Custom Highlight API (the message DOM stays untouched); otherwise flash the whole message.
	const highlight = (range, el, opts) => {
		clearHighlight();
		if (!tryHighlight(range) && el && opts.flashClass) {
			const cls = opts.flashClass;
			highlightState.flashClass = cls;
			el.classList.remove(cls);
			void el.offsetWidth; // force a reflow so a repeated flash on the same message animates again
			el.classList.add(cls);
			highlightState.flashedEl = el;
		}
		highlightState.timer = setTimeout(clearHighlight, HIGHLIGHT_MS);
	};

	const toast = (message) => {
		if (!message || typeof document === 'undefined') return;
		const box = document.createElement('div');
		box.className = 'mp-toast qj-note'; // reuses the floating note style from msg-press.js
		box.setAttribute('role', 'status');
		box.textContent = message;
		document.body.appendChild(box);
		setTimeout(() => box.remove(), 2200);
	};

	const reveal = (found, opts) => {
		// Long user messages are clamped to ten lines; expand first if the words are in the hidden part.
		const anchor = found.range.startContainer;
		const elementAt = anchor && (anchor.nodeType === 1 ? anchor : anchor.parentElement);
		if (elementAt && elementAt.closest && elementAt.closest('.utext.clamped')) {
			const expander = found.el.querySelector('.clamp-more');
			if (expander) expander.click();
		}
		if (opts.beforeScroll) {
			try {
				opts.beforeScroll(found.el);
			} catch (err) {
				// a failing hook must not stop the jump
			}
		}
		const given = typeof opts.scroller === 'function' ? opts.scroller() : opts.scroller;
		bringIntoView(given || findScroller(found.el), found.range, found.el);
		highlight(found.range, found.el, opts);
	};

	// The members of `list` placed before `from` in document order, closest first.
	const listBefore = (list, from) => {
		const earlier = [];
		for (let idx = 0; idx < list.length; idx++) {
			const item = list[idx];
			if (item === from) break;
			// bit 2 (DOCUMENT_POSITION_PRECEDING): item comes before `from`
			const precedes =
				!from || !from.compareDocumentPosition || from.compareDocumentPosition(item) & 2;
			if (precedes) earlier.push(item);
		}
		return earlier.reverse();
	};

	let running = false;

	/* Options:
	     quote         the quoted words, as markdown
	     candidates()  message elements to search, closest first
	     roots(el)     the parts of a message that hold its words (default: its .bubble)
	     skip          extra selector to ignore, e.g. the quote block of other messages
	     scroller      element or function returning one
	     beforeScroll(el), loadOlder() -> Promise<boolean>, flashClass, missingText
	   Resolves to true when the words were found. */
	const jumpTo = (opts) => {
		const options = opts || {};
		const quote = fold(visible(options.quote));
		if (!quote || running) return Promise.resolve(false);
		running = true;

		const ignore = options.skip ? IGNORED_SELECTOR + ', ' + options.skip : IGNORED_SELECTOR;
		const rootsOf = options.roots || ((el) => [el.querySelector('.bubble') || el]);
		let fetched = 0;

		const finish = (found) => {
			running = false;
			if (!found) toast(options.missingText || translate('cact.quote_missing'));
			return found;
		};
		const search = () => {
			let found = null;
			try {
				const pool = options.candidates ? options.candidates() : [];
				found = locate(pool, quote, rootsOf, ignore);
			} catch (err) {
				found = null;
			}
			if (found) {
				try {
					reveal(found, options);
				} catch (err) {
					// the words exist; a scroll error does not turn this into "not found"
				}
				return Promise.resolve(finish(true));
			}
			if (!options.loadOlder || fetched >= LOAD_LIMIT) return Promise.resolve(finish(false));
			fetched += 1;
			return Promise.resolve()
				.then(options.loadOlder)
				.then(
					(added) => (added ? search() : finish(false)),
					() => finish(false),
				);
		};
		return search();
	};

	// A tap that ends a text selection inside the quote should not trigger a jump.
	const isSelecting = (el) => {
		try {
			const selection = window.getSelection && window.getSelection();
			if (!selection || selection.isCollapsed || !el) return false;
			return el.contains(selection.anchorNode);
		} catch (err) {
			return false;
		}
	};

	const api = {
		HEAD: ANCHOR_LEN,
		MAX_LOADS: LOAD_LIMIT,
		MARK: HIGHLIGHT_NAME,
		fold,
		visible,
		findSpan,
		textMap,
		locate,
		before: listBefore,
		go: jumpTo,
		clear: clearHighlight,
		selecting: isSelecting,
	};
	if (typeof window !== 'undefined') window.NaotaQuoteJump = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
