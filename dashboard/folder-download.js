/* Download a whole folder as a .zip, with a note on screen while the server is still building it.

   A folder download waits twice. The server first measures the folder (/files/zip?probe=1); then the browser asks
   for the .zip, and the server writes ALL of it before the first byte goes out. Nothing shows during that second
   wait (no download bar yet), so the tap seemed lost. The toolbar button used to read "Zipping" only while the
   folder was measured, and on a phone that button is hidden inside a closed menu.

   One note at the bottom of the screen now covers both waits, whichever place started the download (the Files
   toolbar, a folder row, the Vault tree menu). It gives the file count and the size, and it disappears once the
   download truly begins. A page cannot observe that moment, so the request carries a short token and the server
   replies with a cookie named after it (server/main.py zip_dir_response); the note leaves when the cookie appears.
   A tap also dismisses it, and ten minutes is the upper limit. On an iPhone the .zip opens in a new window above
   the app (chat-render.js) that shows its own loading, so there the note lasts only a few seconds.

   The note shows real zipping progress as well. The server counts the bytes it has written into the .zip under the
   same token; the page reads that count twice a second (/files/zip?progress=1) and draws it against the measured
   size, as a bar under the text with the percentage at its end. Until a first count arrives, or when the server
   has none, the note stays as before: the text and a spinning ring.

   Lazy group "folderdl": console.js calls start() from _dlFolder. */
(function () {
	'use strict';

	var TICK_MS = 500;
	var LONGEST_MS = 10 * 60 * 1000;
	var IPHONE_MS = 4000;
	var CONFIRM_OVER_MB = 200;
	var MB = 1048576;
	var probing = false; // while the folder is being measured, another tap does nothing
	var cancelNote = null; // removes the note of the download currently being prepared

	function newToken() {
		return (Math.random().toString(36) + '00000000').slice(2, 10);
	}
	function cookieName(token) {
		return 'jvdl_' + token;
	}
	function hasCookie(all, token) {
		var jar = '; ' + String(all || '');
		return jar.indexOf('; ' + cookieName(token) + '=') >= 0;
	}
	function megabytes(bytes) {
		var size = (Number(bytes) || 0) / MB;
		return size.toFixed(size < 10 ? 1 : 0);
	}
	function isIOS(nav) {
		var info = nav || {};
		if (/iP(hone|ad|od)/.test(info.userAgent || '')) return true;
		return info.platform === 'MacIntel' && info.maxTouchPoints > 1;
	}

	function showNote(doc, text) {
		var box = doc.getElementById('dlNote');
		if (!box) {
			box = doc.createElement('div');
			box.id = 'dlNote';
			box.className = 'mp-toast dl-note';
			box.setAttribute('role', 'status');
			doc.body.appendChild(box);
		}
		box.textContent = text;
		return box;
	}

	function detach(node) {
		if (node.parentNode) node.parentNode.removeChild(node);
	}

	// The progress line (a bar plus its percentage), added to the note the first time a count arrives.
	function progressLine(doc, box) {
		var line = doc.createElement('span');
		line.className = 'dl-prog';
		var label = doc.createElement('b');
		label.className = 'dl-pct';
		label.setAttribute('aria-hidden', 'true');
		var track = doc.createElement('span');
		track.className = 'dl-bar';
		track.setAttribute('role', 'progressbar');
		track.setAttribute('aria-valuemin', '0');
		track.setAttribute('aria-valuemax', '100');
		var inner = doc.createElement('i');
		track.appendChild(inner);
		line.appendChild(track);
		line.appendChild(label);
		box.appendChild(line);
		return {
			set: function (pct) {
				label.textContent = pct + '%';
				track.setAttribute('aria-valuenow', String(pct));
				inner.style.width = pct + '%';
			},
		};
	}

	// Ask the server how big the folder is. Resolves to { info } or { outcome } when the download must not go on.
	async function measure(win, doc, o, box) {
		var t = win.t;
		var fail = function (message, outcome) {
			probing = false;
			detach(box);
			win.alert(message);
			return { outcome: outcome };
		};
		var info = {};
		try {
			var response = await win.fetch(o.url + '&probe=1');
			info = await response.json().catch(function () {
				return {};
			});
		} catch (e) {
			return fail(t('cs.dl_read_err') + e.message, 'error');
		}
		if (info.error) return fail(info.error, 'error');
		if (!info.files) return fail(t('cs.dl_empty', { ten: o.name }), 'empty');
		var size = megabytes(info.bytes);
		var question = t('cs.dl_confirm', { ten: o.name, so: info.files, mb: size });
		if ((info.bytes || 0) / MB > CONFIRM_OVER_MB && !win.confirm(question)) {
			probing = false;
			detach(box);
			return { outcome: 'declined' };
		}
		return { info: info, size: size };
	}

	// o: { url, name, go }. url is the folder's /files/zip address, go(url) starts a browser download.
	// Tests supply win and doc. Resolves to "started", "busy", "error", "empty" or "declined".
	async function start(o) {
		var win = o.win || window;
		var doc = o.doc || document;
		var t = win.t;
		if (probing) return 'busy';
		if (cancelNote) cancelNote(); // an older note makes room for this download
		probing = true;
		var box = showNote(doc, t('cs.fm_zipping'));
		var measured = await measure(win, doc, o, box);
		if (measured.outcome) return measured.outcome;
		var info = measured.info;
		probing = false;
		box.textContent = t('cs.dl_zipping', { ten: o.name, so: info.files, mb: measured.size });

		var token = newToken();
		var startedAt = Date.now();
		var limit = isIOS(win.navigator) ? IPHONE_MS : LONGEST_MS;
		var total = Number(info.bytes) || 0;
		var best = -1; // the percentage never goes down
		var pending = false;
		var progress = null;
		var timer = 0;
		var update = function (done) {
			var pct = Math.max(best, Math.min(100, Math.floor((done * 100) / total)));
			if (pct === best) return;
			best = pct;
			if (!progress) progress = progressLine(doc, box);
			progress.set(pct);
		};
		var finish = function () {
			if (cancelNote !== finish) return;
			cancelNote = null;
			win.clearInterval(timer);
			detach(box);
			doc.cookie = cookieName(token) + '=; Max-Age=0; path=/';
		};
		var poll = function () {
			if (pending || !total) return;
			pending = true;
			// no-store keeps fetch-gop.js away from this request; a failed one is simply retried on the next tick
			win
				.fetch(o.url + '&progress=1&t=' + token, { cache: 'no-store' })
				.then(function (r) {
					return r.json();
				})
				.then(function (reply) {
					if (cancelNote === finish && reply && typeof reply.done === 'number') update(reply.done);
				})
				.catch(function () {})
				.then(function () {
					pending = false;
				});
		};
		cancelNote = finish;
		box.onclick = finish;
		o.go(o.url + '&t=' + token);
		timer = win.setInterval(function () {
			var arrived = hasCookie(doc.cookie, token);
			if (arrived || Date.now() - startedAt > limit) finish();
			else poll();
		}, TICK_MS);
		return 'started';
	}

	var api = {
		start: start,
		hasCookie: hasCookie,
		cookieName: cookieName,
		megabytes: megabytes,
		isIOS: isIOS,
		newToken: newToken,
	};
	if (typeof window !== 'undefined') window.NaotaFolderDownload = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
