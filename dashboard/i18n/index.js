// Dashboard translations, with NO build step and NO outside library.
//
// Naota's dashboard is plain JS served through StaticFiles: no webpack, no vite, no bundler. So
// none of the "industry standard" i18n kits fit, which is fine: what this needs is far smaller
// than a heavy framework.
//
// THREE RULES, each one there to prevent a specific accident:
//
// 1. KEYS ARE NESTED ASCII NAMES, never the Vietnamese sentence itself.
//    With the sentence as the key, fixing one typo in the Vietnamese text breaks the
//    translation in every other language, a needless breakage that is hard to trace.
//
// 2. FALLBACK GOES <chosen language> -> en -> vi -> the key itself.
//    `vi.json` holds 100% of the keys by definition, since it is extracted from the running
//    code. So a half-finished translation NEVER leaves an empty label or a bare key on screen.
//    English comes BEFORE Vietnamese in that chain: a Japanese reader who meets an untranslated
//    spot can read English, not Vietnamese.
//
// When nobody has picked a language on this device, the BROWSER LANGUAGE decides (in the order of
// navigator.languages, the first one that has a dictionary), and English when none matches. A
// choice already made (localStorage) is kept. An existing user whose browser is set to English is
// not switched silently either: console.js reads the `ui_lang` saved on the server and applies it
// (see `daChon()`).
//
// 3. DICTIONARIES ARE DATA, NOT HTML.
//    Values never carry tags. To bold part of a sentence, split the string. HTML in a dictionary
//    opens an XSS hole that nobody remembers to close a few months later.
(function () {
	'use strict';

	// BASE is the dictionary that has EVERY key (extracted from the code); FALLBACK is the language for
	// someone who chose nothing and whose browser matches no dictionary. Two different jobs, so two
	// constants: do not merge them.
	var BASE = 'vi';
	var FALLBACK = 'en';
	var STORAGE_KEY = 'naota.ui_lang';
	var RELOAD_MARK_KEY = 'naota.i18n_reload_at';
	var LANG_CODE = /^[a-z]{2,3}$/;
	var COOKIE_MAX_AGE = 31536000; // one year, in seconds

	var current = FALLBACK;
	var chosenDict = {}; // the language in use
	var englishDict = {}; // English, the first fallback (empty while vi is chosen: not needed)
	var baseDict = {}; // vi, always loaded, the last fallback
	var ready = false;
	var userChose = false; // true = the user picked the language, it was not guessed from the browser
	var generation = 0; // when init() calls overlap, only the NEWEST one may store its result
	var pending = {}; // code -> Promise<dictionary | null>, so probing the browser never loads twice
	var openedAt = Date.now();
	var retryTimer = 0; // retry while the base dictionary does not arrive (see waitForServer)

	// Run `work` and hand back its result, or `fallback` when it throws: storage switched off in
	// private mode, a blocked cookie, a browser too old for an API. None of those may break the page.
	function quietly(work, fallback) {
		try {
			return work();
		} catch (e) {
			return fallback;
		}
	}

	function readSaved() {
		return quietly(function () {
			return localStorage.getItem(STORAGE_KEY) || '';
		}, '');
	}
	// In private mode nothing is kept, and the guess simply runs again next time.
	function save(code) {
		quietly(function () {
			localStorage.setItem(STORAGE_KEY, code);
		});
	}

	// The first value found for `name` in the chosen language, then English, then Vietnamese.
	function lookup(name) {
		var layers = [chosenDict, englishDict, baseDict];
		for (var i = 0; i < layers.length; i++) {
			var value = layers[i][name];
			if (value != null) return value;
		}
		return null;
	}

	// Look up a key. `vars` is an object whose fields fill the {name} slots.
	//
	// `count` is special: a language with plural forms (English) defines `key.one` and
	// `key.other`, one without them (Vietnamese) only `key.other`. ICU MessageFormat is
	// deliberately NOT pulled in for this single job.
	function t(key, vars) {
		var name = String(key || '');
		var value = null;
		if (vars && typeof vars.count === 'number') {
			value = lookup(name + (vars.count === 1 ? '.one' : '.other'));
			if (value == null) value = lookup(name + '.other');
		}
		if (value == null) value = lookup(name);
		// Only reached when even vi.json lacks the key, which is a real bug.
		if (value == null) return name;
		return String(value).replace(/\{(\w+)\}/g, function (slot, field) {
			return vars && vars[field] != null ? String(vars[field]) : slot;
		});
	}

	// Attribute -> what it fills. Together they cover every place text shows up in index.html:
	//   data-i18n        -> the text content
	//   data-i18n-title  -> the tooltip
	//   data-i18n-aria   -> the screen reader label
	//   data-i18n-ph     -> an input's placeholder
	//   data-i18n-empty  -> data-empty-hint, the sentence CSS draws while a box is empty
	//                       (`content: attr(data-empty-hint)`)
	var DOM_TARGETS = [
		['data-i18n', null],
		['data-i18n-title', 'title'],
		['data-i18n-aria', 'aria-label'],
		['data-i18n-ph', 'placeholder'],
		['data-i18n-empty', 'data-empty-hint'],
	];

	/* Translate the static DOM of index.html. Text goes in through textContent, never innerHTML:
	 * see rule 3 at the top of this file. */
	function applyDom(scope) {
		var root = scope || document;
		// t() hands back the key ITSELF when even the base dictionary lacks it. Do NOT write then:
		// the Vietnamese text already in the HTML is readable, while writing fills the screen with
		// `bar.input_ph`. This really happens: an old dictionary cached across an update.
		var translated = function (el, attr) {
			var name = el.getAttribute(attr);
			var text = t(name);
			return text === name ? null : text;
		};
		DOM_TARGETS.forEach(function (pair) {
			var source = pair[0];
			var target = pair[1];
			root.querySelectorAll('[' + source + ']').forEach(function (el) {
				var text = translated(el, source);
				if (text === null) return;
				if (target) el.setAttribute(target, text);
				else el.textContent = text;
			});
		});
	}

	/* Fetch one dictionary. Resolves to `null` when there is NO file (404, offline), so the browser
	 * probe can tell "no translation for this language" apart from "an empty dictionary". */
	function fetchDict(code) {
		if (!LANG_CODE.test(String(code || ''))) return Promise.resolve(null);
		if (pending[code]) return pending[code];
		// cache: 'no-cache' means ALWAYS ask the server again (a cheap 304 when unchanged). This URL
		// has no `?v=`, so without it the browser caches by heuristic and keeps the OLD dictionary
		// across an update: new code asks for new keys, the old dictionary lacks them, and the whole
		// page prints raw keys such as `models.st_connected`.
		var request = fetch('/static/i18n/' + code + '.json', { cache: 'no-cache' })
			.then(function (res) {
				return res.ok ? res.json() : null;
			})
			.catch(function () {
				return null;
			});
		// A failure leaves the cache, so the next attempt (once the network is back) tries again.
		pending[code] = request.then(function (dict) {
			if (!dict) delete pending[code];
			return dict;
		});
		return pending[code];
	}
	function fetchDictOrEmpty(code) {
		return fetchDict(code).then(function (dict) {
			return dict || {};
		});
	}

	/* The browser's language codes, shortened ("en-US" -> "en"), in its order of preference. */
	function browserLanguages() {
		var codes = [];
		try {
			var nav = typeof navigator !== 'undefined' ? navigator : null;
			var listed = nav
				? nav.languages && nav.languages.length
					? nav.languages
					: [nav.language]
				: [];
			listed = listed || [];
			for (var i = 0; i < listed.length; i++) {
				var code = String(listed[i] || '')
					.toLowerCase()
					.split(/[-_]/)[0];
				if (code && codes.indexOf(code) < 0) codes.push(code);
			}
		} catch (e) {
			// An unusual browser: treat its language as unknown.
		}
		return codes;
	}

	/* The first browser language that HAS a dictionary, else FALLBACK. The client keeps no list of
	 * languages: it asks for the file directly, so adding `xx.json` is all it takes. */
	function guessFromBrowser() {
		var codes = browserLanguages();
		function tryFrom(i) {
			if (i >= codes.length) return Promise.resolve(FALLBACK);
			var code = codes[i];
			if (code === BASE || code === FALLBACK) return Promise.resolve(code);
			return fetchDict(code).then(function (dict) {
				return dict ? code : tryFrom(i + 1);
			});
		}
		return tryFrom(0);
	}

	// The language that ends up shown, the base, English and its own dictionary already in hand.
	function settle(lang, dicts) {
		// A saved language whose dictionary is gone shows English, and the server is told English too,
		// rather than a page tagged "de" full of English text. The saved choice itself stays, so a
		// dictionary that merely failed to load this time is back on the next load.
		var third = lang !== BASE && lang !== FALLBACK;
		var shown = third && !dicts[2] ? FALLBACK : lang;
		baseDict = dicts[0] || {};
		englishDict = dicts[1] || {};
		if (shown === BASE) chosenDict = baseDict;
		else if (shown === FALLBACK) chosenDict = englishDict;
		else chosenDict = dicts[2] || {};
		return shown;
	}

	// Tell the server which language this device reads: every later request (fetch, images, SSE)
	// carries the cookie on its own, and localefmt.chu() on the server answers in that language. A
	// cookie rather than a header, so the hundreds of fetch calls across the dashboard stay as they
	// are.
	function tellServer() {
		// With cookies blocked the server falls back to the whole machine's ui_lang.
		var cookie =
			'naota_lang=' +
			encodeURIComponent(current) +
			'; path=/; max-age=' +
			COOKIE_MAX_AGE +
			'; SameSite=Lax';
		quietly(function () {
			document.cookie = cookie;
		});
	}

	// Load the dictionaries. Called ONCE at start-up, BEFORE drawing.
	//
	// `vi` is always loaded, even when another language is chosen: it is the safety net of the
	// fallback rule, and without it a missing key would reach the screen as a technical string.
	// `en` is added when a third language is chosen (the middle step of the fallback).
	function init(code) {
		var mine = ++generation;
		var saved = code || readSaved();
		userChose = !!saved;
		var picking = saved ? Promise.resolve(saved) : guessFromBrowser();
		return picking
			.then(function (lang) {
				var loads = [
					fetchDictOrEmpty(BASE),
					lang !== BASE ? fetchDictOrEmpty(FALLBACK) : Promise.resolve({}),
				];
				// null = no such dictionary
				if (lang !== BASE && lang !== FALLBACK) loads.push(fetchDict(lang));
				return Promise.all(loads).then(function (dicts) {
					return [lang, dicts];
				});
			})
			.then(function (loaded) {
				// A newer init() has started since: do not overwrite what it will store.
				if (mine !== generation) return current;
				var dicts = loaded[1];
				// An empty base dictionary means it did not load (vi.json is never empty): wait for the
				// server, then recover (see waitForServer).
				if (!dicts[0] || !Object.keys(dicts[0]).length) waitForServer(code, 0);
				current = settle(loaded[0], dicts);
				ready = true;
				quietly(function () {
					document.documentElement.setAttribute('lang', current);
				});
				tellServer();
				applyDom();
				// Let the rest of the dashboard know the dictionary is here. Alpine cannot watch a plain
				// object, so anything that draws labels through `t()` listens for this event and redraws.
				// A very old browser without CustomEvent still works; it just does not redraw by itself.
				quietly(function () {
					window.dispatchEvent(new CustomEvent('naota:i18n', { detail: { lang: current } }));
				});
				scheduleSweeps();
				return current;
			});
	}

	/* A safety net for text drawn BEFORE the dictionary arrived. Several parts (the left menu's
	 * captions, buttons in the file tree, the line under a pinned file) call t() before the
	 * dictionary is in, get the raw key back (`page.chat.label`, `app.pin_meta`) and never redraw on
	 * "naota:i18n". Once the dictionary is here the whole page is swept: any text or attribute that
	 * is EXACTLY a key the dictionary has gets its translation. A key that needs values (its
	 * translation holds a "{") is skipped, since the values are unknown. Two more sweeps follow for
	 * whatever is drawn right after the event. */
	var KEY_SHAPE = /^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$/;
	var SWEPT_ATTRIBUTES = ['title', 'aria-label', 'placeholder'];
	var SHOW_TEXT = 4; // NodeFilter.SHOW_TEXT
	var SWEEP_DELAYS = [0, 1000, 4000];
	var owns = Object.prototype.hasOwnProperty;

	// The translation of `text` when it is exactly a known key without slots; null otherwise.
	function translateLeftover(text) {
		var name = String(text || '').trim();
		if (!KEY_SHAPE.test(name)) return null;
		if (!owns.call(chosenDict, name) && !owns.call(baseDict, name)) return null;
		var value = t(name);
		return value && value !== name && value.indexOf('{') < 0 ? value : null;
	}

	function quetMaSot(root) {
		var scope = root || (typeof document !== 'undefined' ? document.body : null);
		if (!scope || !scope.querySelectorAll) return 0;
		var fixed = 0;
		var tagged = scope.querySelectorAll('[title],[aria-label],[placeholder]');
		for (var i = 0; i < tagged.length; i++) {
			SWEPT_ATTRIBUTES.forEach(function (attr) {
				var before = tagged[i].getAttribute(attr);
				var after = before && translateLeftover(before);
				if (after) {
					tagged[i].setAttribute(attr, after);
					fixed++;
				}
			});
		}
		if (typeof document !== 'undefined' && document.createTreeWalker) {
			var walker = document.createTreeWalker(scope, SHOW_TEXT, null);
			for (var node = walker.nextNode(); node; node = walker.nextNode()) {
				var text = translateLeftover(node.nodeValue);
				if (text) {
					node.nodeValue = text;
					fixed++;
				}
			}
		}
		return fixed;
	}

	function scheduleSweeps() {
		if (typeof document === 'undefined') return;
		SWEEP_DELAYS.forEach(function (delay) {
			setTimeout(function () {
				// The safety net must never break the page.
				quietly(quetMaSot);
			}, delay);
		});
	}

	/* The BASE dictionary did not arrive (seen on iPhone). Right after pressing Update the page
	 * reloads while the server (or the Cloudflare tunnel in front of it) is still starting: vi.json,
	 * /version and /settings all get an HTML error page instead of JSON. The whole screen prints keys
	 * (`nav.group.bo_nao`), the version is stuck on its placeholder, and Safari says "The string did
	 * not match the expected pattern" (its words for JSON.parse meeting HTML). Nothing retried, so
	 * the page stayed like that even once the server was up. Now vi.json is retried (after 1, 2, 4,
	 * 8 seconds, then every 8 seconds); once it arrives:
	 * - a page opened in the last 2 minutes with an empty chat box RELOADS once, since everything
	 *   else it loaded at open broke as well;
	 * - otherwise (the user is typing) only the dictionaries are loaded again and the text redrawn,
	 *   without taking the page away from them.
	 * The reload time is kept in sessionStorage, so it can never become a reload loop. */
	var FRESH_PAGE_MS = 120000;
	var RELOAD_GAP_MS = 30000;
	var MAX_RETRY_MS = 8000;

	function shouldReload() {
		if (Date.now() - openedAt > FRESH_PAGE_MS) return false;
		return quietly(function () {
			var input = document.getElementById('chatInput');
			if (input && input.value.trim()) return false;
			var lastReload = Number(sessionStorage.getItem(RELOAD_MARK_KEY) || 0);
			var reloadedLately = Date.now() - lastReload < RELOAD_GAP_MS;
			if (!reloadedLately) sessionStorage.setItem(RELOAD_MARK_KEY, String(Date.now()));
			return !reloadedLately;
		}, false);
	}

	function waitForServer(code, attempt) {
		if (retryTimer) return;
		var delay = Math.min(1000 * Math.pow(2, attempt), MAX_RETRY_MS);
		retryTimer = setTimeout(function () {
			retryTimer = 0;
			fetchDict(BASE).then(function (dict) {
				if (!dict) waitForServer(code, attempt + 1);
				else if (shouldReload()) location.reload();
				else init(code);
			});
		}, delay);
	}

	function setLang(code) {
		if (!code) return Promise.resolve(current);
		save(code);
		// Picking EXACTLY the language guessed from the browser is still a choice: it is stored so the
		// next visit does not guess, but the dictionaries need no reload.
		if (code === current && ready) {
			userChose = true;
			return Promise.resolve(current);
		}
		return init(code);
	}

	// The shown name of a GROUP / CATEGORY that DATA brings in (the Connections catalogue, Naota
	// Store). The original value is Vietnamese and serves as the filter KEY (`data-cat`,
	// `data-kho-nhom`), so it is not changed at the source, only when DRAWN. It finds the `cat.*`
	// key whose Vietnamese text equals the original name and uses that key's translation, so this
	// code holds no Vietnamese string. An unknown name (set by a community pack) stays as it is. The
	// catalogue's machine code `ban-hang` is the one ASCII exception.
	var MACHINE_GROUPS = { 'ban-hang': 'cat.ban_hang' };

	function categoryKey(name) {
		if (MACHINE_GROUPS[name]) return MACHINE_GROUPS[name];
		for (var key in baseDict) {
			if (key.indexOf('cat.') === 0 && baseDict[key] === name) return key;
		}
		return '';
	}

	function catLabel(value) {
		var name = String(value == null ? '' : value).trim();
		if (!name) return '';
		var key = categoryKey(name);
		if (!key) return name;
		var label = t(key);
		return label === key ? name : label;
	}

	window.NaotaI18n = {
		t,
		catLabel,
		init,
		setLang,
		applyDom,
		quetMaSot,
		lang: function () {
			return current;
		},
		ready: function () {
			return ready;
		},
		/* true = this device CHOSE a language (kept in localStorage), false = it is guessed from the
		 * browser. console.js uses this to decide whether to apply the server's `ui_lang`. */
		daChon: function () {
			return userChose;
		},
		/* The locale for toLocaleString/toLocaleDateString. The dashboard must NOT hard-code "vi-VN"
		 * anywhere any more: that kind of scattering is exactly what made adding a language costly. */
		locale: function () {
			return t('_meta.number_locale') || 'vi-VN';
		},
	};
	// Short alias: `t('nav.viec')` reads better than `NaotaI18n.t('nav.viec')` where HTML is built.
	window.t = t;

	// Load RIGHT AWAY, without waiting to be called. This script is first in index.html's list, so
	// it starts as early as possible; the scripts after it still run at once (fetch is async) and
	// redraw by themselves when they hear "naota:i18n".
	init();
})();
