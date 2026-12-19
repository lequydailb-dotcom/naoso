/* file-editor.js - the file viewer / editor that pops up in the middle of the screen when a file
   link in chat is clicked.

   window.NaotaEditFile(brainRelPath) reads /files/read and shows the file: text is editable (a .md
   gets the Edit / Source switch), Save writes /files/write, images and PDFs are previewed, anything
   else offers a download. The module brings its own CSS and hangs its dialog on <body>, so it works
   from every page (full chat, chat HUD, Files) whatever the layout.

   Paths: chat links are relative to the brain root. /files/read takes either form, /files/write only
   the browse-root form, so the brain's `home` prefix (from /files/list) is put in front first. */
(function () {
	'use strict';

	var hasWindow = typeof window !== 'undefined';

	// Text from the dictionary. Under node (tests require this file) `window` is not declared at
	// all, so it is asked with typeof and vi.json is read straight instead.
	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var text = String(require('./i18n/vi.json')[key] || key);
			return text.replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch (err) {
			return key;
		}
	}

	// The (i) button and its folded text from info-tip.js; drawn inline when that is missing.
	function infoBtn() {
		var tips = typeof window !== 'undefined' && window.NaotaInfo;
		return tips ? tips.btn(tw('info.more')) : '';
	}
	function infoBody(markup) {
		var tips = typeof window !== 'undefined' && window.NaotaInfo;
		return tips ? tips.body(markup) : '<div class="info-body">' + markup + '</div>';
	}

	var IMAGE_EXTS = ['.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.ico'];
	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return HTML_ESCAPES[ch];
		});
	}
	function activeBrain() {
		if (!window.currentBrainPath) return 'brain';
		return window.currentBrainPath() || 'brain';
	}
	function baseOf(path) {
		return String(path || '')
			.replace(/\/+$/, '')
			.split('/')
			.pop();
	}
	function extOf(path) {
		var name = baseOf(path);
		var dot = name.lastIndexOf('.');
		return dot < 0 ? '' : name.slice(dot).toLowerCase();
	}
	function q(value) {
		return encodeURIComponent(value);
	}

	// The brain's home under the browse root, asked once per brain. A failure gives '' (right
	// whenever the browse root is the brain itself).
	var homeByBrain = {};
	function getHome(brainName) {
		if (homeByBrain[brainName] != null) return Promise.resolve(homeByBrain[brainName]);
		return fetch('/files/list?brain=' + q(brainName))
			.then(function (response) {
				return response.ok ? response.json() : {};
			})
			.then(function (listing) {
				var home = (listing && listing.home) || '';
				homeByBrain[brainName] = home;
				return home;
			})
			.catch(function () {
				return '';
			});
	}

	function trimSlashes(path) {
		return String(path || '')
			.replace(/\\/g, '/')
			.replace(/^\.?\//, '')
			.replace(/\/+$/, '');
	}
	// A brain-relative path turned into a browse-root path; one that already is stays as it is.
	function ceilPath(home, relPath) {
		var rel = trimSlashes(relPath);
		var prefix = trimSlashes(home);
		var alreadyInside = rel === prefix || rel.indexOf(prefix + '/') === 0;
		return !prefix || alreadyInside ? rel : prefix + '/' + rel;
	}
	function rawUrl(brainName, ceilRel, download) {
		var url = '/files/raw?brain=' + q(brainName) + '&path=' + q(ceilRel);
		return download ? url + '&dl=1' : url;
	}

	// ------------------------------------------------------------------ styles, added once
	var STYLE_TEXT = [
		'.jvfe-modal{position:fixed;inset:0;z-index:3000;display:none;align-items:center;justify-content:center;background:rgba(0,0,0,.55);backdrop-filter:blur(3px);padding:24px;box-sizing:border-box}',
		'.jvfe-modal.open{display:flex;animation:jvfeIn .16s ease}',
		'@keyframes jvfeIn{from{opacity:.3}to{opacity:1}}',
		'.jvfe-card{width:min(920px,94vw);max-height:88vh;display:flex;flex-direction:column;background:var(--bg2);border:1px solid var(--border);border-radius:14px;box-shadow:0 24px 70px rgba(0,0,0,.6);overflow:hidden}',
		'.jvfe-head{display:flex;align-items:center;gap:10px;padding:10px 12px;border-bottom:1px solid var(--border)}',
		'.jvfe-title{font-weight:600;font-size:14px;color:var(--text);flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;display:flex;align-items:center;gap:7px}',
		// The button row may wrap, so Close is never pushed off a narrow screen.
		'.jvfe-actions{display:flex;gap:6px;flex:none;align-items:center;flex-wrap:wrap}',
		// Phones: the card fills the screen (minus the iPhone safe areas) instead of floating at
		// 88vh, which the on-screen keyboard pushed out of view together with Close. The head
		// sticks to the top, Close sits last, icon buttons are finger sized.
		'@media(max-width:700px){' +
			'.jvfe-modal{padding:env(safe-area-inset-top,0px) env(safe-area-inset-right,0px) env(safe-area-inset-bottom,0px) env(safe-area-inset-left,0px);align-items:stretch;justify-content:stretch}' +
			'.jvfe-card{width:100%;max-width:none;height:auto;align-self:stretch;max-height:none;border-radius:0;border:0}' +
			'.jvfe-head{position:sticky;top:0;z-index:2;background:var(--bg2);flex-wrap:wrap;gap:6px}' +
			'.jvfe-actions{width:100%;justify-content:flex-end}.jvfe-actions .icon{order:99}' +
			'.jvfe-btn.icon{width:40px;height:40px}.jvfe-btn{padding:8px 12px}' +
			'.jvfe-text{min-height:0}' +
			'}',
		// The page behind must not scroll while the dialog is open.
		'body.jvfe-open{overflow:hidden}',
		'.jvfe-seg{display:flex;gap:4px;margin-right:4px}',
		'.jvfe-btn{background:var(--bg3);border:1px solid var(--border);color:var(--text2);border-radius:7px;padding:5px 11px;font-size:13px;cursor:pointer;font-family:inherit}',
		'.jvfe-btn:hover{color:var(--text-hi);border-color:var(--accent)}',
		'.jvfe-btn.active{color:var(--accent-ink);border-color:var(--accent)}',
		'.jvfe-btn.icon{width:32px;height:32px;padding:0;font-size:14px}',
		'.jvfe-btn.saved{color:var(--green);border-color:var(--green)}',
		// The share bar wraps on a phone, and the link box takes the free width so the whole URL shows.
		'.jvfe-share{padding:10px 14px;border-bottom:1px solid var(--border);background:var(--bg3);font-size:13px;color:var(--text2)}',
		'.jvfe-share-row{display:flex;flex-wrap:wrap;gap:8px;align-items:center}',
		'.jvfe-share-url{flex:1 1 220px;min-width:0;padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:var(--bg2);color:var(--text-hi);font-size:13px}',
		'.jvfe-body{flex:1;min-height:0;overflow:auto;background:var(--bg);display:flex;flex-direction:column}',
		// .html: the preview (a white page) or the code, one at a time.
		'.jvfe-html{flex:1;min-height:52vh;display:flex;flex-direction:column}',
		'.jvfe-html-prev,.jvfe-html-src{flex:1;min-height:0;display:flex;flex-direction:column}',
		'.jvfe-html.mode-preview .jvfe-html-src,.jvfe-html.mode-code .jvfe-html-prev{display:none}',
		'.jvfe-html-src .jvhl{flex:1;display:flex;flex-direction:column}',
		'.nt-html-frame{flex:1;width:100%;min-height:52vh;border:0;background:#fff;display:block}',
		'.jvfe-text{flex:1;min-height:52vh;width:100%;box-sizing:border-box;border:0;outline:none;resize:none;background:var(--bg);color:var(--text);font-family:ui-monospace,Menlo,Consolas,monospace;font-size:13.5px;line-height:1.6;padding:16px}',
		'.jvfe-prev{padding:16px 20px;color:var(--text);line-height:1.7;overflow:auto}',
		'.jvfe-prev h1,.jvfe-prev h2,.jvfe-prev h3,.jvfe-prev h4{margin:.7em 0 .35em;line-height:1.3}',
		'.jvfe-prev pre{background:var(--bg2);padding:10px 12px;border-radius:8px;overflow:auto}',
		'.jvfe-prev code{background:var(--bg2);padding:1px 5px;border-radius:4px;font-size:.92em}',
		'.jvfe-prev pre code{background:none;padding:0}',
		'.jvfe-prev img{max-width:100%;height:auto;border-radius:8px}',
		'.jvfe-prev table{border-collapse:collapse}.jvfe-prev th,.jvfe-prev td{border:1px solid var(--border);padding:5px 9px}',
		'.jvfe-note{padding:18px;color:var(--text3);font-size:14px;line-height:1.6}',
		'.jvfe-note a{color:var(--accent-ink)}',
		'.jvfe-img{padding:16px;text-align:center;overflow:auto}',
		'.jvfe-img img{max-width:100%;height:auto;border-radius:8px}',
		'.jvfe-frame{width:100%;height:72vh;border:0;background:#fff;display:block}',
		'.jvfe-pdf{max-height:72vh;overflow:auto;-webkit-overflow-scrolling:touch}',
	].join('');
	function injectCss() {
		if (document.getElementById('jvfe-css')) return;
		var style = document.createElement('style');
		style.id = 'jvfe-css';
		style.textContent = STYLE_TEXT;
		document.head.appendChild(style);
	}

	// Touch screens get no automatic focus: the keyboard would cover half the screen and scroll the
	// head (with Close) out of reach of someone who only wanted to read. A desktop keeps it.
	function isTouchScreen() {
		try {
			return window.matchMedia('(pointer: coarse)').matches || window.innerWidth <= 860;
		} catch (err) {
			return false;
		}
	}
	// Run a DOM call whose failure changes nothing for the owner (focus, history, a missing API).
	function quietly(action) {
		try {
			action();
		} catch (err) {}
	}
	function focusQuietly(target) {
		quietly(function () {
			target.focus();
		});
	}
	function focusNeuDuocPhep(target) {
		if (!target || isTouchScreen()) return;
		setTimeout(focusQuietly, 30, target);
	}

	// ------------------------------------------------------------------ the dialog, built once
	var modal = null;
	var elTitle = null;
	var elActions = null;
	var elBody = null;
	var elShareModal = null; // this dialog's share bar, hidden until used
	var curSave = null;
	var pushedHistory = false; // whether a history step was added for the Back button
	// Autosave and dictation mic of the open text file (editor-autosave.js, editor-dictate.js).
	var curAuto = null;
	var curMic = null;

	// Detach both from the file being left. The mic goes first so words still being heard end up
	// in what the autosave writes on close.
	function dropAssist() {
		var leaving = [curMic, curAuto];
		curAuto = curMic = null;
		quietly(function () {
			if (leaving[0]) leaving[0].destroy();
		});
		quietly(function () {
			if (leaving[1]) leaving[1].close();
		});
	}

	// Empty the toolbar and the body, forget the Save action and hide the share bar.
	function resetFrame(bodyHtml) {
		dropAssist();
		elActions.innerHTML = '';
		elBody.innerHTML = bodyHtml;
		curSave = null;
		if (elShareModal) {
			elShareModal.innerHTML = '';
			elShareModal.hidden = true;
		}
	}

	function onKey(ev) {
		if (!isOpen()) return;
		if (ev.key === 'Escape') {
			ev.stopPropagation();
			return close();
		}
		var saveCombo = (ev.ctrlKey || ev.metaKey) && (ev.key === 's' || ev.key === 'S');
		if (!saveCombo) return;
		ev.preventDefault();
		ev.stopPropagation();
		if (curSave) curSave();
	}

	function ensureDialog() {
		if (modal) return;
		injectCss();
		modal = document.createElement('div');
		modal.className = 'jvfe-modal';
		modal.innerHTML = [
			'<div class="jvfe-card" role="dialog" aria-modal="true">',
			'<div class="jvfe-head"><span class="jvfe-title"></span><span class="jvfe-actions"></span></div>',
			'<div class="jvfe-share" hidden></div>',
			'<div class="jvfe-body"></div>',
			'</div>',
		].join('');
		document.body.append(modal);
		elTitle = modal.querySelector('.jvfe-title');
		elActions = modal.querySelector('.jvfe-actions');
		elBody = modal.querySelector('.jvfe-body');
		elShareModal = modal.querySelector('.jvfe-share');
		// A tap on the backdrop closes. Both events are heard: iOS does not always fire mousedown on
		// a plain <div>.
		function onBackdrop(ev) {
			if (ev.target === modal) close();
		}
		modal.addEventListener('mousedown', onBackdrop);
		modal.addEventListener('click', onBackdrop);
		// The phone's Back button (or an edge swipe) closes the editor instead of leaving the app.
		// The step it removed is the one open() added.
		window.addEventListener('popstate', function () {
			if (isOpen()) closeAfterBack();
		});
		document.addEventListener('keydown', onKey, true);
	}

	// Back already removed the history step open() added, so close() must not remove another.
	function closeAfterBack() {
		pushedHistory = false;
		close();
	}

	function isOpen() {
		return modal && modal.classList.contains('open');
	}

	function close() {
		if (!modal) return;
		// X, Esc, the backdrop or Back: the words typed since the last autosave are written first.
		modal.classList.remove('open');
		resetFrame('');
		document.body.classList.remove('jvfe-open');
		// Give back the history step, or Back would first have to "do nothing" once.
		if (!pushedHistory) return;
		pushedHistory = false;
		quietly(function () {
			history.back();
		});
	}

	function closeBtn() {
		var button = document.createElement('button');
		button.className = 'jvfe-btn icon';
		button.innerHTML = ic('x');
		button.title = tw('fedit.close_esc');
		button.onclick = close;
		return button;
	}

	// ------------------------------------------------------------------ opening a file
	// Show the dialog with a title and an "opening" note, and add ONE history step so Back closes
	// it. Shared by open() and openPdf().
	function moModal(title) {
		ensureDialog();
		elTitle.innerHTML = esc(title);
		resetFrame('<div class="jvfe-note">' + esc(tw('fedit.opening')) + '</div>');
		modal.classList.add('open');
		document.body.classList.add('jvfe-open');
		if (pushedHistory) return;
		try {
			history.pushState({ jvfe: 1 }, '');
			pushedHistory = true;
		} catch (err) {}
	}

	function readFile(brainName, ceil) {
		return fetch('/files/read?brain=' + q(brainName) + '&path=' + q(ceil)).then(function (res) {
			return res.json().then(function (data) {
				return { ok: res.ok, d: data };
			});
		});
	}

	function open(relPath) {
		if (!relPath) return;
		var brainName = activeBrain();
		moModal(baseOf(relPath));
		var kind = extOf(relPath);
		getHome(brainName).then(function (home) {
			var filePath = ceilPath(home, relPath);
			// Images and PDFs are shown straight from /files/raw, never read as text.
			if (IMAGE_EXTS.indexOf(kind) >= 0) return showImage(brainName, filePath, relPath);
			if (kind === '.pdf') return renderPdf(rawUrl(brainName, filePath), baseOf(relPath));
			readFile(brainName, filePath)
				.then(function (reply) {
					if (isOpen()) showReply(brainName, filePath, relPath, reply);
				})
				.catch(function () {
					if (isOpen()) showReadError(brainName, filePath, relPath, null);
				});
		});
	}

	// What /files/read answered: an error note, the editor, or a read-only view.
	function showReply(brainName, filePath, relPath, reply) {
		var data = reply.d;
		if (!reply.ok || data.error) {
			showReadError(brainName, filePath, relPath, data && data.error);
			return;
		}
		var show = data.editable ? showEditable : showReadOnly;
		show(brainName, filePath, relPath, data);
	}

	function addActions() {
		for (var i = 0; i < arguments.length; i++) elActions.appendChild(arguments[i]);
	}

	function showImage(brainName, filePath, relPath) {
		addActions(
			shareBtn(brainName, filePath),
			openLink(brainName, filePath),
			dlLink(brainName, filePath),
			closeBtn(),
		);
		var source = esc(rawUrl(brainName, filePath));
		var picture = '<img src="' + source + '" alt="' + esc(baseOf(relPath)) + '">';
		elBody.innerHTML = '<div class="jvfe-img">' + picture + '</div>';
	}

	// Takes a URL rather than a brain path, so a PDF link in chat opens here too (openPdf). The PDF
	// scrolls in its own box and a phone gets a floating close button, as in the pinned editor:
	// Safari on an iPhone grows a PDF iframe to the whole document.
	// iPhone / iPad get no "open in a new tab" and their Download is not a link: an app installed to
	// the home screen that follows a /files/raw link loses itself to the PDF page with no way back.
	// Download there is the iOS share sheet.
	function renderPdf(pdfUrl, fileName) {
		var tools = laIOS()
			? [taiVeIOS(pdfUrl, fileName)]
			: [openLinkUrl(pdfUrl), dlLinkUrl(pdfUrl, fileName)];
		tools.push(closeBtn());
		addActions.apply(null, tools);
		var floating = closeBtn();
		floating.className = 'pdf-float-close';
		floating.setAttribute('aria-label', tw('fedit.close_esc'));
		var frame = '<iframe class="jvfe-frame" src="' + esc(pdfUrl) + '"></iframe>';
		elBody.innerHTML = '<div class="jvfe-pdf">' + frame + '</div>';
		elBody.append(floating);
	}

	function showReadOnly(brainName, filePath, relPath, data) {
		addActions(openLink(brainName, filePath), dlLink(brainName, filePath), closeBtn());
		var text = '<pre style="white-space:pre-wrap;margin:0">' + esc(data.content || '') + '</pre>';
		elBody.innerHTML = '<div class="jvfe-prev">' + text + '</div>';
	}

	function showReadError(brainName, filePath, relPath, message) {
		elActions.innerHTML = '';
		addActions(closeBtn());
		var openTab =
			'<a href="' +
			esc(rawUrl(brainName, filePath)) +
			'" target="_blank" rel="noopener">' +
			esc(tw('fedit.open_tab')) +
			'</a>';
		var download =
			'<a href="' +
			esc(rawUrl(brainName, filePath, 1)) +
			'">' +
			esc(tw('common.download')) +
			'</a>';
		elBody.innerHTML =
			'<div class="jvfe-note">' +
			esc(message || tw('fedit.read_err')) +
			' - ' +
			openTab +
			' · ' +
			download +
			'</div>';
	}

	// A link wrapping one icon button: Download (⇩) or Open in a new tab (↗).
	function iconAnchor(href, title, glyph) {
		var anchor = document.createElement('a');
		anchor.href = href;
		anchor.title = title;
		anchor.innerHTML = '<button class="jvfe-btn icon" type="button">' + glyph + '</button>';
		return anchor;
	}
	function newTabAnchor(href) {
		var anchor = iconAnchor(href, tw('fedit.open_tab'), '↗');
		anchor.target = '_blank';
		anchor.rel = 'noopener';
		return anchor;
	}
	function dlLink(brainName, filePath) {
		return iconAnchor(rawUrl(brainName, filePath, 1), tw('common.download'), '⇩');
	}
	// The same Download from any URL: /files/raw and /upload/raw get dl=1 so the server sends the
	// file name along; another URL relies on the download attribute.
	function dlLinkUrl(link, fileName) {
		var served = /\/(files|upload)\/raw\?/.test(link);
		var anchor = iconAnchor(served ? link + '&dl=1' : link, tw('common.download'), '⇩');
		anchor.download = fileName || '';
		return anchor;
	}
	function openLinkUrl(link) {
		return newTabAnchor(link);
	}
	// "Open in a new tab": the file as the browser shows it (a .html really runs). A file link in
	// chat opens this editor now, so viewing and downloading both have to be on its toolbar.
	function openLink(brainName, filePath) {
		return newTabAnchor(rawUrl(brainName, filePath));
	}

	// iPadOS 13+ says it is a Mac; only maxTouchPoints gives it away (same rule as chat-render.js).
	function laIOS() {
		try {
			var agent = navigator.userAgent || '';
			if (/iP(hone|ad|od)/.test(agent)) return true;
			return navigator.platform === 'MacIntel' && (navigator.maxTouchPoints || 0) > 1;
		} catch (err) {
			return false;
		}
	}

	function sharePdfName(ten) {
		var name = String(ten || '').split('?')[0] || 'file.pdf';
		return /\.[a-z0-9]{2,5}$/i.test(name) ? name : name + '.pdf';
	}

	// Download on iPhone / iPad is the iOS share sheet ("Save to Files", send by Zalo...). The sheet
	// only opens INSIDE the tap, so the file is fetched into a File as soon as the viewer opens. A tap
	// before it arrived waits for it and then tries; if iOS refuses because the tap is over, the
	// owner is asked to tap again (the file is ready by then). With no share sheet at all (very old
	// iOS) a new window is the only way left.
	function taiVeIOS(pdfUrl, fileName) {
		var button = document.createElement('button');
		button.className = 'jvfe-btn icon';
		button.type = 'button';
		button.innerHTML = '⇩';
		button.title = tw('common.download');
		button.setAttribute('aria-label', tw('common.download'));
		var readyFile = null;
		var pending = null;
		fileName = sharePdfName(fileName);
		try {
			var canPrefetch =
				typeof fetch === 'function' && typeof File === 'function' && navigator.canShare;
			if (canPrefetch) {
				pending = fetch(pdfUrl, { credentials: 'same-origin' })
					.then(function (response) {
						if (!response.ok) throw new Error('http ' + response.status);
						return response.blob();
					})
					.then(function (blob) {
						var file = new File([blob], fileName, { type: blob.type || 'application/pdf' });
						if (navigator.canShare({ files: [file] })) readyFile = file;
						return readyFile;
					})
					.catch(function () {
						return null;
					});
			}
		} catch (err) {
			pending = null;
		}
		function openWindow() {
			window.open(pdfUrl, '_blank');
		}
		function askTapAgain() {
			var line = tw('fedit.dl_tap_again');
			if (window.NaotaToast) {
				window.NaotaToast(line);
				return;
			}
			try {
				alert(line);
			} catch (err) {}
		}
		function chiaSe(file) {
			navigator.share({ files: [file] }).catch(function (err) {
				var reason = err && err.name;
				if (reason === 'AbortError') return; // the owner closed the sheet
				if (reason === 'NotAllowedError') askTapAgain();
				else openWindow();
			});
		}
		button.onclick = function () {
			if (readyFile && navigator.share) {
				chiaSe(readyFile);
				return;
			}
			if (!pending || !navigator.share) {
				openWindow();
				return;
			}
			button.disabled = true;
			pending.then(function (file) {
				button.disabled = false;
				if (file) chiaSe(file);
				else openWindow();
			});
		};
		return button;
	}

	// ---- Share: a link anyone can open without signing in ----
	// It opens the finished page, not the source (.html runs, .md is rendered); the server side is
	// server/share_render.py. The link points at the live file, so an edit shows on reload.
	// `hostEl` is where the link bar goes; empty means this dialog's bar. The pinned editor
	// (console.js) is a different frame and passes its own, so both frames get the same button.
	// `lop` overrides the button's class to fit that toolbar.
	function shareBtn(b, ceil, hostEl, lop) {
		injectCss(); // the pinned editor may call this before the dialog was ever built
		var btn = document.createElement('button');
		btn.className = lop == null ? 'jvfe-btn icon' : lop;
		btn.type = 'button';
		// "share-2", not "link": the markdown toolbar below already has Insert link with ic("link").
		btn.innerHTML = ic('share-2');
		btn.title = tw('fedit.share_title');
		// Light up at once when a link already exists, so the owner sees the file is shared.
		fetch('/share/of?brain=' + encodeURIComponent(b) + '&path=' + encodeURIComponent(ceil))
			.then(function (response) {
				return response.json();
			})
			.then(function (found) {
				if (found && found.share) btn.classList.add('active');
			})
			.catch(ignore);

		function ignore() {}
		function setBusy(busy) {
			btn.disabled = busy;
		}

		function postJson(url, payload) {
			return fetch(url, {
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify(payload),
			});
		}

		function linkBar() {
			return hostEl || elShareModal;
		}

		function copyInto(copyButton, input, link) {
			// navigator.clipboard exists only on HTTPS or localhost; on plain HTTP in a LAN the
			// execCommand fallback keeps Copy from silently doing nothing.
			function done() {
				copyButton.textContent = tw('common.copied');
				setTimeout(function () {
					copyButton.textContent = tw('common.copy');
				}, 1400);
			}
			var secureClipboard = navigator.clipboard && window.isSecureContext;
			if (secureClipboard) {
				navigator.clipboard
					.writeText(link)
					.then(done)
					.catch(function () {
						input.select();
					});
				return;
			}
			input.select();
			try {
				document.execCommand('copy');
				done();
			} catch (err) {}
		}

		function showLink(link, problem, token) {
			var bar = linkBar();
			if (!bar) return;
			bar.innerHTML = '';
			bar.hidden = false;
			if (!link) {
				bar.textContent = problem || tw('app.err_cap');
				return;
			}
			var input = document.createElement('input');
			input.type = 'text';
			input.readOnly = true;
			input.value = link;
			input.className = 'jvfe-share-url';
			input.onclick = function () {
				input.select();
			};
			var copy = document.createElement('button');
			copy.className = 'jvfe-btn';
			copy.type = 'button';
			copy.textContent = tw('common.copy');
			copy.onclick = function () {
				copyInto(copy, input, link);
			};
			var view = document.createElement('a');
			view.href = link;
			view.target = '_blank';
			view.rel = 'noopener';
			view.innerHTML =
				'<button class="jvfe-btn" type="button">' + esc(tw('fedit.share_open')) + '</button>';
			var revoke = document.createElement('button');
			revoke.className = 'jvfe-btn';
			revoke.type = 'button';
			revoke.textContent = tw('fedit.share_revoke');
			revoke.onclick = function () {
				revoke.disabled = true;
				postJson('/share/revoke', { token: token })
					.then(function () {
						btn.classList.remove('active');
						bar.innerHTML = '';
						bar.textContent = tw('fedit.share_revoked');
						setTimeout(function () {
							bar.hidden = true;
							bar.textContent = '';
						}, 1800);
					})
					.catch(function () {
						revoke.disabled = false;
					});
			};
			var row = document.createElement('div');
			row.className = 'jvfe-share-row';
			[input, copy, view, revoke].forEach(function (part) {
				row.appendChild(part);
			});
			// Who can open the link and how edits show: behind the (i) at the end of the row.
			row.insertAdjacentHTML('beforeend', infoBtn());
			bar.appendChild(row);
			bar.insertAdjacentHTML('beforeend', infoBody(esc(tw('fedit.share_note'))));
		}

		btn.onclick = createLink;
		return btn;

		function createLink() {
			setBusy(true);
			postJson('/share/create', { brain: b, path: ceil })
				.then(function (response) {
					return response.json().catch(function () {
						return {};
					});
				})
				.then(function (made) {
					setBusy(false);
					if (!made || !made.ok) {
						showLink(null, made && made.error);
						return;
					}
					btn.classList.add('active');
					showLink(location.origin + made.path, '', made.token);
				})
				.catch(function () {
					setBusy(false);
					showLink(null, tw('app.err_net'));
				});
		}
	}

	// ------------------------------------------------------------------ Save, Share, Open, Download, Close
	var SAVE_LOOK = {
		saved: ['check', { cls: 'ic-ok' }, 'fedit.saved'],
		saving: ['save', undefined, 'cs.ne_saving'],
		error: ['triangle-alert', { cls: 'ic-warn' }, 'cs.ne_save_err'],
	};
	var SAVE_IDLE = ['save', undefined, 'common.save'];

	function writeFile(brainName, filePath, content, opt) {
		var form = new FormData();
		form.append('brain', brainName);
		form.append('path', filePath);
		form.append('content', content);
		var keepalive = !!(opt && opt.keepalive);
		return fetch('/files/write', { method: 'POST', body: form, keepalive: keepalive })
			.then(function (response) {
				return response.json().catch(function () {
					return {};
				});
			})
			.then(
				function (answer) {
					return !!(answer && answer.ok);
				},
				function () {
					return false;
				},
			);
	}

	// Save reads the real content through getContent (whatever mode is showing). The file also saves
	// itself shortly after typing stops (editor-autosave.js) and the button shows that state.
	// `opts`: original (the file as read), sources (inputs), apply(text) for a restored draft,
	// baseline, deferAuto, and mic {host, target} for the dictation button (prose files only).
	// Gives the function that starts autosave, for a caller that defers it.
	function appendSaveAndClose(brainName, filePath, readContent, opts) {
		var cfg = opts || {};
		var saveButton = document.createElement('button');
		saveButton.className = 'jvfe-btn';
		function persist(content, opt) {
			return writeFile(brainName, filePath, content, opt);
		}
		function showState(state) {
			var look = SAVE_LOOK[state] || SAVE_IDLE;
			saveButton.classList.toggle('saved', state === 'saved');
			saveButton.disabled = false;
			saveButton.innerHTML = ic(look[0], look[1]) + ' ' + esc(tw(look[2]));
			saveButton.title = tw(state === 'error' ? 'cs.ne_save_err_title' : 'fedit.save_title');
		}
		saveButton.innerHTML = ic('save') + ' ' + esc(tw('common.save'));
		saveButton.title = tw('fedit.save_title');
		var AS = typeof window !== 'undefined' && window.NaotaAutosave;
		curSave = function () {
			showState('saving');
			return persist(readContent()).then(function (ok) {
				showState(ok ? 'saved' : 'error');
				return ok;
			});
		};
		// Autosave starts now, or later through the returned function once the editor shows its
		// final form (the .md editor switching to the rendered view): what counts as saved has to be
		// read in that form, or merely opening and closing a note would rewrite it.
		function beginAutosave() {
			if (!AS || cfg.original == null || curAuto || !saveButton.isConnected) return;
			var saver = AS.attach({
				key: brainName + '::' + filePath,
				original: cfg.original,
				get: readContent,
				baseline: typeof cfg.baseline === 'function' ? cfg.baseline() : cfg.baseline,
				save: persist,
				sources: cfg.sources || [],
				apply: cfg.apply,
				onStatus: showState,
			});
			curAuto = saver;
			curSave = function () {
				return saver.flush();
			};
		}
		saveButton.onclick = function () {
			if (curSave) curSave();
		};
		addActions(saveButton);
		var ED = typeof window !== 'undefined' && window.NaotaEditorDictate;
		if (ED && cfg.mic) {
			curMic = ED.attach({
				host: cfg.mic.host,
				target: cfg.mic.target,
				onChange: function () {
					if (curAuto) curAuto.poke();
				},
			});
			if (cfg.mic.host === elActions) {
				curMic.button.classList.add('jvfe-btn', 'icon');
				elActions.insertBefore(curMic.button, saveButton);
			}
		}
		addActions(
			shareBtn(brainName, filePath),
			openLink(brainName, filePath),
			dlLink(brainName, filePath),
			closeBtn(),
		);
		if (!cfg.deferAuto) beginAutosave();
		return beginAutosave;
	}

	function showEditable(brainName, filePath, relPath, data) {
		var richMarkdown =
			extOf(relPath) === '.md' && typeof window.mdToHtml === 'function' && window.NaotaNoteEditor;
		// A .md with the WYSIWYG machinery edits like a document; everything else is a source box.
		if (richMarkdown) showMarkdown(brainName, filePath, data);
		else if (window.NaotaHtmlPreview && window.NaotaHtmlPreview.isHtmlPath(filePath))
			renderHtmlEditor(brainName, filePath, data);
		else showPlainText(brainName, filePath, data);
	}

	function textEditorOpts(data, field) {
		return {
			original: data.content || '',
			sources: [field],
			apply: function (text) {
				field.value = text;
			},
		};
	}

	// .html opens on the PREVIEW, like an artifact, with a Code tab holding the highlighted editor.
	// The preview draws what is in the editor now (html-preview.js), so an edit shows on the next
	// switch without saving. Save and Ctrl+S work from either tab.
	function renderHtmlEditor(brainName, filePath, data) {
		var preview = window.NaotaHtmlPreview;
		elActions.innerHTML = '';
		var codeBox = '<textarea class="jvfe-text" spellcheck="false"></textarea>';
		elBody.innerHTML =
			'<div class="jvfe-html mode-preview"><div class="jvfe-html-prev"></div>' +
			'<div class="jvfe-html-src">' +
			codeBox +
			'</div></div>';
		var wrap = elBody.firstChild;
		var frameHost = wrap.querySelector('.jvfe-html-prev');
		var field = wrap.querySelector('.jvfe-text');
		field.value = data.content || '';
		try {
			if (window.NaotaCodeHL) window.NaotaCodeHL.attach(field, 'html');
		} catch (err) {}
		var drawnCode = null; // skip redrawing the same code on every tab switch
		function drawPreview() {
			if (drawnCode === field.value) return;
			drawnCode = field.value;
			preview.render(frameHost, field.value, filePath, function (path) {
				return rawUrl(brainName, path);
			});
		}
		var tabs = document.createElement('span');
		tabs.className = 'jvfe-seg';
		var previewMode = { id: 'preview', label: tw('crender.ap_preview') };
		var codeMode = { id: 'code', label: tw('crender.ap_source') };
		[previewMode, codeMode].forEach(function (mode) {
			var tab = document.createElement('button');
			tab.type = 'button';
			tab.className = mode.id === 'preview' ? 'jvfe-btn active' : 'jvfe-btn';
			tab.textContent = mode.label;
			tab.dataset.mode = mode.id;
			tab.onclick = function () {
				wrap.className = 'jvfe-html mode-' + mode.id;
				tabs.querySelectorAll('button').forEach(function (other) {
					other.classList.toggle('active', other === tab);
				});
				if (mode.id === 'preview') drawPreview();
				else focusNeuDuocPhep(field);
			};
			tabs.appendChild(tab);
		});
		elActions.appendChild(tabs);
		appendSaveAndClose(
			brainName,
			filePath,
			function () {
				return field.value;
			},
			textEditorOpts(data, field),
		);
		drawPreview();
	}

	// Any other text file: a source box, syntax-coloured when it is code.
	function showPlainText(brainName, filePath, data) {
		elActions.innerHTML = '';
		elBody.innerHTML = '<textarea spellcheck="false" class="jvfe-text"></textarea>';
		var field = elBody.querySelector('.jvfe-text');
		field.value = data.content || '';
		// .html, .css, .js, .json, .py... get the colour layer (code-hl.js); an unknown language or a
		// huge file makes attach return null and the box works as before.
		try {
			var highlighter = window.NaotaCodeHL;
			var lang = highlighter ? highlighter.langFromPath(filePath) : '';
			if (lang) highlighter.attach(field, lang);
		} catch (err) {}
		// Word and character counter, the same helper the pinned editor uses (console.js).
		var noteEditor = window.NaotaNoteEditor;
		if (noteEditor && noteEditor.ganDemTu) {
			noteEditor.ganDemTu(
				elActions,
				function () {
					return { text: field.value, md: false };
				},
				[field],
			);
		}
		var opts = textEditorOpts(data, field);
		// Only plain prose (.txt) gets the dictation mic.
		opts.mic = null;
		if (extOf(filePath) === '.txt') {
			opts.mic = {
				host: elActions,
				target: function () {
					return { kind: 'ta', el: field };
				},
			};
		}
		appendSaveAndClose(
			brainName,
			filePath,
			function () {
				return field.value;
			},
			opts,
		);
		focusNeuDuocPhep(field);
	}

	// .md: two panes (the rendered text, edited in place, and the markdown source) on the same
	// machinery as the tree editor.
	function showMarkdown(brainName, filePath, data) {
		var NE = window.NaotaNoteEditor;
		elActions.innerHTML = '';
		var rendered = '<div class="ne-prev ne-wys" contenteditable="true" spellcheck="false"></div>';
		var source = '<div class="ne-src"><textarea spellcheck="false"></textarea></div>';
		var panes = '<div class="ne-panes">' + rendered + source + '</div>';
		elBody.innerHTML =
			'<div class="ne-body ne-md mode-source" id="jvfeNe"><div class="ne-fmt"></div>' +
			panes +
			'</div>';
		var neBody = elBody.querySelector('#jvfeNe');
		var toolbarHost = neBody.querySelector('.ne-fmt');
		var wys = neBody.querySelector('.ne-wys');
		var ta = neBody.querySelector('.ne-src textarea');
		ta.value = data.content || '';
		// Relative paths inside a .md count from the file's own folder, not the brain root (see the
		// image lookup in chat-render.js).
		var folder = filePath.indexOf('/') >= 0 ? filePath.slice(0, filePath.lastIndexOf('/')) : '';
		wys.innerHTML = window.mdToHtml(ta.value, brainName, { thuMuc: folder });
		function renderSource() {
			wys.innerHTML = window.mdToHtml(ta.value, brainName, { thuMuc: folder });
		}
		// Ticking a task box in the rendered view saves at once, like Obsidian.
		wys.addEventListener('nt-task-toggle', function () {
			if (curSave) curSave();
		});

		var curMode = 'source';
		var recount = null;
		function markdownOfView() {
			return NE.mdFromHtml(wys.innerHTML);
		}
		function currentMarkdown() {
			if (curMode !== 'wys') return ta.value;
			var md = markdownOfView();
			return md != null ? md : ta.value;
		}

		var seg = document.createElement('span');
		seg.className = 'ne-seg';
		var bWys = document.createElement('button');
		bWys.className = 'jvfe-btn';
		bWys.textContent = tw('common.edit');
		var bSrc = document.createElement('button');
		bSrc.className = 'jvfe-btn active';
		bSrc.textContent = tw('fedit.tab_source');
		function setMode(next) {
			if (next === curMode) return;
			if (next !== 'source') renderSource();
			var md = next === 'source' ? markdownOfView() : null;
			if (md != null) ta.value = md;
			curMode = next;
			neBody.className = 'ne-body ne-md ' + (next === 'wys' ? 'mode-wys' : 'mode-source');
			if (recount) recount();
			bWys.classList.toggle('active', next === 'wys');
			bSrc.classList.toggle('active', next === 'source');
		}
		// A click on a mode is a clear wish to type, so it focuses (unlike the moment of opening).
		bWys.onclick = function () {
			setMode('wys');
			focusQuietly(wys);
		};
		bSrc.onclick = function () {
			setMode('source');
			focusQuietly(ta);
		};
		seg.appendChild(bWys);
		seg.appendChild(bSrc);
		addActions(seg);

		NE.buildToolbar(toolbarHost, {
			mode: function () {
				return curMode;
			},
			ta: ta,
			wys: wys,
			onChange: function () {
				if (recount) recount();
				if (curAuto) curAuto.poke();
			},
		});
		// Word and character counter over the text that SHOWS, like the pinned editor.
		if (NE.ganDemTu) {
			recount = NE.ganDemTu(
				toolbarHost,
				function () {
					return curMode === 'wys'
						? { text: wys.innerText, md: false }
						: { text: ta.value, md: true };
				},
				[ta, wys],
			);
		}
		var typedBeforeRender = false;
		ta.addEventListener('input', function () {
			typedBeforeRender = true;
		});
		var beginAutosave = appendSaveAndClose(brainName, filePath, currentMarkdown, {
			original: data.content || '',
			sources: [ta, wys],
			deferAuto: true,
			// Words typed before the rendered view took over still count as unsaved.
			baseline: function () {
				return typedBeforeRender ? data.content || '' : null;
			},
			apply: function (text) {
				ta.value = text;
				renderSource();
				if (recount) recount();
			},
			mic: {
				host: toolbarHost,
				target: function () {
					return curMode === 'wys' ? { kind: 'wys', el: wys } : { kind: 'ta', el: ta };
				},
			},
		});

		// Switch to Edit once Turndown is there; offline it stays on Source, which edits fine too.
		// Autosave starts when the mode is settled, also when Turndown never loads.
		if (window.TurndownService) {
			setMode('wys');
			focusNeuDuocPhep(wys);
			beginAutosave();
			return;
		}
		NE.ensureTurndown().then(
			function () {
				var stillShown = neBody.isConnected;
				if (stillShown && isOpen() && window.TurndownService) {
					setMode('wys');
					focusNeuDuocPhep(wys);
				}
				if (stillShown) beginAutosave();
			},
			function () {
				if (neBody.isConnected) beginAutosave();
			},
		);
	}

	// A PDF from a URL (a chat link on iPhone / iPad, called by chat-render.js), in the same frame
	// as a PDF opened from a brain path: Close, the phone's Back and Download all work.
	function openPdf(link, name) {
		if (!link) return;
		var title =
			String(name || '').split('?')[0] || baseOf(String(link).split('?')[0]) || 'file.pdf';
		moModal(title);
		renderPdf(link, title);
	}

	if (hasWindow) {
		window.NaotaEditFile = open;
		window.NaotaFileEditor = { open: open, close: close, openPdf: openPdf };
		// The pinned editor (console.js) reuses this very button, so one fix changes both frames.
		window.NaotaShareBtn = shareBtn;
	}
	if (typeof module !== 'undefined' && module.exports) {
		module.exports = { laIOS: laIOS, ceilPath: ceilPath };
	}
})();
