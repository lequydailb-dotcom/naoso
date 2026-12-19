/* chat-suggest.js: a likely next message, offered in grey inside an empty chat box.
 *
 * Claude's own app does this after an answer (a grey "ok làm theo đề xuất cho cả 2 PR đi" that Tab
 * accepts), and Naota follows the same pattern:
 *   - when a turn finishes, the screen calls ctl.request(context) and the server (POST /chat/suggest,
 *     server/next_prompt.py) guesses the owner's next message with the background model;
 *   - the guess is only ever the placeholder of an EMPTY box, never real text in it, so nothing can be
 *     sent by mistake;
 *   - Tab, or the ">" after the grey text on a phone, puts it in the box; typing hides it and sending
 *     drops it.
 * Every chat screen shares this module: the main chat (app.js) and Teams (teams.js) attach to it.
 * The on/off switch sits in the composer "+" menu and is saved on the server
 * (settings.chat.suggest_next). The pure helpers are exported for the node tests.
 */
(function () {
	'use strict';

	// Same limit as next_prompt._DRAFT_CHAR_CAP on the server.
	var DRAFT_LIMIT = 200;

	function toNfc(text) {
		var str = String(text == null ? '' : text);
		try {
			return str.normalize('NFC');
		} catch (err) {
			return str;
		}
	}

	// Comparison key for typed text against a suggestion: letter case and Latin diacritics are
	// ignored. Each input character yields exactly one output character, so offsets carry over to
	// the NFC text unchanged.
	function fold(text) {
		var source = toNfc(text);
		var folded = '';
		for (var i = 0; i < source.length; i++) {
			var original = source[i];
			var lower = original.toLowerCase();
			var bare = lower;
			try {
				bare = lower.normalize('NFD').charAt(0);
			} catch (err) {}
			// The Vietnamese d with a stroke does not decompose, so map it by hand.
			if (bare === '\u0111') bare = 'd';
			if (bare >= 'a' && bare <= 'z') folded += bare;
			else folded += lower.length === 1 ? lower : original;
		}
		return folded;
	}

	// The part of `full` that comes after `value`; empty when `value` is not how `full` begins.
	// An empty box is offered the whole sentence.
	function restOf(value, full) {
		var typed = toNfc(value);
		var whole = toNfc(full);
		if (!whole || typed.length >= whole.length) return '';
		if (fold(whole).slice(0, typed.length) !== fold(typed)) return '';
		return whole.slice(typed.length);
	}

	// First word of the remaining text, including the whitespace in front of it.
	function nextWord(rest) {
		var remaining = String(rest || '');
		var found = /^\s*\S+/.exec(remaining);
		return found ? found[0] : remaining;
	}

	function isBareKey(evt, name) {
		if (!evt || evt.key !== name) return false;
		return !(evt.shiftKey || evt.ctrlKey || evt.altKey || evt.metaKey);
	}

	// A modifier-free Tab, outside IME composition, while the suggestion continues the box (or the
	// box is empty). Every other Tab behaves as usual.
	function acceptsKey(e, value, suggestion, composing) {
		if (composing || !isBareKey(e, 'Tab')) return false;
		return restOf(value, suggestion) !== '';
	}

	// Right Arrow accepts a single word, and only with the caret at the very end, where the arrow
	// would not move it anyway.
	function acceptsWordKey(e, box, suggestion, composing) {
		if (composing || !box || !isBareKey(e, 'ArrowRight')) return false;
		var text = String(box.value || '');
		if (box.selectionStart != null) {
			var caretAtEnd = box.selectionStart === text.length && box.selectionEnd === text.length;
			if (!caretAtEnd) return false;
		}
		return restOf(text, suggestion) !== '';
	}

	// A draft worth sending for completion: one line, within the limit, two letters or more.
	function liveDraft(value) {
		var text = String(value || '');
		if (text.length > DRAFT_LIMIT) return false;
		if (text.trim().indexOf('\n') >= 0) return false;
		return text.replace(/\s/g, '').length >= 2;
	}

	// The recent messages in the shape the server reads: oldest first, blanks skipped, six at most.
	function shapeContext(list) {
		var shaped = [];
		var items = Array.isArray(list) ? list : [];
		for (var i = 0; i < items.length; i++) {
			var message = items[i];
			if (!message) continue;
			var body = String(message.text == null ? '' : message.text).trim();
			if (!body) continue;
			var fromOwner = message.role === 'user' || message.role === 'owner';
			shaped.push({ role: fromOwner ? 'user' : 'assistant', text: body.slice(-4000) });
		}
		return shaped.slice(-6);
	}

	var helpers = {
		acceptsKey: acceptsKey,
		acceptsWordKey: acceptsWordKey,
		shapeContext: shapeContext,
		fold: fold,
		restOf: restOf,
		nextWord: nextWord,
		liveDraft: liveDraft,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = helpers;
	if (typeof document === 'undefined') return;

	function label(key) {
		try {
			return window.t ? window.t(key) : key;
		} catch (err) {
			return key;
		}
	}

	// Shared by every screen and read from the server once: the switch and the pace of live
	// completions ({wait_ms, max} or null). Each suggestion reply updates the pace, so a key added
	// on the Models page takes effect without reloading.
	var shared = { enabled: true, live: null, loaded: null };
	var attached = [];

	function load() {
		if (shared.loaded) return shared.loaded;
		shared.loaded = fetch('/chat/suggest', { credentials: 'same-origin' })
			.then(function (res) {
				return res.ok ? res.json() : null;
			})
			.then(function (info) {
				if (!info) return;
				if (info.enabled === false) shared.enabled = false;
				if (info.live) shared.live = info.live;
			})
			.catch(function () {});
		return shared.loaded;
	}

	function setEnabled(on) {
		var form = new FormData();
		form.append('section', 'chat');
		form.append('data', JSON.stringify({ suggest_next: !!on }));
		return fetch('/settings', { method: 'POST', body: form, credentials: 'same-origin' })
			.then(function (res) {
				return res.json();
			})
			.then(function (reply) {
				if (!reply || reply.ok === false) return false;
				shared.enabled = !!on;
				if (!on) {
					attached.forEach(function (controller) {
						controller.clear();
					});
				}
				return true;
			})
			.catch(function () {
				return false;
			});
	}

	function askServer(payload, signal) {
		return fetch('/chat/suggest', {
			method: 'POST',
			credentials: 'same-origin',
			signal: signal,
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		}).then(function (res) {
			return res.ok ? res.json() : null;
		});
	}

	function newAbort() {
		return typeof AbortController === 'undefined' ? null : new AbortController();
	}

	function abortSignal(controller) {
		return controller ? controller.signal : undefined;
	}

	// The ">" drawn after the suggestion; tapping or clicking it accepts.
	var ARROW_SVG =
		'<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3.2" ' +
		'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 5l7 7-7 7"/></svg>';

	// Split the remaining text into [everything before its last word, the last word]. The ">" sticks
	// to that last word so it can never wrap onto a line by itself.
	function splitLast(rest) {
		var remaining = String(rest || '');
		var parts = /^([\s\S]*?)(\S+\s*)$/.exec(remaining);
		return parts ? [parts[1], parts[2]] : [remaining, ''];
	}

	// Styles copied from the box to the overlay so that both wrap identically.
	var COPIED_STYLES = [
		'fontFamily',
		'fontSize',
		'fontWeight',
		'fontStyle',
		'lineHeight',
		'letterSpacing',
		'wordSpacing',
		'textIndent',
		'textTransform',
		'textAlign',
		'direction',
		'paddingTop',
		'paddingRight',
		'paddingBottom',
		'paddingLeft',
		'tabSize',
	];

	function safeCall(fn, fallback) {
		try {
			return fn();
		} catch (err) {
			return fallback;
		}
	}

	/* attach({ input: () => textarea, composing: () => bool,
	 *          maxHeight: () => px (how far the screen lets the box grow),
	 *          quiet: () => bool (true while dictating: ask nothing) })
	 * returns { request(context), clear(), refresh(), onInput(), onKeydown(e) -> bool, accept(wordOnly),
	 *           current(), showing() }.
	 * `input` is a getter because Teams rebuilds its composer; refresh() after a rebuild shows the
	 * suggestion again. The screen calls onInput() only AFTER it has resized the box to its text. */
	function attach(opts) {
		// Guess made when the last turn finished.
		var turnGuess = '';
		// Most recent completed draft, kept as a full sentence.
		var liveSentence = '';
		var generation = 0;
		var guessAbort = null;
		var decorated = null;
		var savedPlaceholder = '';
		// The chat the guesses refer to: null until a turn ends, and again after sending.
		var chatContext = null;
		var liveAbort = null;
		var liveTimer = 0;
		var liveInFlight = false;
		var liveSpent = 0;
		var draftsAsked = {};
		// Overlay pieces, built on first use, and the box the overlay currently covers.
		var overlay = null;
		var typedSpan = null;
		var restSpan = null;
		var lastSpan = null;
		var arrowBtn = null;
		var overlayBox = null;
		// The box height before the grey text stretched it, and the height this module set.
		var heightBefore = null;
		var heightSet = '';

		function currentBox() {
			return safeCall(function () {
				return opts.input();
			}, null);
		}
		function composingNow() {
			return safeCall(function () {
				return !!(opts.composing && opts.composing());
			}, false);
		}
		function quietNow() {
			return safeCall(function () {
				return !!(opts.quiet && opts.quiet());
			}, false);
		}

		// Which sentence is on offer for the box contents: an empty box gets the turn's guess,
		// typed text gets the sentence it starts, trying the newest completion first.
		function pick(value) {
			if (!value) return turnGuess;
			if (liveSentence && restOf(value, liveSentence)) return liveSentence;
			if (turnGuess && restOf(value, turnGuess)) return turnGuess;
			return '';
		}

		// Overlay: grey remainder after the typed text, plus room for long suggestions

		function heightCap(box) {
			var cap = safeCall(function () {
				return Number(opts.maxHeight && opts.maxHeight()) || 0;
			}, 0);
			if (!cap && typeof getComputedStyle === 'function') {
				cap = parseFloat(getComputedStyle(box).maxHeight) || 0;
			}
			return cap || 1e6;
		}

		function restoreHeight(box) {
			// Undo only a height this module set; the screen may have resized the box since then.
			var stillOurs = heightBefore !== null && box && box.style && box.style.height === heightSet;
			if (stillOurs) box.style.height = heightBefore;
			heightBefore = null;
			heightSet = '';
		}

		function hideOverlay() {
			if (overlay) overlay.hidden = true;
			if (overlayBox) {
				restoreHeight(overlayBox);
				if (overlayBox.classList) overlayBox.classList.remove('sug-ghosted');
			}
			overlayBox = null;
		}

		// The screen may change the box without an input event (it assigns .value after sending,
		// and a window resize rewraps the text). Hear about it right away, with no timer running
		// while a suggestion merely sits there: .value is wrapped on this one element, which is how
		// React follows inputs too, and a ResizeObserver tracks its layout.
		function follow(box) {
			if (box._sugFollow) return;
			box._sugFollow = true;
			if (box.addEventListener) {
				box.addEventListener('scroll', function () {
					if (overlay && overlayBox === box) overlay.scrollTop = box.scrollTop;
				});
			}
			try {
				watchValue(box);
			} catch (err) {}
			if (typeof ResizeObserver === 'function') {
				try {
					watchLayout(box);
				} catch (err) {}
			}
		}

		function watchValue(box) {
			var proto = Object.getPrototypeOf(box);
			var native = proto && Object.getOwnPropertyDescriptor(proto, 'value');
			if (!native || !native.get || !native.set) return;
			Object.defineProperty(box, 'value', {
				configurable: true,
				enumerable: native.enumerable,
				get: function () {
					return native.get.call(this);
				},
				set: function (next) {
					native.set.call(this, next);
					if (turnGuess || liveSentence || decorated === box) show();
				},
			});
		}

		function watchLayout(box) {
			// Owner, 23/11/2026 (an image pasted over the grey suggestion): the attachment strip above
			// the box grows for 0.2s and pushes the box DOWN without resizing it, so size alone missed
			// it. The key therefore includes the position, and the card around the box is observed
			// as well, since it grows with the strip.
			var lastLayout = '';
			var layoutOf = function () {
				return (
					box.clientWidth + 'x' + box.clientHeight + '@' + box.offsetLeft + ',' + box.offsetTop
				);
			};
			var ro = new ResizeObserver(function () {
				if (layoutOf() !== lastLayout && decorated === box) show();
				lastLayout = layoutOf();
			});
			ro.observe(box);
			if (box.parentNode && box.parentNode.nodeType === 1) ro.observe(box.parentNode);
		}

		function buildOverlay() {
			overlay = document.createElement('div');
			overlay.className = 'sug-ghost';
			typedSpan = document.createElement('span');
			typedSpan.className = 'sug-ghost-typed';
			restSpan = document.createElement('span');
			restSpan.className = 'sug-ghost-rest';
			var tail = document.createElement('span');
			tail.className = 'sug-ghost-tail';
			lastSpan = document.createElement('span');
			lastSpan.className = 'sug-ghost-rest';
			arrowBtn = document.createElement('button');
			arrowBtn.type = 'button';
			arrowBtn.className = 'sug-go';
			arrowBtn.tabIndex = -1;
			arrowBtn.innerHTML = ARROW_SVG;
			// Keep focus in the box so a phone keyboard stays open.
			arrowBtn.addEventListener('mousedown', function (evt) {
				evt.preventDefault();
			});
			arrowBtn.addEventListener('click', function () {
				controller.accept();
			});
			[typedSpan, restSpan, lastSpan].forEach(function (span) {
				span.setAttribute('aria-hidden', 'true');
			});
			tail.appendChild(lastSpan);
			tail.appendChild(arrowBtn);
			overlay.appendChild(typedSpan);
			overlay.appendChild(restSpan);
			overlay.appendChild(tail);
		}

		function stretchForOverlay(box) {
			// The remainder may wrap below the typed text; grow the box to show it, up to the
			// screen's own limit.
			var needed = overlay.offsetHeight;
			var frame = box.offsetHeight - box.clientHeight;
			if (needed <= box.clientHeight + 1) return;
			var target = Math.min(needed + frame, heightCap(box));
			if (target <= box.offsetHeight) return;
			heightBefore = box.style.height;
			box.style.height = target + 'px';
			heightSet = box.style.height;
		}

		/* Lay out `typed` + `rest` exactly the way the box would: the typed part invisible (it only
		 * reserves its space), the remainder in grey after it, and the ">" bound to the last word.
		 * An empty box is drawn the same way with nothing typed. Screen readers still get the
		 * suggestion as the box's placeholder, but the box hides that text (.sug-ghosted) and this
		 * overlay shows it, so the ">" sits right after the last word and a multi-line suggestion is
		 * not cut after its first line. */
		function drawGhost(box, typed, rest) {
			var row = box.parentNode;
			if (!row) {
				hideOverlay();
				return;
			}
			if (!overlay) buildOverlay();
			arrowBtn.setAttribute('aria-label', label('sug.use'));
			arrowBtn.title = label('sug.use');
			// Directly after the box, so it paints above a box with its own background (Teams).
			if (overlay.parentNode !== row || overlay.previousSibling !== box) {
				row.insertBefore(overlay, box.nextSibling || null);
			}
			if (overlayBox && overlayBox !== box) restoreHeight(overlayBox);
			overlayBox = box;
			follow(box);
			var pieces = splitLast(rest);
			typedSpan.textContent = typed;
			restSpan.textContent = pieces[0];
			lastSpan.textContent = pieces[1];
			overlay.hidden = false;
			box.classList.add('sug-ghosted');
			if (typeof getComputedStyle !== 'function' || !overlay.style) return;
			// Owner, 17/11/2026 (Teams screenshot: the grey suggestion over the "is typing" line): the
			// overlay used to be positioned against an element higher up, so a line appearing above
			// the input later (typing notice, a pill, a goal bar) moved the input and not the
			// suggestion. Positioned against the input's own row, both always move together.
			if (row.style && getComputedStyle(row).position === 'static') row.style.position = 'relative';
			var computed = getComputedStyle(box);
			COPIED_STYLES.forEach(function (prop) {
				overlay.style[prop] = computed[prop];
			});
			restoreHeight(box);
			overlay.style.width = box.clientWidth + 'px';
			overlay.style.height = 'auto';
			stretchForOverlay(box);
			overlay.style.top = box.offsetTop + box.clientTop + 'px';
			overlay.style.left = box.offsetLeft + box.clientLeft + 'px';
			overlay.style.width = box.clientWidth + 'px';
			overlay.style.height = box.clientHeight + 'px';
			overlay.scrollTop = box.scrollTop;
		}

		function hide() {
			if (decorated) {
				decorated.placeholder = savedPlaceholder;
				decorated.classList.remove('has-suggest');
				decorated = null;
			}
			hideOverlay();
		}

		function show() {
			var box = currentBox();
			var sentence = box && shared.enabled && !box.disabled ? pick(box.value) : '';
			if (!sentence) {
				hide();
				return;
			}
			if (decorated !== box) {
				hide();
				savedPlaceholder = box.placeholder;
				decorated = box;
			}
			box.classList.add('has-suggest');
			box.placeholder = box.value ? savedPlaceholder : sentence;
			drawGhost(box, box.value, restOf(box.value, sentence));
		}

		// Completing a draft that has moved away from the suggestion

		function wantsLive(box) {
			if (!box || box.disabled || !shared.enabled || !shared.live || !chatContext) return false;
			if (liveSpent >= (shared.live.max || 0)) return false;
			if (!liveDraft(box.value) || draftsAsked[box.value] || pick(box.value)) return false;
			if (box.selectionStart != null && box.selectionStart !== box.value.length) return false;
			return document.activeElement === box && !quietNow();
		}

		function scheduleLive() {
			clearTimeout(liveTimer);
			liveTimer = 0;
			if (!wantsLive(currentBox())) return;
			liveTimer = setTimeout(requestLive, shared.live.wait_ms || 600);
		}

		function requestLive() {
			liveTimer = 0;
			var box = currentBox();
			// One request at a time; when its answer arrives it schedules the next itself.
			if (liveInFlight || !wantsLive(box)) return;
			// During IME composition (Vietnamese, Japanese) the text is not final: retry after the
			// same pause.
			if (composingNow()) {
				scheduleLive();
				return;
			}
			var draft = box.value;
			var mine = generation;
			liveInFlight = true;
			liveSpent++;
			draftsAsked[draft] = 1;
			liveAbort = newAbort();
			// If the draft already is the whole suggestion there is no other direction to hint at.
			var hint = toNfc(turnGuess) === toNfc(draft) ? '' : turnGuess;
			askServer({ context: chatContext, draft: draft, hint: hint }, abortSignal(liveAbort))
				.then(function (reply) {
					if (mine !== generation) return;
					liveInFlight = false;
					if (reply && reply.off) shared.enabled = false;
					// The server was busy with another draft, so this one did not count.
					if (reply && reply.busy) liveSpent--;
					// Prefer the server's spelling of the full sentence when it matches what was
					// typed ("chi danh dau" typed, "chỉ đánh dấu" returned); otherwise append its
					// continuation to the typed text.
					if (reply && reply.text) {
						var matches = reply.full && restOf(draft, reply.full);
						liveSentence = matches ? reply.full : draft + reply.text;
					}
					show();
					scheduleLive();
				})
				.catch(function () {
					if (mine === generation) liveInFlight = false;
				});
		}

		function cancel(abortController) {
			if (!abortController) return;
			try {
				abortController.abort();
			} catch (err) {}
		}

		var controller = {
			request: function (context) {
				controller.clear();
				var mine = generation;
				var shaped = shapeContext(context);
				var last = shaped[shaped.length - 1];
				if (!last || last.role !== 'assistant') return Promise.resolve('');
				return load().then(function () {
					if (!shared.enabled || mine !== generation) return '';
					chatContext = shaped;
					guessAbort = newAbort();
					return askServer({ context: shaped }, abortSignal(guessAbort))
						.then(function (reply) {
							if (mine !== generation) return '';
							if (reply && reply.off) shared.enabled = false;
							if (reply && 'live' in reply) shared.live = reply.live || null;
							turnGuess = (reply && reply.text) || '';
							show();
							scheduleLive();
							return turnGuess;
						})
						.catch(function () {
							return '';
						});
				});
			},
			clear: function () {
				generation++;
				cancel(guessAbort);
				guessAbort = null;
				cancel(liveAbort);
				liveAbort = null;
				clearTimeout(liveTimer);
				liveTimer = 0;
				liveInFlight = false;
				liveSpent = 0;
				draftsAsked = {};
				chatContext = null;
				turnGuess = '';
				liveSentence = '';
				hide();
			},
			// After the screen rebuilt its composer or translated the placeholder.
			refresh: function () {
				if (decorated && !decorated.isConnected) decorated = null;
				show();
			},
			// The screen has just fitted the box to its text, which discards any height set here.
			onInput: function () {
				heightBefore = null;
				heightSet = '';
				show();
				scheduleLive();
			},
			onKeydown: function (e) {
				var box = currentBox();
				if (!box) return false;
				var composing = composingNow() || !!e.isComposing;
				var sentence = pick(box.value);
				var wholeKey = acceptsKey(e, box.value, sentence, composing);
				var wordOnly = !wholeKey && acceptsWordKey(e, box, sentence, composing);
				if (!wordOnly && !wholeKey) return false;
				e.preventDefault();
				controller.accept(wordOnly);
				return true;
			},
			// Put the suggestion in the box, whole or (wordOnly) just its next word. Text typed with
			// other diacritics or case ("em sua") takes the suggestion's own spelling.
			accept: function (wordOnly) {
				var box = currentBox();
				var sentence = box ? pick(box.value) : '';
				var rest = sentence ? restOf(box.value, sentence) : '';
				if (!rest) return false;
				var text = sentence;
				if (wordOnly) {
					var keep = sentence.length - rest.length + nextWord(rest).length;
					text = sentence.slice(0, keep);
				}
				// A sentence taken whole stays on offer until it is sent: nothing shows while the box
				// holds all of it, and deleting part of it brings the remainder back.
				box.value = text;
				try {
					box.focus();
					box.setSelectionRange(text.length, text.length);
				} catch (err) {}
				show();
				// The screen fits the box to the new text and calls onInput(), which redraws the rest.
				box.dispatchEvent(new Event('input', { bubbles: true }));
				return true;
			},
			current: function () {
				return turnGuess;
			},
			// What Tab would add right now; empty when nothing is offered.
			showing: function () {
				var box = currentBox();
				return box ? restOf(box.value, pick(box.value)) : '';
			},
		};

		// The interface language changed while a suggestion was up: remember the translated placeholder.
		window.addEventListener('naota:i18n', function () {
			if (!decorated) return;
			var key = decorated.getAttribute('data-i18n-ph');
			if (key) savedPlaceholder = label(key);
			show();
		});
		attached.push(controller);
		return controller;
	}

	// The switch in the composer "+" menu: one row whose hint reads On or Off.
	function registerMenu() {
		var menu = window.NaotaComposerMenu;
		if (!menu || !menu.register) return false;
		load();
		menu.register({
			id: 'suggest-next',
			order: 90,
			label: 'sug.menu',
			icon: '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 12h12M12 6l6 6-6 6M20 5v14"/></svg>',
			hint: function () {
				return label(shared.enabled ? 'sug.on' : 'sug.off');
			},
			run: function () {
				setEnabled(!shared.enabled);
			},
		});
		return true;
	}
	if (!registerMenu()) document.addEventListener('DOMContentLoaded', registerMenu);

	window.NaotaSuggest = {
		attach: attach,
		setEnabled: setEnabled,
		enabled: function () {
			return shared.enabled;
		},
		acceptsKey: acceptsKey,
		acceptsWordKey: acceptsWordKey,
		shapeContext: shapeContext,
		restOf: restOf,
	};
})();
