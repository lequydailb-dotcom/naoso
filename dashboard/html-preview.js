/* html-preview.js - open an .html file as a working page first, with its source one tab away.

   An .html file reached from a chat link or from the brain should behave like a Claude artifact:
   it opens on the PREVIEW and a tab switches to the code. Both viewers (file-editor.js for chat
   links, console.js for the brain) used to show the source only.

   Keeping the preview safe while it still looks right:
   - The page runs in an iframe sandboxed WITHOUT allow-same-origin. Its scripts work, but inside
     an opaque origin with no access to Naota's cookies, API or storage (the same rule as the
     chat's HTML artifact).
   - That sandbox also means the page cannot load brain files by itself (no session cookie). So
     before drawing, inline() fetches every RELATIVE asset (img, video, audio, source, poster,
     stylesheet, script, CSS url()) through the dashboard with the session and writes it into the
     document: pictures as data: URLs, stylesheets and scripts as inline text. Absolute URLs
     (https://, data:, //cdn) stay as they are. A fetch("./data.json") made by the page at run
     time still cannot reach the brain; "Open in new tab" or a share link handles that.
   - The preview uses the code currently in the editor, so an unsaved edit shows on the next
     switch to Preview.

   Used by file-editor.js and console.js. The pure helpers (isHtmlPath, resolveRel,
   isRelativeUrl) are tested under node by tests/js/test_html_preview.js. */
(function (root) {
	'use strict';

	const SANDBOX = 'allow-scripts allow-forms allow-popups allow-modals';
	// A single asset above this size is left unresolved; the second cap covers all of them together.
	const MAX_ASSET_BYTES = 6 * 1024 * 1024;
	const MAX_INLINED_BYTES = 24 * 1024 * 1024;
	const CSS_URL = /url\(\s*(['"]?)([^'")]+)\1\s*\)/g;
	const CSS_SLOT = /\u0000ntcss(\d+)\u0000/g;

	const withoutQuery = (value) => String(value || '').split(/[?#]/)[0];

	function isHtmlPath(path) {
		return /\.html?$/i.test(withoutQuery(path));
	}

	// True for a URL the brain should serve: no scheme, not protocol relative, not an anchor and
	// not a template placeholder.
	function isRelativeUrl(url) {
		const text = String(url || '').trim();
		if (!text || text.startsWith('#') || text.startsWith('//')) return false;
		if (/^[a-z][a-z0-9+.-]*:/i.test(text)) return false;
		return !/[{}]|\$\{/.test(text);
	}

	// "img/a.png" from "site/index.html" gives "site/img/a.png"; "/x.png" gives "x.png" (the brain
	// root). ".." never climbs above the root.
	function resolveRel(folder, url) {
		let target = withoutQuery(url);
		try {
			target = decodeURIComponent(target);
		} catch (e) {
			/* keep the text undecoded */
		}
		const segments = target.startsWith('/')
			? []
			: String(folder || '')
					.split('/')
					.filter(Boolean);
		for (const piece of target.split('/')) {
			if (piece === '..') segments.pop();
			else if (piece && piece !== '.') segments.push(piece);
		}
		return segments.join('/');
	}

	function dirOf(filePath) {
		const normalized = String(filePath || '').replace(/\\/g, '/');
		const slash = normalized.lastIndexOf('/');
		return slash < 0 ? '' : normalized.slice(0, slash);
	}

	const readAsDataUrl = (blob) =>
		new Promise((resolve, reject) => {
			const reader = new FileReader();
			reader.onload = () => resolve(String(reader.result || ''));
			reader.onerror = () => reject(reader.error);
			reader.readAsDataURL(blob);
		});

	// Fetches assets for one preview with a per-asset and a total size budget; a failure gives null.
	function assetLoader(baseDir, rawUrl) {
		const pending = new Map();
		let used = 0;

		async function download(href, asText) {
			const response = await fetch(href, { credentials: 'same-origin' });
			if (!response.ok) return null;
			const body = asText ? await response.text() : await response.blob();
			if (body == null) return null;
			const bytes = asText ? body.length : body.size;
			if (bytes > MAX_ASSET_BYTES || used + bytes > MAX_INLINED_BYTES) return null;
			used += bytes;
			return asText ? body : readAsDataUrl(body);
		}

		return function load(url, asText) {
			const slot = (asText ? 't:' : 'b:') + url;
			if (!pending.has(slot)) {
				// The URL is built right away, as before: only the network part is deferred.
				const href = rawUrl(resolveRel(baseDir, url));
				pending.set(
					slot,
					download(href, asText).catch(() => null),
				);
			}
			return pending.get(slot);
		};
	}

	// Swap every relative url(...) in CSS text, resolved from the CSS file's own folder.
	function inlineCssUrls(css, cssDir, load) {
		const lookups = [];
		const marked = String(css).replace(CSS_URL, (whole, _quote, url) => {
			if (!isRelativeUrl(url)) return whole;
			const fromRoot = '/' + resolveRel(cssDir, url);
			lookups.push(load(fromRoot, false).then((data) => (data ? 'url("' + data + '")' : whole)));
			return '\u0000ntcss' + (lookups.length - 1) + '\u0000';
		});
		return Promise.all(lookups).then((found) => marked.replace(CSS_SLOT, (_m, n) => found[+n]));
	}

	async function inlineStylesheet(doc, link, url, baseDir, load) {
		const css = await load(url, true);
		if (typeof css !== 'string') return;
		const fixed = await inlineCssUrls(css, dirOf(resolveRel(baseDir, url)), load);
		const style = doc.createElement('style');
		style.textContent = fixed;
		link.parentNode.replaceChild(style, link);
	}

	async function inlineScript(script, url, load) {
		const source = await load(url, true);
		if (typeof source !== 'string') return;
		script.removeAttribute('src');
		// A literal </script> in the file would close the inline block too early.
		script.textContent = source.replace(/<\/script/gi, '<\\/script');
	}

	// One rule per kind of asset, run in this order. A rule returns a promise for work it
	// started, or nothing when the element needs no change.
	function assetRules(doc, baseDir, load) {
		const swapAttr = (el, attr, url) =>
			load(url, false).then((data) => data && el.setAttribute(attr, data));
		const fromAttr = (attr) => (el) => {
			const url = el.getAttribute(attr);
			if (isRelativeUrl(url)) return swapAttr(el, attr, url);
		};
		const cssIn = (read, write) => (el) => {
			const css = read(el);
			if (/url\(/i.test(css)) return inlineCssUrls(css, baseDir, load).then(write.bind(null, el));
		};
		return [
			[
				'img[src],video[src],audio[src],source[src],track[src],input[type=image][src]',
				fromAttr('src'),
			],
			[
				'img[srcset],source[srcset]',
				(el) => {
					// The first candidate of the srcset is enough for a preview.
					const srcset = String(el.getAttribute('srcset') || '');
					const first = srcset.split(',')[0].trim().split(/\s+/)[0];
					if (isRelativeUrl(first)) return swapAttr(el, 'srcset', first);
				},
			],
			['video[poster]', fromAttr('poster')],
			[
				'link[rel~=stylesheet][href]',
				(el) => {
					const url = el.getAttribute('href');
					if (isRelativeUrl(url)) return inlineStylesheet(doc, el, url, baseDir, load);
				},
			],
			['link[rel~=icon][href]', fromAttr('href')],
			[
				'script[src]',
				(el) => {
					const url = el.getAttribute('src');
					if (isRelativeUrl(url)) return inlineScript(el, url, load);
				},
			],
			[
				'style',
				cssIn(
					(el) => el.textContent || '',
					(el, fixed) => (el.textContent = fixed),
				),
			],
			[
				'[style]',
				cssIn(
					(el) => el.getAttribute('style') || '',
					(el, fixed) => el.setAttribute('style', fixed),
				),
			],
		];
	}

	// Rewrite relative assets so the sandboxed page can show them. rawUrl(pathFromRoot) gives the
	// dashboard URL of a brain file. Resolves to the final HTML; a missing asset stays as written
	// and never breaks the preview as a whole.
	function inline(code, filePath, rawUrl) {
		if (typeof DOMParser === 'undefined' || typeof fetch === 'undefined')
			return Promise.resolve(code);
		let doc;
		try {
			doc = new DOMParser().parseFromString(String(code || ''), 'text/html');
		} catch (e) {
			return Promise.resolve(code);
		}
		const baseDir = dirOf(filePath);
		const load = assetLoader(baseDir, rawUrl);
		const work = [];
		for (const [selector, rule] of assetRules(doc, baseDir, load)) {
			for (const el of doc.querySelectorAll(selector)) {
				const job = rule(el);
				if (job) work.push(job);
			}
		}
		if (work.length === 0) return Promise.resolve(code);
		return Promise.all(work)
			.then(() => {
				const doctype = doc.doctype ? '<!DOCTYPE ' + doc.doctype.name + '>\n' : '';
				return doctype + doc.documentElement.outerHTML;
			})
			.catch(() => code);
	}

	// Show `code` inside `host` as a sandboxed page. Resolves to the iframe.
	function render(host, code, filePath, rawUrl) {
		const frame = document.createElement('iframe');
		frame.className = 'nt-html-frame';
		frame.setAttribute('sandbox', SANDBOX);
		frame.setAttribute('referrerpolicy', 'no-referrer');
		frame.setAttribute('title', filePath ? String(filePath).split('/').pop() : 'preview');
		host.innerHTML = '';
		host.appendChild(frame);
		return inline(code, filePath, rawUrl).then((html) => {
			if (frame.isConnected) frame.srcdoc = html;
			return frame;
		});
	}

	const api = {
		SANDBOX: SANDBOX,
		isHtmlPath: isHtmlPath,
		isRelativeUrl: isRelativeUrl,
		resolveRel: resolveRel,
		dirOf: dirOf,
		inline: inline,
		render: render,
	};
	if (root) root.NaotaHtmlPreview = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : null);
