/* editor-autosave.js: the file editors write by themselves, the way Google Docs does.

   Why it exists: someone was rewriting an email draft in the note editor when a two-finger touchpad swipe sent
   the browser Back, and everything typed after the last Save press vanished. That happened more than once in a
   single evening, because the editors only wrote the file on Save or Ctrl+S.

   For every open editor this module:
   - writes the file roughly a second after the typing stops (WRITE_PAUSE_MS); toolbar actions that change the
     text without firing an input event call poke() instead;
   - shortly after each change, keeps a copy of the unsaved text in this browser (localStorage). If the tab closes
     or crashes before the write lands, opening the same file again restores those words, but only while the file
     on disk is still the version the copy was taken from. When the file changed in the meantime (Naota edited it)
     the disk wins and the copy is thrown away;
   - sends one last write with fetch keepalive when the page is hidden or unloaded, and has the browser ask before
     leaving while anything is still unsaved;
   - puts the class nt-editing on html while an editor is open. style.css uses it to switch off horizontal
     overscroll, so a touchpad swipe can no longer turn into the Back gesture (Chrome, Edge).

   The editor itself does the writing (save(content, {keepalive}) -> Promise<bool>) and shows the status through
   onStatus ("idle", "dirty", "saving", "saved", "error"). hash and pickDraft have no side effects, so the node tests
   call them directly. */
(function () {
	'use strict';

	var WRITE_PAUSE_MS = 1200; // quiet time after typing before the file is written
	var COPY_PAUSE_MS = 500; // quiet time before the local copy is refreshed
	var RETRY_AFTER_MS = 5000; // wait before a failed write is attempted again
	var COPY_KEY_PREFIX = 'naota.draft.';
	var COPY_LIFETIME_MS = 7 * 24 * 3600 * 1000;
	var KEEPALIVE_LIMIT = 60000; // browsers reject keepalive bodies over 64 KB

	function asText(value) {
		return String(value == null ? '' : value);
	}

	// A short fingerprint of some text, its length plus an FNV-1a hash. It tells whether the file on disk is still
	// the one a local copy started from, without storing the whole file a second time.
	function hash(value) {
		var text = asText(value);
		var acc = 0x811c9dc5;
		for (var at = 0; at < text.length; at++) {
			acc = Math.imul(acc ^ text.charCodeAt(at), 0x01000193) >>> 0;
		}
		return text.length + ':' + acc.toString(16);
	}

	// What to put back when a file opens: the stored copy, provided it was taken from exactly the current disk text,
	// is recent enough, and actually differs from the disk. Anything else gives null.
	function pickDraft(copy, disk, now) {
		var usable =
			!!copy &&
			typeof copy.text === 'string' &&
			typeof copy.base === 'string' &&
			copy.base === hash(disk) &&
			now - Number(copy.ts) < COPY_LIFETIME_MS &&
			copy.text !== asText(disk);
		return usable ? copy.text : null;
	}

	// localStorage when the browser allows it, otherwise null (private mode, node).
	function localBox() {
		try {
			if (typeof localStorage === 'undefined') return null;
			return localStorage;
		} catch (err) {
			return null;
		}
	}

	// Runs fn(box, fullKey) when storage and a key are available; any storage error yields `fallback`.
	function withBox(key, fallback, fn) {
		var box = localBox();
		if (!box || !key) return fallback;
		try {
			return fn(box, COPY_KEY_PREFIX + key);
		} catch (err) {
			return fallback; // storage full or blocked: the server write still happens
		}
	}
	function loadCopy(key) {
		return withBox(key, null, function (box, full) {
			return JSON.parse(box.getItem(full) || 'null');
		});
	}
	function storeCopy(key, record) {
		withBox(key, undefined, function (box, full) {
			box.setItem(full, JSON.stringify(record));
		});
	}
	function forgetCopy(key) {
		withBox(key, undefined, function (box, full) {
			box.removeItem(full);
		});
	}

	// True when a body of this size can still be sent with keepalive.
	function fitsKeepalive(body) {
		var text = String(body || '');
		try {
			return new Blob([text]).size < KEEPALIVE_LIMIT;
		} catch (err) {
			return text.length < KEEPALIVE_LIMIT / 3;
		}
	}

	var openEditors = []; // controllers of the editors currently open

	function refreshPageClass() {
		try {
			document.documentElement.classList.toggle('nt-editing', openEditors.length > 0);
		} catch (err) {
			/* no document under node */
		}
	}

	// Treats a rejected or false save as a failure and anything else as success.
	function settled(promise) {
		return promise.then(
			function (result) {
				return result !== false;
			},
			function () {
				return false;
			},
		);
	}

	// opts: key (brain + path), original (the file as read from disk), get() -> the text in the editor,
	//   baseline (text that counts as saved right now, defaults to get()), save(content, {keepalive}) -> Promise<bool>,
	//   sources (elements whose input events signal a change), apply(text) (loads a restored copy into the editor),
	//   onStatus(state), onRestored(), delay.
	function attach(opts) {
		var cfg = opts || {};
		var ended = false;
		var writeTimer = 0;
		var copyTimer = 0;
		var pending = null;
		var shown = '';
		var origin = hash(cfg.original);
		var lastSaved = null;
		try {
			lastSaved = String(cfg.baseline != null ? cfg.baseline : cfg.get());
		} catch (err) {
			lastSaved = null;
		}
		var pause = cfg.delay || WRITE_PAUSE_MS;

		function report(next) {
			if (next === shown) return;
			shown = next;
			if (!cfg.onStatus) return;
			try {
				cfg.onStatus(next);
			} catch (err) {
				/* a display problem must not stop saving */
			}
		}
		function readEditor() {
			try {
				var text = cfg.get();
				return text == null ? null : String(text);
			} catch (err) {
				return null;
			}
		}
		function hasChanges() {
			var text = readEditor();
			return text != null && lastSaved != null && text !== lastSaved;
		}
		function stopWriteTimer() {
			clearTimeout(writeTimer);
			writeTimer = 0;
		}

		function saveCopy() {
			clearTimeout(copyTimer);
			copyTimer = 0;
			var text = readEditor();
			if (text == null) return;
			if (text !== lastSaved) {
				storeCopy(cfg.key, { base: origin, text: text, ts: Date.now() });
			} else {
				forgetCopy(cfg.key);
			}
		}

		function afterWrite(text, ok) {
			if (!ok) {
				report('error');
				if (!ended) {
					saveCopy();
					planWrite(RETRY_AFTER_MS);
				}
				return false;
			}
			lastSaved = text;
			origin = hash(text);
			if (readEditor() === text) {
				forgetCopy(cfg.key);
				report('saved');
			} else if (!ended) {
				report('dirty');
				saveCopy();
				planWrite(WRITE_PAUSE_MS);
			}
			return true;
		}

		function send(text, keepalive) {
			report('saving');
			var attempt = settled(
				Promise.resolve().then(function () {
					return cfg.save(text, { keepalive: !!keepalive && fitsKeepalive(text) });
				}),
			).then(function (ok) {
				if (pending === attempt) pending = null;
				return afterWrite(text, ok);
			});
			pending = attempt;
			return attempt;
		}

		// Writes right away when something changed. A write already under way is awaited first, then whatever is
		// newer than it goes out.
		function flushNow(keepalive) {
			stopWriteTimer();
			if (pending) {
				return pending.then(function (ok) {
					var text = readEditor();
					var newer = text != null && text !== lastSaved;
					return newer ? send(text, keepalive) : ok;
				});
			}
			var text = readEditor();
			if (text == null || lastSaved == null) return Promise.resolve(true);
			if (text !== lastSaved) return send(text, keepalive);
			forgetCopy(cfg.key);
			return Promise.resolve(true);
		}

		function planWrite(wait) {
			clearTimeout(writeTimer);
			writeTimer = setTimeout(function () {
				writeTimer = 0;
				if (!ended) flushNow(false);
			}, wait || pause);
		}

		function nudge() {
			if (ended) return;
			if (hasChanges()) {
				report('dirty');
				clearTimeout(copyTimer);
				copyTimer = setTimeout(saveCopy, COPY_PAUSE_MS);
				planWrite(pause);
			} else {
				stopWriteTimer();
			}
		}

		var watched = (cfg.sources || []).filter(Boolean);
		for (var w = 0; w < watched.length; w++) watched[w].addEventListener('input', nudge);

		function finalWrite(text) {
			return settled(
				Promise.resolve().then(function () {
					return cfg.save(text, { keepalive: fitsKeepalive(text) });
				}),
			).then(function (ok) {
				if (ok) forgetCopy(cfg.key);
				return ok;
			});
		}

		// The editor is going away (closed, or another file opened): the last words get written and stay in the
		// local copy until that lands. With `discard` (the file was just deleted) nothing is written and the local copy
		// is dropped, so the deleted file does not come back.
		function shutDown(discard) {
			if (ended) return Promise.resolve(true);
			var unsaved = !discard && hasChanges();
			if (unsaved) saveCopy();
			if (discard) forgetCopy(cfg.key);
			ended = true;
			clearTimeout(writeTimer);
			clearTimeout(copyTimer);
			watched.forEach(function (node) {
				node.removeEventListener('input', nudge);
			});
			var slot = openEditors.indexOf(controller);
			if (slot !== -1) openEditors.splice(slot, 1);
			refreshPageClass();
			var nothingLeft = discard || (!unsaved && !pending);
			if (nothingLeft) return Promise.resolve(true);
			var text = readEditor();
			var before = pending || Promise.resolve(true);
			return before.then(function () {
				return text == null || text === lastSaved ? true : finalWrite(text);
			});
		}

		var controller = {
			flush: function () {
				return flushNow(false);
			},
			poke: nudge,
			close: shutDown,
			dirty: function () {
				return !ended && (hasChanges() || !!pending);
			},
			status: function () {
				return shown;
			},
			// The page is unloading: keep the words locally and push them out with keepalive.
			leaving: function () {
				if (ended || !hasChanges()) return;
				saveCopy();
				flushNow(true);
			},
		};
		openEditors.push(controller);
		refreshPageClass();
		report('idle');

		// Words left behind by a tab that closed before its last write landed.
		var stored = loadCopy(cfg.key);
		var restore = pickDraft(stored, cfg.original, Date.now());
		if (restore == null) {
			var leftover = loadCopy(cfg.key);
			if (leftover && leftover.base !== hash(cfg.original)) forgetCopy(cfg.key);
		} else if (cfg.apply && restore !== readEditor()) {
			try {
				cfg.apply(restore);
				if (cfg.onRestored) cfg.onRestored();
				nudge();
			} catch (err) {
				/* the editor keeps the text it read from disk */
			}
		}
		return controller;
	}

	function anyUnsaved() {
		return openEditors.some(function (editor) {
			return editor.dirty();
		});
	}

	function everyoneLeaving() {
		openEditors.slice().forEach(function (editor) {
			editor.leaving();
		});
	}

	if (typeof window !== 'undefined' && window.addEventListener) {
		window.addEventListener('pagehide', everyoneLeaving);
		document.addEventListener('visibilitychange', function () {
			if (document.hidden) everyoneLeaving();
		});
		// With words still unsaved the browser asks before leaving (a Back swipe, a reload) while the write goes out.
		window.addEventListener('beforeunload', function (event) {
			var unsaved = anyUnsaved();
			everyoneLeaving();
			if (!unsaved) return;
			event.preventDefault();
			event.returnValue = '';
		});
	}

	var exported = {
		attach: attach,
		hash: hash,
		pickDraft: pickDraft,
		DELAY_MS: WRITE_PAUSE_MS,
		DRAFT_PREFIX: COPY_KEY_PREFIX,
	};
	if (typeof window !== 'undefined') window.NaotaAutosave = exported;
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
