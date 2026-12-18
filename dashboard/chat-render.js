// Markdown renderer for chat bubbles and the note editor's rendered view, plus the pieces that
// hang off it: code blocks with syntax colours, artifact cards and their viewer (HTML, SVG,
// mermaid, long code), KaTeX formulas, links into the brain, and the picture lightbox.
//
// Safety: every piece of text is escaped and only markup built here reaches the page. Link and
// image targets are filtered, artifact HTML runs in a sandboxed iframe without same-origin, and
// SVG is shown through an <img>, which never runs its scripts. Finished fragments wait in
// placeholders made of two private-use characters plus a random per-render tag, so nothing in
// the source text can forge one.
//
// The file also loads under node (tests require it), where neither window nor document exist;
// anything that touches them checks first.
(function () {
	'use strict';

	// i18n lookup. In the browser window.t is ready before this file runs. Under node `window` is
	// not even declared, so it is probed with typeof, and the Vietnamese dictionary answers instead.
	const tw = (key, vars) => {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var template = require('./i18n/vi.json')[key] || key;
			return String(template).replace(/\{(\w+)\}/g, (whole, name) =>
				vars && vars[name] != null ? String(vars[name]) : whole,
			);
		} catch {
			return key;
		}
	};

	// Placeholder markers. A slot reads PH_START + tag + index + PH_END. The tag changes on every
	// render and is never derivable from the input, so a crafted link target holding the marker
	// characters cannot splice a stored fragment into an attribute. Stray markers in the input are
	// removed before parsing.
	var PH_START = String.fromCharCode(0xe000),
		PH_END = String.fromCharCode(0xe001);
	var SENTINELS = new RegExp(`[${PH_START}${PH_END}]`, 'g');
	var slotTag = '',
		slotCounter = 0;
	const randomWord = () => {
		var cryptoApi = typeof crypto !== 'undefined' && crypto.getRandomValues ? crypto : null;
		if (!cryptoApi) return '';
		var words = new Uint32Array(2);
		cryptoApi.getRandomValues(words);
		return words[0].toString(36) + words[1].toString(36);
	};
	const drawSlotTag = () => {
		var random = '';
		try {
			random = randomWord();
		} catch {
			random = '';
		}
		if (!random) random = Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
		slotCounter = (slotCounter + 1) % 1679616;
		return `${random}${slotCounter.toString(36)}z`;
	};

	// Icons come from icons.js in the browser; under node they render as nothing.
	var icon = typeof window !== 'undefined' && window.ic ? window.ic : () => '';
	// Habit flame, the same drawing the Tasks page uses.
	var FLAME_SVG =
		'<svg class="nt-mt-flame" viewBox="0 0 24 24" aria-hidden="true">' +
		'<path d="M12 2.5c.6 3.4 5.5 6 5.5 11.2A5.6 5.6 0 0 1 12 19.5a5.6 5.6 0 0 1-5.5-5.8c0-2.6 ' +
		'1.4-4.2 2.6-5.4.2 1.8 1 2.9 2.2 3.4C11 9 11 5.6 12 2.5z"/></svg>';

	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const escapeHtml = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);
	// Only web, mail and same-site targets may become an href.
	const allowedHref = (href) => {
		var text = String(href == null ? '' : href).trim();
		return /^(https?:\/\/|mailto:|\/)/i.test(text) ? text : '';
	};

	// ---- which brain and folder a render belongs to ----
	// Paths in a message are relative ("attachments/x.png"). They must resolve against the brain of
	// the conversation being drawn, not whichever brain the toolbar shows now, or an old chat opened
	// from another brain points at missing files. renderMarkdown sets this for one synchronous pass;
	// null means "the selected brain".
	var renderBrain = null;
	const activeBrain = () => {
		if (renderBrain != null) return renderBrain;
		try {
			return typeof currentBrainPath === 'function' ? currentBrainPath() : '';
		} catch {
			return '';
		}
	};
	const rawFileUrl = (relPath, brainOverride) => {
		var brain = brainOverride == null ? activeBrain() : brainOverride;
		var clean = String(relPath || '').replace(/^\.?\//, '');
		return `/files/raw?brain=${encodeURIComponent(brain)}&path=${encodeURIComponent(clean)}`;
	};
	const imageSrc = (src) => {
		var text = String(src || '').trim();
		return /^(https?:|data:|blob:|\/)/i.test(text) ? text : rawFileUrl(text);
	};
	// folder + relative path with "." and ".." folded here, since the server rightly refuses "..".
	// Climbing above the brain root gives null, so that candidate is dropped.
	const joinRelative = (folder, relPath) => {
		var pieces = `${folder || ''}/${relPath || ''}`.split('/');
		var kept = [];
		for (var piece of pieces) {
			if (!piece || piece === '.') continue;
			if (piece !== '..') {
				kept.push(piece);
				continue;
			}
			if (!kept.length) return null;
			kept.pop();
		}
		return kept.length ? kept.join('/') : null;
	};
	// Where a relative picture may live, best guess first. The browser loads the first one and
	// onImageError walks the rest, so a correct note costs one request:
	//   1. next to the .md being rendered (how Obsidian, VS Code and GitHub read it),
	//   2. from the brain root (older notes rely on it),
	//   3. attachments/<file name>, where Naota stores pictures it makes.
	const imageCandidates = (source) => {
		var urls = [];
		var clean = String(source || '')
			.trim()
			.replace(/^\.\//, '');
		if (!clean) return urls;
		var name = clean.split('/').pop();
		var guesses = [
			renderFolder ? joinRelative(renderFolder, clean) : null,
			joinRelative('', clean),
			name ? 'attachments/' + name : null,
		];
		guesses.forEach((relPath) => {
			if (!relPath) return;
			var url = rawFileUrl(relPath);
			if (urls.indexOf(url) < 0) urls.push(url);
		});
		return urls;
	};
	// A path inside the brain, as opposed to a URL, data:, a file: URI or an absolute path.
	const isBrainRelative = (value) => {
		var text = String(value == null ? '' : value).trim();
		return !!text && !/^(https?:|mailto:|data:|blob:|file:|\/)/i.test(text);
	};
	// file:///brains/x/wiki/a.md, file://localhost/..., file:/C:/...: some engines are told to
	// cite files this way. Returns the decoded path without the scheme, or null for anything else.
	var FILE_SCHEME = /^file:(?:\/\/[^/\\]*)?(?=[/\\])/i;
	const pathFromFileUri = (href) => {
		var text = String(href == null ? '' : href).trim();
		if (!FILE_SCHEME.test(text)) return null;
		var path = decodePercent(text.replace(FILE_SCHEME, '')).replace(/\\/g, '/');
		return /^\/[A-Za-z]:\//.test(path) ? path.slice(1) : path;
	};
	const decodeParam = (part) => {
		try {
			return decodeURIComponent(String(part || '').replace(/\+/g, ' '));
		} catch {
			return '';
		}
	};
	// Markdown link targets arrive percent-encoded ("07%20-%20Wiki/x.md") while the file on disk
	// has real spaces. Decode only when a %hh is present, keep "+" as is (it is legal in file
	// names) and keep the text unchanged when it does not decode ("100%.md").
	const decodePercent = (path) => {
		var text = String(path == null ? '' : path);
		if (!/%[0-9a-f]{2}/i.test(text)) return text;
		try {
			return decodeURIComponent(text);
		} catch {
			return text;
		}
	};
	const brainFolderName = () => {
		var folder = String(activeBrain() || '')
			.replace(/\\/g, '/')
			.replace(/\/+$/, '');
		if (folder === 'brain') return defaultBrainName();
		return folder.split('/').pop() || '';
	};
	// The owner may make any brain the default, so "brain" does not always mean "Brain Default".
	// The brain picker carries the real folder on its default option.
	const defaultBrainName = () => {
		try {
			var option = document.querySelector('#graphSource option[value="brain"]');
			var name = option && option.dataset && option.dataset.brainName;
			if (name) return name;
		} catch {}
		return 'Brain Default';
	};
	const isActiveBrain = (name) =>
		String(brainFolderName() || '').toLowerCase() === String(name || '').toLowerCase();
	const trimSlashes = (text) => text.replace(/\\/g, '/').replace(/^\/+/, '');

	// ---- links that point at a file of the app ----
	// A file: URI with a server path. What follows the chat's brain folder is the brain path; with
	// no brain folder in it the whole path counts as brain relative, unless it names another brain.
	const refFromFileUri = (fileRef) => {
		var folder = brainFolderName();
		var at = folder ? fileRef.toLowerCase().indexOf(`/${folder.toLowerCase()}/`) : -1;
		if (at >= 0) {
			var after = fileRef.slice(at + folder.length + 2).replace(/^\/+/, '');
			return after ? { path: after, brain: activeBrain() } : null;
		}
		if (/^\/brains\/[^/]+\//i.test(fileRef)) return null;
		var loose = fileRef.replace(/^[A-Za-z]:/, '').replace(/^\/+/, '');
		return loose ? { path: loose, brain: activeBrain() } : null;
	};
	// /files/raw?brain=..&path=.. or /files/download?..: the brain is named in the query.
	const refFromRawUrl = (href) => {
		var query = href.indexOf('?') >= 0 ? href.slice(href.indexOf('?') + 1) : '';
		var pathMatch = /(?:^|&)path=([^&]*)/i.exec(query);
		if (!pathMatch) return null;
		var brainMatch = /(?:^|&)brain=([^&]*)/i.exec(query);
		var queryPath = decodeParam(pathMatch[1])
			.replace(/\\/g, '/')
			.replace(/^\.?\//, '');
		if (!queryPath) return null;
		return { path: queryPath, brain: brainMatch ? decodeParam(brainMatch[1]) : activeBrain() };
	};
	// In-app file link -> {brain, path}, or null. /brains/<name>/... only counts for the chat's own
	// brain, so a file of the same name in another brain is never opened by mistake.
	const fileRefFromHref = (href) => {
		var text = String(href == null ? '' : href).trim();
		var fileRef = pathFromFileUri(text);
		if (fileRef != null) return refFromFileUri(fileRef);
		if (/^https?:\/\//i.test(text) && typeof window !== 'undefined' && window.location) {
			try {
				var parsed = new URL(text, window.location.href);
				if (parsed.origin !== window.location.origin) return null;
				text = parsed.pathname + parsed.search;
			} catch {
				return null;
			}
		}
		if (/^\/files\/(?:raw|download)(?:\?|$)/i.test(text)) return refFromRawUrl(text);
		var brainUrl = /^\/brains\/([^/]+)\/(.+)$/i.exec(text);
		if (brainUrl) {
			var relPath = trimSlashes(decodeParam(brainUrl[2]));
			if (relPath && isActiveBrain(decodeParam(brainUrl[1])))
				return { path: relPath, brain: activeBrain() };
		}
		var oldUrl = /^\/brain\/(.+)$/i.exec(text);
		if (oldUrl && activeBrain() === 'brain') {
			var oldRel = trimSlashes(decodeParam(oldUrl[1]));
			if (oldRel) return { path: oldRel, brain: 'brain' };
		}
		return null;
	};
	const filePathFromHref = (href) => {
		var found = fileRefFromHref(href);
		return found ? found.path : '';
	};

	// ---- absolute paths on the owner's computer ----
	// A deck in ~/Documents or a report in ~/Downloads lives outside the brain, so the file server
	// cannot serve it. Such a path becomes a link that asks the server to open it with the owner's
	// own app (POST /files/open-local), which only makes sense in a browser on that machine.
	//   "/Users/a/Documents/x.html"               -> { local: same path }
	//   "/Users/a/brains/Brain Default/wiki/x.md" -> { vault: "wiki/x.md" }
	//   "wiki/x.md", "/files/raw?..", "file:///wiki/x.md" -> null (handled elsewhere)
	var ABSOLUTE_PATH = /^(?:~\/|\/(?:Users|home|Volumes|mnt|media|private\/tmp|tmp)\/|[A-Za-z]:\/)/;
	const classifyAbsolute = (input) => {
		var text = String(input == null ? '' : input).trim();
		var path = pathFromFileUri(text);
		if (path == null) path = decodePercent(text);
		path = path.replace(/\\/g, '/');
		var unusable =
			!ABSOLUTE_PATH.test(path) ||
			/[\n<>"|?*]/.test(path.replace(/^[A-Za-z]:/, '')) ||
			/(^|\/)\.\.(\/|$)/.test(path);
		if (unusable) return null;
		var folder = brainFolderName();
		var at = folder ? path.toLowerCase().indexOf(`/${folder.toLowerCase()}/`) : -1;
		if (at < 0) return { local: path };
		var inside = path.slice(at + folder.length + 2).replace(/^\/+/, '');
		return inside ? { vault: inside } : null;
	};
	// Naota's own source inside its container (/app/server/x.py:12) is not in the brain: it shows
	// as code with an explanation, never as a link.
	const containerCodePath = (input) => {
		var path = pathFromFileUri(input);
		if (path == null) path = String(input == null ? '' : input).trim();
		return /^\/app\/\S+$/.test(path) ? path : '';
	};
	const containerCodeHtml = (path, innerHtml) =>
		`<code class="nt-appcode" title="${escapeHtml(tw('crender.app_code') + '\n' + path)}">${innerHtml}</code>`;

	// Local links are drawn only where a click can work: a browser at a loopback address. The
	// server is asked once per page (GET /files/open-local) and may say no (Docker, a desktop-less
	// Linux box). A "no" is kept for later visits and turns links already drawn back into text.
	var LOCAL_OFF_KEY = 'nt_local_open_off';
	var localOpenAllowed = null; // null until checked, then true or false for this page
	const isLoopbackHost = () => {
		try {
			return /^(?:localhost|127\.0\.0\.1|\[::1\])$/i.test(location.hostname);
		} catch {
			return false;
		}
	};
	const rememberLocalAnswer = (reply) => {
		if (!reply || typeof reply.available !== 'boolean') return;
		localOpenAllowed = reply.available;
		try {
			if (reply.available) localStorage.removeItem(LOCAL_OFF_KEY);
			else localStorage.setItem(LOCAL_OFF_KEY, '1');
		} catch {}
		if (!reply.available) unlinkLocalPaths();
	};
	const localLinksAllowed = () => {
		if (localOpenAllowed != null) return localOpenAllowed;
		if (!isLoopbackHost()) return (localOpenAllowed = false);
		var disabled = false;
		try {
			disabled = localStorage.getItem(LOCAL_OFF_KEY) === '1';
		} catch {}
		localOpenAllowed = !disabled;
		try {
			fetch('/files/open-local')
				.then((res) => (res.ok ? res.json() : null))
				.then(rememberLocalAnswer)
				.catch(() => {});
		} catch {}
		return localOpenAllowed;
	};
	// The server refused after some links were drawn: show those paths as plain text again.
	const unlinkLocalPaths = () => {
		try {
			document.querySelectorAll('a.nt-flocal').forEach((anchor) => {
				var path = anchor.getAttribute('data-local-path') || '';
				if (anchor.classList.contains('nt-fcode')) {
					var codeEl = document.createElement('code');
					codeEl.textContent = path;
					anchor.parentNode.replaceChild(codeEl, anchor);
					return;
				}
				['href', 'data-local-path', 'title'].forEach((attr) => anchor.removeAttribute(attr));
				anchor.classList.remove('nt-flocal');
			});
		} catch {}
	};
	// Inline code is held to a stricter bar than a link: `/Users/a/bin/tool --x` is a command.
	// It needs a file extension, or a closing "/" for a folder.
	const absoluteFromCode = (codeText) => {
		var text = String(codeText == null ? '' : codeText).trim();
		var looksLikeFile = /\.[A-Za-z0-9]{1,8}\/?$/.test(text) || /\/$/.test(text);
		return text.length > 400 || !looksLikeFile ? null : classifyAbsolute(text);
	};
	const baseNameOf = (path) => {
		var segments = String(path || '')
			.replace(/\/+$/, '')
			.split('/');
		return (segments.pop() || path) + (/\/$/.test(path) ? '/' : '');
	};
	const classWith = (base, extraClass) => base + (extraClass ? ' ' + extraClass : '');
	const localAnchorAttrs = (path, extraClass) => {
		var url = /^\//.test(path) ? 'file://' + encodeURI(path) : '#';
		var tip = tw('crender.open_local') + '\n' + path;
		return (
			`href="${escapeHtml(url)}" data-local-path="${escapeHtml(path)}" ` +
			`class="${classWith('nt-flocal', extraClass)}" title="${escapeHtml(tip)}"`
		);
	};

	// ---- links to files inside the brain ----
	// Finished files and media download on click. Notes and text sources open in the editor, which
	// has its own "new tab" and "download" buttons; that is why .html is not on this list.
	var DOWNLOAD_TYPES =
		/\.(?:svg|png|jpe?g|gif|webp|bmp|ico|mp4|webm|mov|avi|mkv|m4v|mp3|wav|m4a|ogg|flac|pdf|docx?|xlsx?|pptx?|zip|rar|7z|tar|gz)$/i;
	var AUDIO_TYPES = /\.(?:mp3|wav|m4a|ogg|oga|opus)$/i,
		VIDEO_TYPES = /\.(?:mp4|webm|mov|m4v)$/i;
	const downloadsOnClick = (path) => {
		var bare = String(path || '')
			.split(/[?#]/)[0]
			.replace(/\/+$/, '');
		return DOWNLOAD_TYPES.test(bare);
	};
	const downloadAnchorAttrs = (path, extraClass, brain) => {
		var relPath = String(path || '').replace(/^\.?\//, '');
		var url = rawFileUrl(relPath, brain) + '&dl=1';
		var tip = tw('crender.dl_file') + '\n' + relPath;
		return (
			`href="${escapeHtml(url)}" data-vault-path="${escapeHtml(relPath)}" ` +
			`class="${classWith('nt-fdownload', extraClass)}" download title="${escapeHtml(tip)}"`
		);
	};
	// Extensions the editor opens. Kept in step with the text types console.js knows; here they only
	// choose the tooltip, console.js decides where the file really opens.
	var EDITABLE_TYPES =
		/\.(?:md|txt|json|ya?ml|csv|js|ts|py|html?|css|toml|ini|log|sh|bat|xml|svg|env)$/i;
	// The #open= href lets ctrl-click open a new tab at the same place; a plain click stays in the
	// app. The tooltip promises what the click does: edit a file, or show a folder in Files.
	const openAnchorAttrs = (path, extraClass) => {
		var relPath = String(path || '').replace(/^\.?\//, '');
		var editable = EDITABLE_TYPES.test(relPath.split(/[?#]/)[0]);
		var tip = tw(editable ? 'crender.open_edit' : 'crender.open_loc') + '\n' + relPath;
		return (
			`href="#open=${escapeHtml(encodeURIComponent(relPath))}" data-vault-path="${escapeHtml(relPath)}" ` +
			`class="${classWith('nt-floc', extraClass)}" title="${escapeHtml(tip)}"`
		);
	};
	// Editor-style line anchors (x.md#L66, #L66-L75, #L66C3-L70C1) name a place, not a file. The
	// file is x.md; a heading anchor such as x.md#contact is left alone.
	var LINE_ANCHOR = /#L\d+(?:C\d+)?(?:-L?\d+(?:C\d+)?)?$/i;
	const splitLineAnchor = (path) => {
		var text = String(path == null ? '' : path);
		var match = LINE_ANCHOR.exec(text);
		if (!match) return { path: text, suffix: '' };
		return { path: text.slice(0, match.index), suffix: match[0] };
	};
	// The line anchor rides in its own attribute so the editor saves the link back whole.
	const brainAnchorAttrs = (path, extraClass, brain) => {
		var split = splitLineAnchor(path);
		var attrs = downloadsOnClick(split.path)
			? downloadAnchorAttrs(split.path, extraClass, brain)
			: openAnchorAttrs(split.path, extraClass);
		if (!split.suffix) return attrs;
		return `${attrs} data-vault-line="${escapeHtml(split.suffix)}"`;
	};
	// Inline code that is a brain file path (`Naota/loops/x.md`) -> that path, else ''. It must
	// look like a real path: an extension, a folder or a bare .md, nothing Windows forbids in a
	// name (":" also rules out URLs and commands) and no "..".
	const brainPathFromCode = (codeText) => {
		var path = String(codeText == null ? '' : codeText)
			.trim()
			.replace(/\\/g, '/')
			.replace(/^\.?\//, '');
		if (pathFromFileUri(path) != null) {
			var ref = fileRefFromHref(path);
			if (!ref) return '';
			path = ref.path;
		}
		var rejected = [
			path.length < 4 || path.length > 240,
			!isBrainRelative(path),
			/[:<>"|?*\[\]]/.test(path),
			!/\.[a-z0-9]{1,6}$/i.test(path),
			!(path.indexOf('/') >= 0 || /\.md$/i.test(path)),
			/(^|\/)\.\.(\/|$)/.test(path),
		];
		return rejected.some(Boolean) ? '' : path;
	};
	// [[target]] / [[target|alias]]. data-vault-path keeps the target as written so the editor
	// saves [[..]] back; a click looks the real file up (findWikiTarget).
	const wikiAnchorHtml = (target, alias) => {
		var text = alias != null && alias.trim() ? alias.trim() : target;
		var aliasAttr = text !== target ? ` data-wiki-alias="${escapeHtml(text)}"` : '';
		var tip = tw('crender.open_note', { ten: text }) + '\n' + target;
		return (
			`<a href="#open=${escapeHtml(encodeURIComponent(target))}" data-vault-path="${escapeHtml(target)}"` +
			`${aliasAttr} class="nt-wikilink" title="${escapeHtml(tip)}">${escapeHtml(text)}</a>`
		);
	};
	// FNV-1a: the same content gives the same short id on every re-render while streaming.
	const contentId = (text) => {
		var hash = 0x811c9dc5;
		for (var idx = 0; idx < text.length; idx++) {
			hash ^= text.charCodeAt(idx);
			hash = (hash * 0x01000193) >>> 0;
		}
		return 'a' + hash.toString(36);
	};

	// ---- syntax colours (small, language agnostic) ----
	var KEYWORD_SET = {};
	[
		'await async break case catch class const continue debugger default delete do else',
		'export extends finally for from function if implements import in instanceof interface let',
		'new package private protected public return static super switch this throw try typeof var',
		'void while with yield def elif except lambda nonlocal global pass raise as assert del print',
		'self and or not is None True False func fn fun struct type enum trait impl match where use',
		'mut pub end then local echo require include namespace foreach when unless begin module',
	]
		.join(' ')
		.split(/\s+/)
		.forEach((word) => (KEYWORD_SET[word] = 1));
	// Groups: 1 comment, 2 string, 3 number, 4 word, 5 any other character.
	var TOKEN_TAIL =
		/("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)|(\b\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?\b)|([A-Za-z_$][A-Za-z0-9_$]*)|([\s\S])/
			.source;
	var TOKENS_HASH = new RegExp(
		'(\\/\\/[^\\n]*|\\/\\*[\\s\\S]*?\\*\\/|#[^\\n]*)|' + TOKEN_TAIL,
		'g',
	);
	var TOKENS_SLASH = new RegExp('(\\/\\/[^\\n]*|\\/\\*[\\s\\S]*?\\*\\/)|' + TOKEN_TAIL, 'g');
	var HASH_LANGUAGES =
		/^(py|python|sh|bash|zsh|shell|yaml|yml|ruby|rb|toml|ini|conf|r|perl|pl|make|makefile|dockerfile|nginx|env|properties|cmake)$/;
	var TOKEN_CLASS = { 1: 'tok-c', 2: 'tok-s', 3: 'tok-n' };
	const tokenHtml = (tok) => {
		for (var group = 1; group <= 3; group++) {
			if (tok[group] != null)
				return `<span class="${TOKEN_CLASS[group]}">${escapeHtml(tok[group])}</span>`;
		}
		if (tok[4] == null) return escapeHtml(tok[5]);
		return KEYWORD_SET[tok[4]]
			? `<span class="tok-k">${escapeHtml(tok[4])}</span>`
			: escapeHtml(tok[4]);
	};
	const colorize = (source, language) => {
		var lang = (language || '').toLowerCase();
		var tokens = HASH_LANGUAGES.test(lang) || /^#!/.test(source) ? TOKENS_HASH : TOKENS_SLASH;
		tokens.lastIndex = 0;
		var html = '';
		for (var tok = tokens.exec(source); tok !== null; tok = tokens.exec(source)) {
			html += tokenHtml(tok);
			if (tokens.lastIndex === tok.index) tokens.lastIndex++; // never loop on an empty match
		}
		return html;
	};

	// ---- fenced blocks: artifact cards, code boxes, dataview ----
	var artifacts = {}; // id -> { type, lang, code } for every card drawn so far
	// Per-render switches, set by renderMarkdown for one synchronous pass.
	var forEditor = false; // drawing the .md editor's view rather than a chat bubble
	var renderFolder = ''; // folder of the .md being drawn, for relative pictures
	var renderImageVersion = ''; // version stamp of the bubble's pictures (see withImageVersion)
	var ARTIFACT_ICONS = { html: 'globe', svg: 'image', mermaid: 'chart-column' };
	// What a finished fence becomes: a viewable artifact (html, svg, mermaid), a long code file
	// ("code") or, when short, an ordinary code box ("").
	const artifactKind = (language, source) => {
		var lang = (language || '').trim().toLowerCase();
		var start = source.slice(0, 400).replace(/^\s+/, '').toLowerCase();
		if (lang === 'mermaid') return 'mermaid';
		if (lang === 'svg' || /^<svg[\s>]/.test(start)) return 'svg';
		var looksHtml = lang === 'html' || lang === 'xml' || /^<!doctype html|^<html[\s>]/.test(start);
		if (looksHtml) return 'html';
		var long = source.split('\n').length >= 24 || source.length >= 800;
		return long ? 'code' : '';
	};
	var ARTIFACT_TITLES = {
		html: () => tw('crender.art_html'),
		svg: () => tw('crender.art_svg'),
		mermaid: () => tw('crender.art_mermaid'),
	};
	const artifactTitle = (kind, language) => {
		if (ARTIFACT_TITLES[kind]) return ARTIFACT_TITLES[kind]();
		return tw('crender.art_code', { lang: (language || 'text').toUpperCase() });
	};
	const artifactIcon = (kind) => icon(ARTIFACT_ICONS[kind] || 'file');
	const artifactCardHtml = (kind, language, source) => {
		var id = contentId(kind + '' + source);
		artifacts[id] = { type: kind, lang: language, code: source };
		var lineLabel = tw('crender.art_lines', { count: source.split('\n').length });
		var title = escapeHtml(artifactTitle(kind, language));
		return [
			`<div class="nt-art" role="button" tabindex="0" data-art="${id}">`,
			`<span class="nt-art-ic">${artifactIcon(kind)}</span>`,
			`<span class="nt-art-meta"><span class="nt-art-title">${title}</span>`,
			`<span class="nt-art-sub">${escapeHtml(lineLabel)}</span></span>`,
			`<span class="nt-art-open">${escapeHtml(tw('crender.art_open'))} ▸</span></div>`,
		].join('');
	};
	// open: the fence is still streaming, so it is drawn as a live code box.
	const codeBoxHtml = (language, source, open) =>
		[
			`<div class="code-wrap${open ? ' code-live' : ''}">`,
			`<div class="code-head"><span class="code-lang">${escapeHtml(language || 'text')}</span>`,
			'<button class="code-copy" type="button">⧉ Copy</button></div>',
			`<pre class="code-block">${colorize(source, language)}</pre></div>`,
		].join('');
	// ```dataview / ```tasks: the query waits (URI-encoded) in data-dv-q for dataview.js to run.
	// Not editable in the editor, and the editor's save rule writes the original fence back.
	const queryBlockHtml = (language, query) => {
		var heading =
			language === 'tasks'
				? `${icon('list-todo')} ${escapeHtml(tw('crender.dv_tasks'))}`
				: `${icon('table-2')} Dataview`;
		var waiting = escapeHtml(tw('crender.dv_running'));
		return (
			`<div class="nt-dataview" contenteditable="false" data-dv-lang="${escapeHtml(language)}" ` +
			`data-dv-q="${escapeHtml(encodeURIComponent(query))}">` +
			`<div class="nt-dv-head"><span class="nt-dv-title">${heading}</span></div>` +
			`<div class="nt-dv-body"><span class="nt-dv-wait">${waiting}</span></div></div>`
		);
	};
	// In the editor a long code fence stays a code box, readable and editable in place; turning it
	// into a card would make text vanish from the middle of the file. Previewable kinds (mermaid,
	// svg, html) stay cards there too, and a click on them still opens the viewer.
	const fenceHtml = (info, source, open) => {
		var language = (info || '').trim().split(/\s+/)[0] || '';
		var body = source.replace(/\n$/, '');
		if (open) return codeBoxHtml(language, body, true);
		if (/^(dataview(js)?|tasks)$/i.test(language))
			return queryBlockHtml(language.toLowerCase(), body);
		var kind = artifactKind(language, body);
		var asCard = kind && !(forEditor && kind === 'code');
		return asCard ? artifactCardHtml(kind, language, body) : codeBoxHtml(language, body, false);
	};

	// ---- pictures ----
	// Called from the inline onerror of every chat picture (exported as window.ntImgGone, because
	// inline handlers run in global scope). While other candidate URLs remain, try the next one,
	// and move the wrapping link along with it. When none is left, show a grey note naming the
	// file: a missing picture often means a wrong brain, not a deleted file.
	const tryNextCandidate = (img) => {
		var rest = String(img.getAttribute('data-nt-thu') || '')
			.split('|')
			.filter(Boolean);
		if (!rest.length) return false;
		var nextSrc = rest.shift();
		if (rest.length) img.setAttribute('data-nt-thu', rest.join('|'));
		else img.removeAttribute('data-nt-thu');
		var wrapper = img.parentNode;
		if (wrapper && wrapper.tagName === 'A' && wrapper.className === 'nt-img-link')
			wrapper.setAttribute('href', nextSrc);
		img.setAttribute('src', nextSrc);
		return true;
	};
	const missingFileName = (img) => {
		var src = String(img.getAttribute('src') || '');
		var match = src.match(/[?&]path=([^&]*)/);
		return match ? decodeParam(match[1]).split('/').pop() : src.split('/').pop();
	};
	const onImageError = (img) => {
		try {
			if (tryNextCandidate(img)) return;
		} catch {}
		var note = document.createElement('span');
		note.className = 'chat-img-gone';
		var name = '';
		try {
			name = missingFileName(img);
		} catch {
			name = '';
		}
		note.textContent = name ? tw('crender.img_gone_ten', { ten: name }) : tw('crender.img_gone');
		note.title = tw('crender.img_gone_hint');
		img.replaceWith(note);
	};
	// When the AI overwrites a picture under the same name, a new message must show the new one;
	// the bubble's version stamp on /files/raw makes the URL differ. The editor passes no stamp.
	const withImageVersion = (url) => {
		if (!renderImageVersion || !/^\/files\/raw\?/.test(url)) return url;
		return `${url}&v=${encodeURIComponent(renderImageVersion)}`;
	};
	// The part after "|" in ![[image|..]]: "300" or "300x200" is a size, other text is alt text.
	const parseImageSize = (spec) => {
		var text = String(spec == null ? '' : spec).trim();
		if (!text) return null;
		var match = /^(\d{1,5})(?:x(\d{1,5}))?$/i.exec(text);
		return match ? { w: +match[1], h: match[2] ? +match[2] : 0 } : { alias: text };
	};
	const sizeAttrs = (size) => {
		if (size && size.w) {
			var label = size.w + (size.h ? 'x' + size.h : '');
			var style = `width:${size.w}px` + (size.h ? `;height:${size.h}px` : '');
			return ` data-img-size="${escapeHtml(label)}" style="${style}"`;
		}
		return size && size.alias ? ` data-img-alias="${escapeHtml(size.alias)}"` : '';
	};
	// options.wiki / options.size describe ![[..]]. data-vault-path sits on the <img> so the editor
	// saves the original ![[..]] or ![](..) instead of a /files/raw URL with the brain baked in.
	// The picture is wrapped in a link to itself: a plain click opens the lightbox, ctrl-click a
	// new tab.
	const imageHtml = (src, alt, path, fallbacks, options) => {
		var url = withImageVersion(src);
		var opts = options || {};
		var rest = (fallbacks || [])
			.map(withImageVersion)
			.filter((candidate) => candidate && candidate !== url);
		var inBrain = !!(path && isBrainRelative(path));
		var pathAttr = inBrain
			? ` data-vault-path="${escapeHtml(String(path).replace(/^\.?\//, ''))}"`
			: '';
		var extraAttrs = pathAttr + (opts.wiki ? ' data-img-wiki="1"' : '') + sizeAttrs(opts.size);
		var retry = rest.length ? ` data-nt-thu="${escapeHtml(rest.join('|'))}"` : '';
		var tag =
			`<img class="chat-img" src="${escapeHtml(url)}" alt="${escapeHtml(alt || '')}"${extraAttrs}${retry}` +
			' loading="lazy" onerror="ntImgGone(this)">';
		var href = allowedHref(url);
		if (!href) return tag;
		var zoomTip = escapeHtml(tw('chat.att_zoom'));
		return `<a class="nt-img-link" href="${escapeHtml(href)}"${pathAttr} target="_blank" rel="noopener" title="${zoomTip}">${tag}</a>`;
	};

	// ---- YAML frontmatter ----
	// A leading ---...--- block is metadata, not prose. Read as a horizontal rule it got mangled on
	// the next save of the editor and broke every reader of that metadata. It is drawn as one locked
	// block with the original text kept verbatim in data-fm, which the editor writes back on save.
	var FRONTMATTER = /^\uFEFF?---[ \t]*\r?\n[\s\S]*?\r?\n---[ \t]*(?:\r?\n|$)/;
	const metadataHtml = (block) => {
		var body = String(block)
			.replace(/^\uFEFF?---[ \t]*\r?\n/, '')
			.replace(/\r?\n---[ \t]*\r?\n?$/, '');
		return (
			`<div class="nt-fm" contenteditable="false" data-fm="${escapeHtml(encodeURIComponent(block))}">` +
			`<div class="nt-fm-head">${icon('tag')} ${escapeHtml(tw('crender.fm_title'))}</div>` +
			`<pre class="nt-fm-body">${escapeHtml(body)}</pre></div>`
		);
	};

	// ---- tables ----
	const splitCells = (line) =>
		line
			.replace(/^\||\|$/g, '')
			.split('|')
			.map((cell) => cell.trim());
	const cellAlign = (cell) => {
		if (/^:-+:$/.test(cell)) return 'center';
		return /^-+:$/.test(cell) ? 'right' : '';
	};
	// The table sits in a horizontally scrolling box, so a narrow phone keeps natural column widths
	// instead of squeezing words into one letter per line. The plain <div> wrapper is transparent to
	// the editor's markdown conversion.
	const gridHtml = (source) => {
		var lines = source
			.trim()
			.split('\n')
			.filter((line) => line.trim());
		var align = lines[1] ? splitCells(lines[1]).map(cellAlign) : [];
		var cellHtml = (tag) => (cell, col) => {
			var style = align[col] ? ` style="text-align:${align[col]}"` : '';
			return `<${tag}${style}>${inlineHtml(cell)}</${tag}>`;
		};
		var headHtml = splitCells(lines[0]).map(cellHtml('th')).join('');
		var rowsHtml = lines
			.slice(2)
			.map((line) => `<tr>${splitCells(line).map(cellHtml('td')).join('')}</tr>`)
			.join('');
		return (
			'<div class="md-tablewrap"><table class="md-table">' +
			`<thead><tr>${headHtml}</tr></thead><tbody>${rowsHtml}</tbody></table></div>`
		);
	};

	// ---- formulas (KaTeX) ----
	// KaTeX comes from the CDN the first time a formula shows up. Until it arrives, or offline, the
	// TeX stays visible as text in a .nt-math element, and those are drawn in place once it loads.
	// KaTeX escapes its input and runs with trust off, so \href and friends add no markup. Both
	// files are pinned by SRI hash; a changed CDN file is refused and the formula stays text. New
	// version: `npm pack katex@X`, then `openssl dgst -sha384 -binary dist/<file> | openssl base64 -A`.
	var KATEX_VERSION = '0.16.11',
		katexStage = 0; // 0 idle, 1 loading, 2 ready, 3 failed
	var KATEX_HASHES = {
		js: 'sha384-7zkQWkzuo3B5mTepMUcHkMB5jZaolc2xDwL6VFqjFALcbeS9Ggm/Yr2r3Dy4lfFg',
		css: 'sha384-nB0miv6/jRmo5UMMR1wu3Gz6NLsoTkbqJghGIsx//Rlm+ZU03BU6SQNC66uf4l5+',
	};
	const katexOptions = (block) => ({
		displayMode: !!block,
		throwOnError: false,
		strict: 'ignore',
		trust: false,
		output: 'htmlAndMathml',
	});
	const renderPendingMath = (scope) => {
		var katexLib = window.katex;
		if (!katexLib || !scope || !scope.querySelectorAll) return;
		Array.prototype.forEach.call(scope.querySelectorAll('.nt-math[data-tex]'), (node) => {
			var isBlock = node.classList.contains('nt-math-d');
			try {
				katexLib.render(node.getAttribute('data-tex'), node, katexOptions(isBlock));
				node.removeAttribute('data-tex');
			} catch {}
		});
	};
	const pinnedElement = (tag, props) => {
		var el = document.createElement(tag);
		Object.assign(el, props, { crossOrigin: 'anonymous' });
		return el;
	};
	const requestKatex = () => {
		if (katexStage || typeof document === 'undefined' || !document.head) return;
		katexStage = 1;
		var cdn = `https://cdn.jsdelivr.net/npm/katex@${KATEX_VERSION}/dist/`;
		document.head.appendChild(
			pinnedElement('link', {
				rel: 'stylesheet',
				href: cdn + 'katex.min.css',
				integrity: KATEX_HASHES.css,
			}),
		);
		var script = pinnedElement('script', { src: cdn + 'katex.min.js', integrity: KATEX_HASHES.js });
		script.onload = () => {
			katexStage = window.katex ? 2 : 3;
			renderPendingMath(document);
		};
		script.onerror = () => {
			katexStage = 3;
		};
		document.head.appendChild(script);
	};
	const formulaHtml = (tex, block) => {
		var katexLib = typeof window !== 'undefined' ? window.katex : null;
		if (katexLib) {
			try {
				var markup = katexLib.renderToString(tex, katexOptions(block));
				return block ? `<div class="nt-math-block">${markup}</div>` : markup;
			} catch {}
		}
		requestKatex();
		var tagName = block ? 'div' : 'span';
		var classes = block ? 'nt-math nt-math-d nt-math-block' : 'nt-math';
		var shown = block ? `$$${tex}$$` : `$${tex}$`;
		return `<${tagName} class="${classes}" data-tex="${escapeHtml(tex)}">${escapeHtml(shown)}</${tagName}>`;
	};
	// $$..$$, \[..\], \(..\) and $..$ in text whose code is already stashed. A single $ opens only
	// before a non-space and closes only after one with no digit next, so "$5 and $10" stays money.
	const extractFormulas = (text, stash) => {
		const blockFormula = (whole, tex) =>
			tex.trim() ? `\n${stash(formulaHtml(tex.trim(), true))}\n` : whole;
		return text
			.replace(/\$\$([\s\S]+?)\$\$/g, blockFormula)
			.replace(/\\\[([\s\S]+?)\\\]/g, blockFormula)
			.replace(/\\\(([^\n]+?)\\\)/g, (whole, tex) => stash(formulaHtml(tex.trim(), false)))
			.replace(
				/(^|[^\\$\w])\$(?=\S)([^$\n]*?\S)\$(?![\d$])/g,
				(whole, lead, tex) => lead + stash(formulaHtml(tex, false)),
			);
	};

	// ---- inline marks ----
	// Bold, italic, strike and line breaks, then markdown backslash escapes are removed last. Doing
	// that last matters twice: "\*" stays a literal star, and the editor stops piling up backslashes
	// (its converter writes "1\." which would otherwise come back as "1\\." on the next save).
	// Code is already in placeholders, so none of this touches it.
	var INLINE_RULES = [
		[/\*\*([^*]+)\*\*/g, '<strong>$1</strong>'],
		[/(^|[^*])\*([^*\n]+)\*/g, '$1<em>$2</em>'],
		[/~~([^~]+)~~/g, '<del>$1</del>'],
		[/\b_([^_\n]+)_\b/g, '<em>$1</em>'],
		[/\n/g, '<br>'],
		[/\\([\\`*_{}\[\]()#+\-.!>~|])/g, '$1'],
	];
	const inlineHtml = (text) =>
		INLINE_RULES.reduce((html, rule) => html.replace(rule[0], rule[1]), escapeHtml(text));

	// ---- block structure (line based) ----
	var LIST_ITEM = /^(\s*)([-*+]|\d+[.)])\s+(.*)$/;
	const startsListItem = (line) => /^(\s*)([-*+]|\d+[.)])\s+/.test(line);
	const listEntry = (match) => {
		var body = match[3];
		var tickMatch = /^\[([ xX])\]\s+(.*)$/.exec(body);
		return {
			indent: match[1].replace(/\t/g, '    ').length,
			ordered: /\d/.test(match[2]),
			checked: tickMatch ? /[xX]/.test(tickMatch[1]) : null,
			lines: [tickMatch ? tickMatch[2] : body],
			children: [],
		};
	};
	// Lines of one list -> nested <ul>/<ol>. A line that is not an item continues the previous one;
	// nesting follows indentation.
	const listHtml = (source) => {
		var entries = [];
		source.forEach((line) => {
			var match = LIST_ITEM.exec(line);
			if (match) entries.push(listEntry(match));
			else if (entries.length) entries[entries.length - 1].lines.push(line.trim());
		});
		var top = { children: [], indent: -1 };
		var chain = [top];
		entries.forEach((entry) => {
			while (chain.length > 1 && entry.indent <= chain[chain.length - 1].indent) chain.pop();
			chain[chain.length - 1].children.push(entry);
			chain.push(entry);
		});
		return nestedListHtml(top.children);
	};
	const nestedListHtml = (entries) => {
		if (!entries.length) return '';
		var listTag = entries[0].ordered ? 'ol' : 'ul';
		var items = entries.map((entry) => {
			var isTask = entry.checked != null;
			var tick = isTask
				? `<input type="checkbox" class="md-cb" contenteditable="false"${entry.checked ? ' checked' : ''}> `
				: '';
			var nested = entry.children.length ? nestedListHtml(entry.children) : '';
			return `<li${isTask ? ' class="task-item"' : ''}>${tick}${inlineHtml(entry.lines.join(' '))}${nested}</li>`;
		});
		return `<${listTag}>${items.join('')}</${listTag}>`;
	};
	const isIndented = (line) => /^\s+\S/.test(line);
	const isBlank = (line) => /^\s*$/.test(line);
	// Collects the rows of a list starting at `pos`: items, indented continuations, and blank lines
	// that are followed by more of the list. Returns the index after the list.
	const takeList = (rows, pos, into) => {
		var total = rows.length;
		while (pos < total) {
			if (startsListItem(rows[pos]) || isIndented(rows[pos])) {
				into.push(rows[pos++]);
				continue;
			}
			var next = rows[pos + 1];
			var continues = pos + 1 < total && (startsListItem(next) || isIndented(next));
			if (!isBlank(rows[pos]) || !continues) break;
			pos++;
		}
		return pos;
	};
	const blocksHtml = (source) => {
		var rows = source.split('\n');
		var parts = [];
		var paragraph = [];
		var pos = 0;
		const closeParagraph = () => {
			if (!paragraph.length) return;
			parts.push(`<p>${inlineHtml(paragraph.join('\n'))}</p>`);
			paragraph = [];
		};
		// A line holding only a stashed block (code, table, picture...) is emitted as it is.
		var SLOT_LINE = new RegExp(`^\\s*${PH_START}${slotTag}\\d+${PH_END}\\s*$`);
		while (pos < rows.length) {
			var row = rows[pos];
			var heading = /^(#{1,6})\s+(.*)$/.exec(row);
			if (
				isBlank(row) ||
				SLOT_LINE.test(row) ||
				heading ||
				/^\s*([-*_])\s*(?:\1\s*){2,}$/.test(row)
			)
				closeParagraph();
			if (isBlank(row)) {
				pos++;
			} else if (SLOT_LINE.test(row)) {
				parts.push(row.trim());
				pos++;
			} else if (heading) {
				var level = heading[1].length;
				parts.push(`<h${level}>${inlineHtml(heading[2].trim())}</h${level}>`);
				pos++;
			} else if (/^\s*([-*_])\s*(?:\1\s*){2,}$/.test(row)) {
				parts.push('<hr>');
				pos++;
			} else if (/^\s*>\s?/.test(row)) {
				closeParagraph();
				var quoted = [];
				for (; pos < rows.length && /^\s*>\s?/.test(rows[pos]); pos++)
					quoted.push(rows[pos].replace(/^\s*>\s?/, ''));
				parts.push(`<blockquote>${blocksHtml(quoted.join('\n'))}</blockquote>`);
			} else if (startsListItem(row)) {
				closeParagraph();
				var listRows = [];
				pos = takeList(rows, pos, listRows);
				parts.push(listHtml(listRows));
			} else {
				paragraph.push(row);
				pos++;
			}
		}
		closeParagraph();
		return parts.join('\n');
	};

	// ---- entry point: markdown -> html ----
	// brain: the brain of the conversation the text belongs to ('' or null for the selected one),
	// so every relative path in it resolves there. options.trinhSua: drawing the .md editor, where
	// long code stays visible as code (see fenceHtml). options.thuMuc: folder of that .md, so its
	// relative paths resolve like in Obsidian. options.anhV: the bubble's picture version. The
	// conversion is synchronous, so these module-level switches never interleave.
	const renderMarkdown = (source, brain, options) => {
		var opts = options || {};
		var saved = [renderBrain, forEditor, renderFolder, renderImageVersion];
		renderImageVersion = String(opts.anhV || '');
		renderBrain = brain == null || brain === '' ? null : String(brain);
		forEditor = !!opts.trinhSua;
		renderFolder = String(opts.thuMuc || '')
			.replace(/^\.?\//, '')
			.replace(/\/+$/, '');
		try {
			return convertMarkdown(source);
		} finally {
			[renderBrain, forEditor, renderFolder, renderImageVersion] = saved;
		}
	};

	// ---- streaming: how much of a growing answer is final ----
	// Rendering the whole answer again on every streamed chunk cost a full parse and layout each
	// time. settledLength(text, from) returns an index >= from such that text.slice(from, index) is
	// made of complete top-level blocks; only text.slice(index) can still change. `from` is 0 or an
	// earlier result. A wrong cut would show until the final render, so the rule is cautious:
	//   - never inside a code fence (each ``` toggles, as the renderer reads them), an HTML comment
	//     or the leading frontmatter;
	//   - only at a blank line between two plain lines (text or headings); lists, tables, quotes
	//     and indented text stay in the growing tail until plain text follows them;
	//   - only before a complete line, so a half-written "- " or "```" is never judged.
	var STRUCTURE_LINE = /^(\s*([-*+]|\d+[.)])\s|\s{2,}\S|\t|\s*\||\s*>|\s*-{3,}\s*$|\s*<!--)/;
	// Fence state after one line: outside a fence the first ``` opens one (the rest of the line is
	// its info string); inside, every ``` closes it and the remainder is text again. Returns
	// [inFence, sawFence].
	const fenceStateAfter = (row, open) => {
		var inFence = open;
		var sawFence = false;
		for (var hit = row.indexOf('```'); hit !== -1; hit = row.indexOf('```', hit + 3)) {
			sawFence = true;
			if (!inFence) return [true, true];
			inFence = false;
		}
		return [inFence, sawFence || inFence];
	};
	const settledLength = (source, from) => {
		var text = String(source == null ? '' : source);
		var pos = Math.max(0, from | 0);
		var settled = pos;
		if (pos === 0 && /^\uFEFF?---[ \t]*\r?\n/.test(text)) {
			var meta = FRONTMATTER.exec(text);
			if (!meta || meta[0].charAt(meta[0].length - 1) !== '\n') return 0; // still open
			pos = meta[0].length;
		}
		var scan = {
			inFence: false,
			inComment: false,
			afterBlank: false,
			lastPlain: false,
			started: false,
		};
		for (var eol = text.indexOf('\n', pos); eol !== -1; eol = text.indexOf('\n', pos)) {
			var row = text.slice(pos, eol);
			var rowStart = pos;
			pos = eol + 1;
			var plainRow = scanRow(scan, row);
			if (plainRow === null) continue;
			if (plainRow && scan.afterBlank && scan.lastPlain && scan.started) settled = rowStart;
			if (!scan.inFence && opensComment(row)) {
				scan.inComment = true;
				plainRow = false;
			}
			scan.lastPlain = plainRow;
			scan.afterBlank = false;
			scan.started = true;
		}
		return settled;
	};
	const opensComment = (row) => {
		var opener = row.lastIndexOf('<!--');
		return opener !== -1 && row.indexOf('-->', opener) === -1;
	};
	// Advances the fence/comment state over one row. Returns null when the row is fully handled
	// (inside a fence or a hidden comment, or blank), else whether it is plain text.
	const scanRow = (scan, row) => {
		var wasOpen = scan.inFence;
		var state = fenceStateAfter(row, scan.inFence);
		scan.inFence = state[0];
		if (wasOpen || scan.inComment) {
			if (!wasOpen) {
				scan.inFence = false; // ``` inside a hidden comment is not a fence
				if (row.indexOf('-->') !== -1) scan.inComment = false;
			}
			scan.lastPlain = false;
			scan.afterBlank = false;
			scan.started = true;
			return null;
		}
		if (!row.trim()) {
			scan.afterBlank = true;
			return null;
		}
		return !state[1] && !STRUCTURE_LINE.test(row);
	};

	// Hidden HTML comments (the NAOTA_* control blocks) never show, even one still being streamed.
	const stripHidden = (source) =>
		String(source == null ? '' : source)
			.replace(/<!--[\s\S]*?-->/g, '')
			.replace(/<!--[\s\S]*$/, '');

	// ---- inline code ----
	// Naota's container code gets a note, an absolute path outside the brain becomes a local link
	// (name shown, path in the tooltip) where that can work, and a brain path opens the file.
	const inlineCodeHtml = (text) => {
		var plainCode = `<code>${escapeHtml(text)}</code>`;
		var containerPath = containerCodePath(text);
		if (containerPath) return containerCodeHtml(containerPath, escapeHtml(text));
		var absolute = absoluteFromCode(text);
		if (absolute && absolute.local) {
			if (!localLinksAllowed()) return plainCode;
			var name = escapeHtml(baseNameOf(absolute.local));
			return `<a ${localAnchorAttrs(absolute.local, 'nt-fcode')}><code>${name}</code></a>`;
		}
		var brainPath = absolute && absolute.vault ? absolute.vault : brainPathFromCode(text);
		return brainPath ? `<a ${brainAnchorAttrs(brainPath, 'nt-fcode')}>${plainCode}</a>` : plainCode;
	};

	// ---- pictures in markdown ----
	const wikiImageHtml = (target, extra) => {
		var name = target.trim();
		var candidates = imageCandidates(name);
		var sizing = parseImageSize(extra);
		var alt = (sizing && sizing.alias) || name;
		return imageHtml(candidates[0] || imageSrc(name), alt, name, candidates.slice(1), {
			wiki: true,
			size: sizing,
		});
	};
	const dropLinkTitle = (target) => target.replace(/\s+(["']).*\1\s*$/, '').trim();
	const markdownImageHtml = (alt, target) => {
		var src = dropLinkTitle(target);
		if (pathFromFileUri(src) != null) {
			var imgRef = fileRefFromHref(src);
			if (imgRef) return imageHtml(rawFileUrl(imgRef.path, imgRef.brain), alt, imgRef.path);
		}
		if (isBrainRelative(src)) {
			src = decodePercent(src);
			var candidates = imageCandidates(src);
			if (candidates.length) return imageHtml(candidates[0], alt, src, candidates.slice(1));
		}
		return imageHtml(imageSrc(src), alt, src);
	};

	// ---- links in markdown ----
	// Link text keeps bold and italic: the AI often writes [**Download**](...), and the link is
	// stashed before emphasis runs, so it is applied here on the escaped text.
	const labelHtml = (text) =>
		escapeHtml(text)
			.replace(/\*\*([^*]+?)\*\*/g, '<strong>$1</strong>')
			.replace(/__([^_]+?)__/g, '<strong>$1</strong>')
			.replace(/(^|[^*])\*([^*\s][^*]*?)\*(?!\*)/g, '$1<em>$2</em>');
	const newTabAnchor = (url, inner) =>
		`<a href="${escapeHtml(url)}" title="${escapeHtml(url)}" target="_blank" rel="noopener">${inner}</a>`;
	// "#mt=<h|t|a>:<id>@<day>@<brain>": one of the owner's own tasks under its reminder, drawn like
	// its row on the Tasks page: tick box (a habit's ring becomes a flame), name, open button.
	const taskCardHtml = (kind, taskId, day, brainEnc, label) => {
		var ref = escapeHtml('m:' + taskId);
		var tickTip = escapeHtml(tw('crender.mine_check'));
		var openTip = escapeHtml(tw('crender.mine_open'));
		var lead =
			kind === 'a'
				? `<span class="nt-mt-ic">${icon('calendar')}</span>`
				: `<button type="button" class="nt-mt-ck" role="checkbox" aria-checked="false" title="${tickTip}" ` +
					`aria-label="${tickTip}"><i class="nt-mt-ring"></i>${kind === 'h' ? FLAME_SVG : icon('check')}</button>`;
		return (
			`<span class="nt-mt k-${kind}" data-id="${escapeHtml(taskId)}" data-date="${day}" data-brain="${escapeHtml(brainEnc)}">` +
			lead +
			`<a class="nt-task nt-mt-ti" href="#task=${ref}" data-task="${ref}">${labelHtml(label)}</a>` +
			`<a class="nt-task nt-mt-open" href="#task=${ref}" data-task="${ref}" title="${openTip}" ` +
			`aria-label="${openTip}">${icon('external-link')}</a></span>`
		);
	};
	// A brain file link; an audio or video file also gets a player in front of it.
	const brainLinkWithMedia = (href, inner) => {
		var vaultPath = decodePercent(href);
		var anchor = `<a ${brainAnchorAttrs(vaultPath)}>${inner}</a>`;
		var barePath = vaultPath.split(/[?#]/)[0];
		var src = escapeHtml(rawFileUrl(vaultPath.replace(/^\.?\//, '')));
		if (AUDIO_TYPES.test(barePath))
			return `<audio class="nt-audio" controls preload="none" src="${src}"></audio> ${anchor}`;
		if (VIDEO_TYPES.test(barePath))
			return `<video class="nt-video" controls playsinline preload="metadata" src="${src}"></video>${anchor}`;
		return anchor;
	};
	// App-internal hash links. #cs=<agent|workflow>:<slug>[:<session>] opens the partner chat that
	// did a job, #ht=<id> one inbox conversation, #task=<k|m|r>:<id> one item of the Tasks page.
	const hashLinkHtml = (label, href) => {
		if (/^#cs=/.test(href)) {
			var target = href.slice(4);
			try {
				target = decodeURIComponent(target); // a stray % must not break the whole message
			} catch {}
			return `<a class="nt-cs" href="${escapeHtml(href)}" title="${escapeHtml(href)}" data-cs="${escapeHtml(target)}">${labelHtml(label)}</a>`;
		}
		var inboxMatch = /^#ht=([1-9][0-9]{0,11})$/.exec(href);
		if (inboxMatch)
			return `<a class="nt-ht" href="#ht=${inboxMatch[1]}" data-ht="${inboxMatch[1]}">${labelHtml(label)}</a>`;
		var taskMatch = /^#task=([kmr]:[\w.-]{1,80})$/.exec(href);
		if (taskMatch) {
			var ref = escapeHtml(taskMatch[1]);
			return `<a class="nt-task" href="#task=${ref}" data-task="${ref}">${labelHtml(label)}</a>`;
		}
		var cardMatch = /^#mt=([hta]):([\w.-]{1,80})@(\d{4}-\d{2}-\d{2})@([\w%.~-]{1,400})$/.exec(href);
		if (cardMatch)
			return taskCardHtml(cardMatch[1], cardMatch[2], cardMatch[3], cardMatch[4], label);
		return null;
	};
	// Paths on the owner's computer, app file URLs and file: URIs. Returns null when none applies.
	const fileLinkHtml = (label, href) => {
		var absolute = classifyAbsolute(href);
		var local = absolute && absolute.local;
		if (local && localLinksAllowed())
			return `<a ${localAnchorAttrs(local)}>${labelHtml(label)}</a>`;
		if (local && !forEditor) return `${labelHtml(label)} <code>${escapeHtml(local)}</code>`;
		if (absolute && absolute.vault)
			return `<a ${brainAnchorAttrs(absolute.vault)}>${labelHtml(label)}</a>`;
		var inAppRef = fileRefFromHref(href);
		if (inAppRef)
			return `<a ${brainAnchorAttrs(inAppRef.path, '', inAppRef.brain)}>${labelHtml(label)}</a>`;
		// A file: URI into another brain, or one that did not resolve, still becomes a brain link,
		// so a click reports "not found" with similar names.
		var fileRef = pathFromFileUri(href);
		if (fileRef != null)
			return `<a ${brainAnchorAttrs(fileRef.replace(/^\/+/, ''))}>${labelHtml(label)}</a>`;
		return null;
	};
	// [label](href): web links open a new tab, brain files open in the app. Only brain paths are
	// percent-decoded; real URLs keep their encoding.
	const linkHtml = (label, rawHref) => {
		var href = dropLinkTitle(rawHref);
		if (/^<.*>$/.test(href)) href = href.slice(1, -1).trim(); // [x](</path with spaces/a.html>)
		// Chat only: the editor must save the link exactly as written.
		var containerPath = !forEditor && containerCodePath(href);
		if (containerPath) {
			var prefix = label === containerPath ? '' : labelHtml(label) + ' ';
			return prefix + containerCodeHtml(containerPath, escapeHtml(containerPath));
		}
		var markup = fileLinkHtml(label, href);
		if (markup == null) markup = hashLinkHtml(label, href);
		if (markup != null) return markup;
		if (/^(https?:|mailto:)/i.test(href)) return newTabAnchor(href, labelHtml(label));
		if (isBrainRelative(href)) return brainLinkWithMedia(href, labelHtml(label));
		return newTabAnchor(imageSrc(href), labelHtml(label));
	};
	// A bare URL typed by the AI becomes a link too. Trailing punctuation stays outside it.
	const bareUrlHtml = (url) => {
		var trailMatch = /[.,;:!?)\]}'"]+$/.exec(url);
		var tail = trailMatch ? trailMatch[0] : '';
		var clean = url.slice(0, url.length - tail.length);
		return { markup: newTabAnchor(clean, escapeHtml(clean)), tail: tail };
	};

	// Pipeline. Each step stashes what it builds, so later steps (escaping, emphasis, blocks)
	// never see it; the slots are put back at the end.
	var BALANCED_TARGET = '([^()]*(?:\\([^()]*\\)[^()]*)*)'; // one level of (...) inside a target
	var IMAGE_MD = new RegExp('!\\[([^\\]]*)\\]\\(' + BALANCED_TARGET + '\\)', 'g');
	var LINK_MD = new RegExp('\\[([^\\]]+)\\]\\(' + BALANCED_TARGET + '\\)', 'g');
	var TABLE_MD = /(^\|.+\|[ \t]*\n\|[ \t:|-]+\|[ \t]*\n(?:\|.*\|[ \t]*\n?)*)/gm;
	const convertMarkdown = (source) => {
		var slots = [];
		var slot = (slotTag = drawSlotTag());
		const stash = (fragment) => {
			slots.push(fragment);
			return PH_START + slot + (slots.length - 1) + PH_END;
		};
		const ownLine = (fragment) => `\n${stash(fragment)}\n`;
		var text = String(source == null ? '' : source).replace(SENTINELS, '');
		// NAOTA_CARD blocks (charts, tiles, buttons) are drawn before hidden comments are dropped.
		if (typeof window !== 'undefined' && window.NaotaCard)
			text = window.NaotaCard.replaceIn(text, stash);
		text = stripHidden(text)
			.replace(FRONTMATTER, (block) => stash(metadataHtml(block)) + '\n')
			.replace(/```([^\n]*)\n([\s\S]*?)```/g, (whole, info, body) =>
				ownLine(fenceHtml(info, body, false)),
			)
			// a fence still open at the end of a streaming answer
			.replace(/```([^\n]*)\n([\s\S]*)$/, (whole, info, body) =>
				ownLine(fenceHtml(info, body, true)),
			)
			.replace(/`([^`\n]+)`/g, (whole, code) => stash(inlineCodeHtml(code)));
		// The editor skips formulas: its markdown converter cannot turn KaTeX back into TeX.
		if (!forEditor) text = extractFormulas(text, stash);
		var bareUrl = new RegExp(
			`(^|[^\\]"'=/])(\\bhttps?:\\/\\/[^\\s<>()\\[\\]${PH_START}${PH_END}]+)`,
			'g',
		);
		text = text
			.replace(/!\[\[([^\]|]+?)(?:\|([^\]]*))?\]\]/g, (whole, target, extra) =>
				stash(wikiImageHtml(target, extra)),
			)
			.replace(/\[\[([^\[\]\n|]+?)(?:\|([^\[\]\n]*))?\]\]/g, (whole, target, alias) =>
				stash(wikiAnchorHtml(target.trim(), alias)),
			)
			.replace(IMAGE_MD, (whole, alt, target) => stash(markdownImageHtml(alt, target)))
			.replace(LINK_MD, (whole, label, href) => stash(linkHtml(label, href)))
			.replace(bareUrl, (whole, lead, url) => {
				var found = bareUrlHtml(url);
				return lead + stash(found.markup) + found.tail;
			})
			.replace(TABLE_MD, (block) => ownLine(gridHtml(block)));
		var markup = blocksHtml(text);
		// Slots can nest (a link inside a table), so put them back in a few rounds.
		var slotRe = new RegExp(`${PH_START}${slot}(\\d+)${PH_END}`, 'g');
		var anySlotRe = new RegExp(`${PH_START}${slot}\\d+${PH_END}`);
		for (var round = 0; round < 6 && anySlotRe.test(markup); round++) {
			markup = markup.replace(slotRe, (whole, n) => (slots[+n] != null ? slots[+n] : ''));
		}
		return markup;
	};

	// ---- artifact viewer (browser only) ----
	// A centred dialog over a full-screen overlay. Code wraps to the box width, and a click on the
	// overlay outside the box closes it; nothing here commits anything, it only shows.
	var viewer = null,
		viewerTitle = null,
		viewerBody = null,
		viewerSub = null,
		shownArtifact = null, // an editable copy of the artifact on screen
		shownTab = 'preview';
	const viewerButton = (action, tipKey, iconName, extraClass) =>
		`<button class="${classWith('nt-ap-btn', extraClass)}" data-act="${action}" ` +
		`title="${escapeHtml(tw(tipKey))}">${icon(iconName)}</button>`;
	const viewerMarkup = () =>
		[
			'<div class="nt-ap-box" role="dialog" aria-modal="true">',
			'<div class="nt-ap-head">',
			'<span class="nt-ap-meta"><span class="nt-ap-title">Artifact</span><span class="nt-ap-sub"></span></span>',
			'<span class="nt-ap-tabs">',
			`<button class="nt-ap-tab active" data-tab="preview">${escapeHtml(tw('crender.ap_preview'))}</button>`,
			`<button class="nt-ap-tab" data-tab="code">${escapeHtml(tw('crender.ap_source'))}</button>`,
			'</span>',
			'<span class="nt-ap-actions">',
			viewerButton('copy', 'crender.ap_copy', 'copy'),
			viewerButton('download', 'common.download', 'download'),
			viewerButton('close', 'crender.close_esc', 'x', 'nt-ap-close'),
			'</span>',
			'</div>',
			'<div class="nt-ap-body"></div>',
			// Shown only on the code view: where edits happen and that they are not saved anywhere.
			`<div class="nt-ap-foot">${escapeHtml(tw('crender.ap_edit_hint'))}</div>`,
			'</div>',
		].join('');
	const ensureViewer = () => {
		if (viewer) return viewer;
		viewer = document.createElement('div');
		viewer.className = 'nt-artpanel';
		viewer.innerHTML = viewerMarkup();
		document.body.appendChild(viewer);
		viewerTitle = viewer.querySelector('.nt-ap-title');
		viewerSub = viewer.querySelector('.nt-ap-sub');
		viewerBody = viewer.querySelector('.nt-ap-body');
		viewer.addEventListener('click', viewerClicked);
		return viewer;
	};
	const markActiveTab = () => {
		if (!viewer) return;
		viewer.querySelectorAll('.nt-ap-tab').forEach((tab) => {
			tab.classList.toggle('active', tab.dataset.tab === shownTab);
		});
		// The code view hint and the hugging box only apply while code is shown.
		var onCode = shownTab === 'code' || (shownArtifact && shownArtifact.type === 'code');
		viewer.classList.toggle('nt-ap-oncode', onCode);
	};
	const showLineCount = (code) => {
		if (viewerSub)
			viewerSub.textContent = tw('crender.art_lines_n', { count: code.split('\n').length });
	};
	// The viewer edits a copy, so the message and the next opening still see the original.
	const showArtifact = (id) => {
		var item = artifacts[id];
		if (!item) return;
		ensureViewer();
		shownArtifact = { type: item.type, lang: item.lang, code: item.code };
		viewerTitle.textContent = artifactTitle(item.type, item.lang);
		// The line count repeats the card's, so the reader knows it is the card they meant.
		showLineCount(item.code);
		var previewable = item.type !== 'code';
		viewer.classList.toggle('no-preview', !previewable);
		shownTab = previewable ? 'preview' : 'code';
		markActiveTab();
		fillViewer();
		viewer.classList.add('open');
		document.body.classList.add('nt-artpanel-open');
		// Focus inside the dialog, so Esc and Tab stay with it.
		var closer = viewer.querySelector('.nt-ap-close');
		if (closer) closer.focus();
	};
	const hideViewer = () => {
		if (!viewer) return;
		viewer.classList.remove('open');
		document.body.classList.remove('nt-artpanel-open');
		disposePanZoom();
		if (viewerBody) viewerBody.innerHTML = ''; // drop the iframe and its document
		shownArtifact = null;
	};
	const sandboxFrame = (permissions, markup) => {
		var iframe = document.createElement('iframe');
		iframe.className = 'nt-ap-frame';
		iframe.setAttribute('sandbox', permissions);
		iframe.setAttribute('referrerpolicy', 'no-referrer');
		iframe.srcdoc = markup;
		return iframe;
	};
	// Editable code: plaintext-only keeps pasted formatting out (older browsers fall back to true);
	// the text is read back with textContent, so broken colour spans do not matter.
	const fillCode = (item) => {
		viewerBody.innerHTML = `<pre class="nt-ap-code code-block" spellcheck="false">${colorize(item.code, item.lang)}</pre>`;
		var codeEl = viewerBody.firstChild;
		codeEl.setAttribute('contenteditable', 'plaintext-only');
		if (codeEl.contentEditable !== 'plaintext-only') codeEl.setAttribute('contenteditable', 'true');
		codeEl.addEventListener('input', () => {
			if (shownArtifact !== item) return;
			item.code = codeEl.textContent;
			showLineCount(item.code);
		});
	};
	// SVG is shown as an <img> (zoomable, and an <img> never runs scripts inside the svg).
	const fillSvg = (item) => {
		viewerBody.innerHTML = '<div class="nt-ap-svg"></div>';
		var holder = viewerBody.firstChild;
		var pic = document.createElement('img');
		pic.alt = '';
		pic.draggable = false;
		var natural = svgNaturalSize(item.code);
		try {
			pic.src = URL.createObjectURL(new Blob([item.code], { type: 'image/svg+xml' }));
		} catch {
			return;
		}
		holder.appendChild(pic);
		pic.onload = () => {
			try {
				URL.revokeObjectURL(pic.src);
			} catch {}
			if (shownArtifact !== item) return;
			if (!natural) natural = { w: pic.naturalWidth || 800, h: pic.naturalHeight || 600 };
			enablePanZoom(holder, pic, natural);
		};
	};
	const fillMermaid = (item) => {
		viewerBody.innerHTML = `<div class="nt-ap-mermaid">${escapeHtml(tw('crender.mm_drawing'))}</div>`;
		drawMermaid(item.code, viewerBody.querySelector('.nt-ap-mermaid'), (holder) => {
			var svgEl = holder.querySelector('svg');
			if (svgEl && shownArtifact === item && window.NaotaPanZoom)
				enablePanZoom(holder, svgEl, window.NaotaPanZoom.svgSize(svgEl));
		});
	};
	const fillViewer = () => {
		var item = shownArtifact;
		if (!item || !viewerBody) return;
		disposePanZoom();
		if (shownTab === 'code' || item.type === 'code') return fillCode(item);
		if (item.type === 'html') {
			viewerBody.innerHTML = '';
			viewerBody.appendChild(
				sandboxFrame('allow-scripts allow-forms allow-popups allow-modals', item.code),
			);
			return;
		}
		if (item.type === 'svg') return fillSvg(item);
		if (item.type === 'mermaid') fillMermaid(item);
	};
	// Zoom and pan (pan-zoom.js) on what the viewer shows, one at a time.
	var activePanZoom = null;
	const enablePanZoom = (holder, target, size) => {
		disposePanZoom();
		if (window.NaotaPanZoom) activePanZoom = window.NaotaPanZoom.attach(holder, target, size);
	};
	const disposePanZoom = () => {
		if (!activePanZoom) return;
		try {
			activePanZoom.destroy();
		} catch {}
		activePanZoom = null;
	};
	// Natural size from the svg source (viewBox, else width/height), or null to measure the <img>.
	const svgNaturalSize = (source) => {
		try {
			var root = new DOMParser().parseFromString(source, 'image/svg+xml').documentElement;
			var box = (root.getAttribute('viewBox') || '')
				.trim()
				.split(/[\s,]+/)
				.map(Number);
			if (box.length === 4 && box[2] > 0 && box[3] > 0) return { w: box[2], h: box[3] };
			var width = parseFloat(root.getAttribute('width')),
				height = parseFloat(root.getAttribute('height'));
			if (width > 0 && height > 0) return { w: width, h: height };
		} catch {}
		return null;
	};
	const viewerClicked = (event) => {
		if (event.target === viewer) return hideViewer(); // the overlay outside the box
		var control = event.target.closest ? event.target.closest('[data-tab],[data-act]') : null;
		if (!control) return;
		if (control.dataset.tab) {
			shownTab = control.dataset.tab;
			markActiveTab();
			fillViewer();
			return;
		}
		var action = control.dataset.act;
		if (action === 'close') hideViewer();
		else if (action === 'copy' && shownArtifact) copyWithTick(shownArtifact.code, control);
		else if (action === 'download' && shownArtifact) saveArtifact(shownArtifact);
	};
	// The button holds an SVG icon, so its markup (not its empty text) is saved and put back.
	const copyWithTick = (text, button) => {
		copyToClipboard(text).then(() => {
			if (!button) return;
			var before = button.innerHTML;
			button.innerHTML = icon('check', { cls: 'ic-ok' });
			setTimeout(() => {
				button.innerHTML = before;
			}, 1000);
		});
	};
	// Plain-text copy through the shared helper in chat-acts.js (clipboard API with a textarea
	// fallback on plain HTTP). It loads after this file but before any click; the local copy below
	// only serves pages without it.
	const copyToClipboard = (text) => {
		if (typeof window !== 'undefined' && window.NaotaActs && window.NaotaActs.copy)
			return window.NaotaActs.copy(text);
		var area = document.createElement('textarea');
		area.value = text;
		area.style.cssText = 'position:fixed;opacity:0';
		document.body.appendChild(area);
		area.select();
		try {
			document.execCommand('copy');
		} catch {}
		area.remove();
		return Promise.resolve(true);
	};
	const showCopied = (button, label) => {
		var before = button.textContent;
		button.innerHTML = `${icon('check', { cls: 'ic-ok' })} ${tw('app.copied')}`;
		setTimeout(() => {
			button.textContent = label || before;
		}, 1200);
	};
	var KIND_EXT = { html: 'html', svg: 'svg', mermaid: 'mmd' };
	var LANG_EXT = {
		javascript: 'js',
		js: 'js',
		typescript: 'ts',
		ts: 'ts',
		python: 'py',
		py: 'py',
		json: 'json',
		css: 'css',
		bash: 'sh',
		sh: 'sh',
		java: 'java',
		go: 'go',
		rust: 'rs',
		c: 'c',
		cpp: 'cpp',
		html: 'html',
		sql: 'sql',
		yaml: 'yml',
		yml: 'yml',
		md: 'md',
	};
	const fileExtension = (item) =>
		KIND_EXT[item.type] || LANG_EXT[(item.lang || '').toLowerCase()] || 'txt';
	const saveArtifact = (item) => {
		var href = URL.createObjectURL(new Blob([item.code], { type: 'text/plain;charset=utf-8' }));
		var link = document.createElement('a');
		link.href = href;
		link.download = `artifact-${contentId(item.code).slice(1, 7)}.${fileExtension(item)}`;
		document.body.appendChild(link);
		link.click();
		setTimeout(() => {
			URL.revokeObjectURL(href);
			link.remove();
		}, 400);
	};

	// ---- mermaid: loaded on demand; offline it falls back to the source ----
	var mermaidStage = 0, // 0 idle, 1 loading, 2 ready, 3 failed
		mermaidWaiters = [],
		mermaidCounter = 0;
	const settleMermaid = (ready) => {
		mermaidStage = ready ? 2 : 3;
		var waiting = mermaidWaiters;
		mermaidWaiters = [];
		waiting.forEach((fn) => fn(ready));
	};
	const requestMermaid = (callback) => {
		if (mermaidStage === 2) return callback(true);
		if (mermaidStage === 3) return callback(false);
		mermaidWaiters.push(callback);
		if (mermaidStage === 1) return;
		mermaidStage = 1;
		var script = document.createElement('script');
		script.src = 'https://cdn.jsdelivr.net/npm/mermaid@10/dist/mermaid.min.js';
		script.onload = () => {
			try {
				window.mermaid.initialize({ startOnLoad: false, theme: 'dark', securityLevel: 'strict' });
			} catch {}
			settleMermaid(true);
		};
		script.onerror = () => settleMermaid(false);
		document.head.appendChild(script);
	};
	const mermaidFallback = (noteKey, source) =>
		`<div class="nt-ap-note">${escapeHtml(tw(noteKey))}</div><pre class="code-block">${escapeHtml(source)}</pre>`;
	const drawMermaid = (source, holder, after) => {
		if (!holder) return;
		requestMermaid((ready) => {
			if (!ready || !window.mermaid) {
				holder.innerHTML = mermaidFallback('crender.mm_offline', source);
				return;
			}
			var renderId = 'jvmm' + ++mermaidCounter;
			try {
				window.mermaid
					.render(renderId, source)
					.then((result) => {
						holder.innerHTML = result.svg;
						if (after) after(holder);
					})
					.catch(() => {
						holder.innerHTML = mermaidFallback('crender.mm_bad', source);
					});
			} catch {
				holder.innerHTML = mermaidFallback('crender.mm_bad', source);
			}
		});
	};

	// ---- wikilinks: find the note a [[target]] means ----
	// A target is often a bare note name with no extension (Obsidian style), so the real file is
	// searched for: a full path match ("/<target>.md" at the end) ranks above a name match in any
	// folder, a .md file above others, and a shorter path wins a tie. Uses /files/search.
	var homeCache = null; // { b: brain, v: its home prefix }
	var wikiHits = {}; // "brain|target" -> found file (only hits are kept)
	const plainKey = (text) => {
		var value = String(text == null ? '' : text);
		try {
			value = value.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
		} catch {}
		return value.replace(/[\u0111\u0110]/g, 'd').toLowerCase();
	};
	const brainHome = (brain) => {
		if (homeCache && homeCache.b === brain) return Promise.resolve(homeCache.v);
		return fetch('/files/list?brain=' + encodeURIComponent(brain))
			.then((res) => (res.ok ? res.json() : {}))
			.then((data) => {
				var home = (data && data.home) || '';
				homeCache = { b: brain, v: home };
				return home;
			})
			.catch(() => '');
	};
	// Only real extensions count, so a note named "Job ads N.bk" is still a note.
	var KNOWN_EXT =
		/\.(md|markdown|txt|json|ya?ml|csv|pdf|png|jpe?g|gif|webp|bmp|svg|html?|css|js|ts|py|xlsx?|docx?|pptx?|mp[34]|wav|zip)$/i;
	const rankHit = (item, home, wantPath, wantName) => {
		var fullPath = String(item.path).replace(/\\/g, '/');
		var relPath =
			home && fullPath.indexOf(home + '/') === 0 ? fullPath.slice(home.length + 1) : fullPath;
		var pathKey = plainKey(relPath);
		var stemKey = plainKey(String(item.name || '').replace(/\.[a-z0-9]+$/i, ''));
		var rank = -1;
		if (pathKey === wantPath || pathKey.slice(-(wantPath.length + 1)) === '/' + wantPath) rank = 3;
		else if (stemKey === wantName) rank = 2;
		if (rank >= 0 && (item.ext || '').toLowerCase() === '.md') rank += 0.5;
		return { rank: rank, hit: { ceil: fullPath, rel: relPath, name: item.name, ext: item.ext } };
	};
	const findWikiTarget = (target) => {
		var brain = activeBrain();
		var clean = String(target || '')
			.split('#')[0]
			.trim()
			.replace(/\\/g, '/')
			.replace(/^\.?\//, '')
			.replace(/\/+$/, '');
		if (!clean) return Promise.resolve(null);
		var cacheKey = brain + '|' + plainKey(clean);
		if (wikiHits[cacheKey]) return Promise.resolve(wikiHits[cacheKey]);
		var withExt = KNOWN_EXT.test(clean);
		var wantPath = plainKey(clean + (withExt ? '' : '.md'));
		var leaf = clean.split('/').pop();
		var query = withExt ? leaf.replace(KNOWN_EXT, '') : leaf;
		// mode=name: the default also matches files that merely mention the word, and for a short
		// name like [[log]] those used to fill all 200 results before wiki/log.md was reached.
		var searchUrl = `/files/search?brain=${encodeURIComponent(brain)}&q=${encodeURIComponent(query)}&limit=200&mode=name`;
		var home = brainHome(brain);
		var search = fetch(searchUrl)
			.then((res) => (res.ok ? res.json() : {}))
			.catch(() => ({}));
		return Promise.all([home, search]).then((replies) => {
			var root = replies[0] || '';
			var found = (replies[1] && replies[1].items) || [];
			var wantName = plainKey(query);
			var pick = null,
				bestRank = -1;
			found.forEach((item) => {
				if (!item || !item.path) return;
				var scored = rankHit(item, root, wantPath, wantName);
				if (scored.rank < 0) return;
				var better =
					scored.rank > bestRank ||
					(scored.rank === bestRank && pick && scored.hit.rel.length < pick.rel.length);
				if (!better) return;
				pick = scored.hit;
				bestRank = scored.rank;
			});
			if (pick) wikiHits[cacheKey] = pick; // a miss is not cached: the note may appear later
			return pick;
		});
	};
	// The busy class blocks further clicks, so every outcome, failures included, must clear it;
	// a miss flashes briefly so the link stays clickable and the failure is visible.
	const flashMiss = (wikiLink, tipKey) => {
		wikiLink.classList.add('nt-wl-miss');
		wikiLink.title = tw(tipKey);
		setTimeout(() => {
			wikiLink.classList.remove('nt-wl-miss');
		}, 1500);
	};
	const followWikilink = (wikiLink) => {
		if (wikiLink.classList.contains('nt-wl-busy')) return;
		var target = wikiLink.getAttribute('data-vault-path') || '';
		if (!target) return;
		wikiLink.classList.add('nt-wl-busy');
		findWikiTarget(target)
			.then((match) => {
				wikiLink.classList.remove('nt-wl-busy');
				if (match) openBrainFile(match.rel);
				else flashMiss(wikiLink, 'crender.wl_miss');
			})
			.catch(() => {
				wikiLink.classList.remove('nt-wl-busy');
				flashMiss(wikiLink, 'crender.wl_err');
			});
	};

	// ---- opening brain files ----
	// True inside a rendered editor (tree editor, the file popup, a note box): there links are for
	// travelling and pictures are for editing, unlike the read-only chat.
	const insideEditor = (node) =>
		!!(node && node.closest && node.closest('[contenteditable="true"], .jvfe-modal, .note-editor'));
	// console.js decides where a brain file opens (editor for text, Files page otherwise); the same
	// rule serves #open= deep links. The fallbacks below are for an older console.js without it:
	// the docked editor on wide screens, else the popup editor, else the Files page.
	const openBrainFile = (relPath) => {
		if (typeof window.NaotaOpenVaultPath === 'function')
			return void window.NaotaOpenVaultPath(relPath);
		var narrow = false;
		try {
			narrow = window.matchMedia('(max-width: 860px)').matches;
		} catch {}
		if (!narrow && typeof window.NaotaOpenNote === 'function')
			return void window.NaotaOpenNote(relPath);
		if (typeof window.NaotaEditFile === 'function') return void window.NaotaEditFile(relPath);
		if (typeof window.NaotaOpenFiles === 'function') window.NaotaOpenFiles(relPath);
	};

	// ---- downloads on iPhone and iPad ----
	// iPadOS reports itself as a Mac; only the touch points give it away.
	const isAppleMobile = () => {
		try {
			var agent = navigator.userAgent || '';
			if (/iP(hone|ad|od)/.test(agent)) return true;
			return navigator.platform === 'MacIntel' && (navigator.maxTouchPoints || 0) > 1;
		} catch {
			return false;
		}
	};
	var IMAGE_EXT = /\.(?:png|jpe?g|gif|webp|bmp|svg|heic)$/i;
	var PDF_EXT = /\.pdf$/i;
	var VIEWABLE_EXT =
		/\.(?:png|jpe?g|gif|webp|bmp|svg|heic|pdf|mp4|mov|m4v|webm|mp3|m4a|wav|aac|txt)$/i;
	// A short notice at the bottom, styled like the Settings toast.
	var toastTimer = 0;
	const toast = (message, failed) => {
		if (typeof document === 'undefined') return;
		var previous = document.getElementById('jvLocalToast');
		if (previous) previous.remove();
		clearTimeout(toastTimer);
		var note = document.createElement('div');
		note.id = 'jvLocalToast';
		note.className = 'mp-toast';
		note.setAttribute('role', failed ? 'alert' : 'status');
		if (failed) note.style.background = 'var(--danger, #b42318)';
		note.textContent = String(message || '');
		document.body.appendChild(note);
		toastTimer = setTimeout(() => note.remove(), failed ? 5000 : 2500);
	};
	// Ask the server to open a file outside the brain with the owner's own app.
	const openOnComputer = (path) => {
		var form = new FormData();
		form.append('path', path);
		form.append('brain', activeBrain() || 'brain');
		fetch('/files/open-local', { method: 'POST', body: form })
			.then((res) =>
				res
					.json()
					.catch(() => ({}))
					.then((data) => ({ ok: res.ok, j: data })),
			)
			.then((reply) => {
				if (!reply.ok)
					return toast((reply.j && reply.j.error) || tw('crender.open_local_fail'), true);
				var key = reply.j.action === 'reveal' ? 'crender.revealed_local' : 'crender.opened_local';
				toast(tw(key, { name: baseNameOf(path) }));
			})
			.catch(() => toast(tw('crender.open_local_fail'), true));
	};
	// A download link: it has the download attribute, or points at a file route of this server.
	// #open= editor links and outside http links do not count.
	const isDownloadLink = (anchor) => {
		if (anchor.hasAttribute('download')) return true;
		var href = anchor.getAttribute('href') || '';
		if (/^(blob|data):/i.test(href)) return false;
		try {
			var parsed = new URL(href, window.location.href);
			if (parsed.origin !== window.location.origin) return false;
			return /^\/(?:files\/(?:raw|zip|download)|upload\/raw)(?:\/|$)/i.test(parsed.pathname);
		} catch {
			return false;
		}
	};
	// blob: and data: files: a new window on iOS cannot read this page's blobs, so they go through
	// the system share sheet ("Save to Files").
	const shareBlob = (url, fileName) => {
		try {
			fetch(url)
				.then((res) => res.blob())
				.then((data) => {
					var file = new File([data], fileName || 'file', {
						type: data.type || 'application/octet-stream',
					});
					if (navigator.canShare && navigator.canShare({ files: [file] }))
						return navigator.share({ files: [file] });
					throw new Error('no-share');
				})
				.catch((problem) => {
					if (problem && problem.name === 'AbortError') return; // the owner closed the sheet
					try {
						alert(tw('crender.ios_dl_fail'));
					} catch {}
				});
		} catch {}
	};

	// ---- picture lightbox ----
	// A click on a chat picture opens it large: fit to screen, with Download, New tab and Close; a
	// click on the backdrop or Esc closes, a click on the picture toggles fit and real size. It is
	// a gallery of every picture in the same chat (arrows, keys, one-finger swipe), and phones get
	// pinch zoom and drag.
	var overlay = null,
		shownUrl = '',
		shownName = '',
		pushedHistory = false;
	var gallery = [], // [{url, ten}] of the chat
		galleryIndex = 0,
		stepGallery = null; // moves the open lightbox by -1/+1 (used by the arrow keys)

	// Pure geometry, exported for the tests.
	const pinchStep = (view, start, now) => {
		var zoomed = Math.max(1, Math.min(4, (view.scale * now.distance) / start.distance));
		var factor = zoomed / view.scale;
		return {
			scale: zoomed,
			x: now.x - (start.x - view.x) * factor,
			y: now.y - (start.y - view.y) * factor,
		};
	};
	// Picture links that open the lightbox: chat pictures and customer photos in the inbox.
	var PICTURE_LINKS = 'a.nt-img-link, a.ht-anh';
	// Next index in a gallery of `count`, one step back or on; the ends do not wrap.
	const galleryStep = (count, current, step) => {
		if (!(count > 1)) return 0;
		var delta = step < 0 ? -1 : step > 0 ? 1 : 0;
		return Math.max(0, Math.min(count - 1, (Number(current) || 0) + delta));
	};
	// A finished one-finger move: +1 for a swipe left (next), -1 right (previous), 0 when it was
	// shorter than 50px or mostly vertical.
	const swipeDirection = (dx, dy) => {
		var tooShort = Math.abs(dx) < 50;
		var tooSteep = Math.abs(dx) < Math.abs(dy) * 1.5;
		if (tooShort || tooSteep) return 0;
		return dx < 0 ? 1 : -1;
	};
	const clampPan = (view, dims) => {
		var limitX = Math.max(0, (dims.imageWidth * view.scale - dims.viewportWidth) / 2);
		var limitY = Math.max(0, (dims.imageHeight * view.scale - dims.viewportHeight) / 2);
		var clamp = (value, limit) => Math.max(-limit, Math.min(limit, value));
		return { scale: view.scale, x: clamp(view.x, limitX), y: clamp(view.y, limitY) };
	};

	// iOS saves pictures only through the share sheet, and the sheet only opens inside the tap
	// itself. So on iOS the shown picture is fetched into a File as soon as it appears, and
	// Download opens the sheet at once. Not ready, or no sharing: open the picture in a new window
	// where it can be long-pressed and saved.
	var preparedFile = null; // {url, file} of the shown picture, iOS only
	const extForMime = (type) => {
		var match = /^image\/(png|jpe?g|gif|webp|heic|bmp)/i.exec(type || '');
		return match ? '.' + match[1].toLowerCase().replace('jpeg', 'jpg') : '';
	};
	const downloadName = (fileName, type) => {
		var name = String(fileName || '').split('?')[0] || 'anh';
		return /\.[a-z0-9]{2,5}$/i.test(name) ? name : name + (extForMime(type) || '.jpg');
	};
	const prepareShareFile = (url, fileName) => {
		preparedFile = null;
		var supported =
			url &&
			isAppleMobile() &&
			typeof fetch === 'function' &&
			typeof File === 'function' &&
			navigator.canShare;
		if (!supported) return;
		try {
			fetch(url, { credentials: 'same-origin' })
				.then((res) => {
					if (!res.ok) throw new Error('http ' + res.status);
					return res.blob();
				})
				.then((data) => {
					if (shownUrl !== url || !data || !data.size) return; // moved on to another picture
					var file = new File([data], downloadName(fileName, data.type), {
						type: data.type || 'image/jpeg',
					});
					if (navigator.canShare({ files: [file] })) preparedFile = { url: url, file: file };
				})
				.catch(() => {});
		} catch {}
	};
	const downloadShown = () => {
		if (!shownUrl) return;
		if (isAppleMobile() && preparedFile && preparedFile.url === shownUrl && navigator.share) {
			var file = preparedFile.file,
				viewUrl = shownUrl;
			navigator.share({ files: [file] }).catch((problem) => {
				if (problem && problem.name === 'AbortError') return;
				window.open(viewUrl, '_blank');
			});
			return;
		}
		// The server's &dl=1 forces a download with the real (even Vietnamese) file name; pictures
		// from elsewhere only get the download attribute.
		var link = document.createElement('a');
		link.href = /\/(files|upload)\/raw\?/.test(shownUrl) ? shownUrl + '&dl=1' : shownUrl;
		link.download = shownName || '';
		link.rel = 'noopener';
		document.body.appendChild(link);
		link.click();
		link.remove();
	};
	// Takes the overlay out of the page without touching history: used when one picture replaces
	// another, so the history entry pushed earlier survives for the real close.
	const removeOverlay = () => {
		if (!overlay) return;
		overlay.remove();
		overlay = null;
		shownUrl = '';
		shownName = '';
		gallery = [];
		galleryIndex = 0;
		stepGallery = null;
		preparedFile = null;
		document.body.classList.remove('nt-lb-open');
	};
	// A real close also pops the history entry, or Back would first do nothing visible.
	const closeOverlay = () => {
		if (!overlay) return;
		removeOverlay();
		if (!pushedHistory) return;
		pushedHistory = false;
		try {
			history.back();
		} catch {}
	};
	// One picture link as {url, ten}. data-img-ten is the sender's own name for a picture outside
	// the brain (a pasted file served from /upload/raw), better than the endpoint name.
	const pictureEntry = (link) => {
		var pic = link.querySelector ? link.querySelector('img') : null;
		var url = link.getAttribute('href') || (pic && pic.src) || '';
		if (link.classList && link.classList.contains('ht-anh')) {
			var media = window.NaotaHtMedia;
			return { url: url, ten: media && media.tenAnh ? media.tenAnh(url) : '' };
		}
		var brainPath = link.getAttribute('data-vault-path') || '';
		var label = link.getAttribute('data-img-ten') || '';
		if (!label) label = brainPath ? brainPath.split('/').pop() : url.split('/').pop().split('?')[0];
		return { url: url, ten: label };
	};
	// The chat a picture belongs to: the nearest scrolling list (main chat, Team chat, inbox, a bot
	// test chat), so the gallery never mixes panels.
	const galleryScope = (link) => {
		for (var node = link.parentElement; node && node !== document.body; node = node.parentElement) {
			if (node.matches && node.matches('[data-lb-scope], .transcript, .tm-msgs, .tm-info-imgs'))
				return node;
			var overflow = getComputedStyle(node).overflowY;
			if ((overflow === 'auto' || overflow === 'scroll') && node.scrollHeight > node.clientHeight)
				return node;
		}
		return document.body;
	};
	// Opens `link` with every picture of its chat, in page order, each URL once.
	const openFromLink = (link) => {
		var pictureLinks = Array.prototype.slice.call(
			galleryScope(link).querySelectorAll(PICTURE_LINKS),
		);
		if (pictureLinks.indexOf(link) < 0) pictureLinks = [link];
		var list = [],
			seen = {},
			position = 0;
		pictureLinks.forEach((other) => {
			if (other.classList.contains('hong')) return;
			var item = pictureEntry(other);
			if (!item.url) return;
			if (other === link) position = seen[item.url] !== undefined ? seen[item.url] : list.length;
			if (seen[item.url] !== undefined) return;
			seen[item.url] = list.length;
			list.push(item);
		});
		var entry = list[position] || pictureEntry(link);
		openOverlay(entry.url, entry.ten, list, position);
	};
	// Opening tag and icon of a bar button; the caller closes it.
	const lightboxButton = (action, tipKey, iconName) =>
		`<button type="button" data-lb="${action}" title="${escapeHtml(tw(tipKey))}">${icon(iconName)}`;
	const overlayMarkup = (multiple, withNote) => {
		var arrows = multiple
			? `<button type="button" class="nt-lb-di nt-lb-truoc" data-lb="truoc" aria-label="${escapeHtml(tw('crender.lb_prev'))}" ` +
				`title="${escapeHtml(tw('crender.lb_prev'))}">${icon('chevron-left')}</button>` +
				`<button type="button" class="nt-lb-di nt-lb-sau" data-lb="sau" aria-label="${escapeHtml(tw('crender.lb_next'))}" ` +
				`title="${escapeHtml(tw('crender.lb_next'))}">${icon('chevron-right')}</button>`
			: '';
		return [
			'<div class="nt-lb-bar">',
			'<span class="nt-lb-ten"></span>',
			multiple ? '<span class="nt-lb-dem" aria-live="polite"></span>' : '',
			'<span class="nt-lb-nut">',
			`${lightboxButton('tai', 'crender.lb_dl_title', 'download')} ${escapeHtml(tw('common.download'))}</button>`,
			`${lightboxButton('tab', 'crender.lb_tab', 'external-link')}</button>`,
			`${lightboxButton('dong', 'crender.close_esc', 'x')}</button>`,
			'</span>',
			'</div>',
			withNote ? '<div class="nt-lb-note" role="note"></div>' : '',
			'<div class="nt-lb-khung"><img class="nt-lb-img" alt="" draggable="false"></div>',
			arrows,
		].join('');
	};
	// Loads the neighbours of picture `idx` so a swipe shows them at once.
	const preloadNeighbours = (idx) => {
		[idx - 1, idx + 1].forEach((near) => {
			if (near < 0 || near >= gallery.length) return;
			var preload = new Image();
			if (/^https?:/i.test(gallery[near].url)) preload.referrerPolicy = 'no-referrer';
			preload.src = gallery[near].url;
		});
	};

	// `list` (optional): every picture of the chat as [{url, ten}], `position` this one's index;
	// without it only this picture shows. options.note: a line of plain text under the bar.
	const openOverlay = (url, label, list, position, options) => {
		removeOverlay();
		shownUrl = url;
		shownName = label || '';
		gallery = Array.isArray(list) && list.length ? list : [{ url: url, ten: label || '' }];
		galleryIndex = Math.max(0, Math.min(gallery.length - 1, Number(position) || 0));
		var multiple = gallery.length > 1;
		overlay = document.createElement('div');
		overlay.className = 'nt-lb' + (multiple ? ' co-ds' : '');
		overlay.innerHTML = overlayMarkup(multiple, options && options.note);
		var pic = overlay.querySelector('.nt-lb-img');
		var stage = overlay.querySelector('.nt-lb-khung');
		var noteEl = overlay.querySelector('.nt-lb-note');
		if (noteEl) noteEl.textContent = String(options.note);
		var view = { scale: 1, x: 0, y: 0 };
		var lastPinch = null,
			lastDrag = null,
			draggedAt = 0,
			swipeStart = null;
		const resetZoom = () => {
			view = { scale: 1, x: 0, y: 0 };
		};

		// Shows picture `idx`: name, counter, arrows, back to fit-to-screen.
		const showPicture = (idx) => {
			galleryIndex = idx;
			var item = gallery[idx] || { url: url, ten: label };
			shownUrl = item.url;
			shownName = item.ten || '';
			// textContent, never markup: the name comes from the user.
			overlay.querySelector('.nt-lb-ten').textContent = shownName;
			var counter = overlay.querySelector('.nt-lb-dem');
			if (counter)
				counter.textContent = tw('crender.lb_count')
					.replace('{i}', String(idx + 1))
					.replace('{n}', String(gallery.length));
			var prevBtn = overlay.querySelector('.nt-lb-truoc'),
				nextBtn = overlay.querySelector('.nt-lb-sau');
			if (prevBtn) prevBtn.disabled = idx <= 0;
			if (nextBtn) nextBtn.disabled = idx >= gallery.length - 1;
			resetZoom();
			overlay.classList.remove('that', 'pinch');
			pic.style.transform = '';
			// Another site's picture (a customer's Zalo photo) goes without a referrer, as in the
			// inbox, or its CDN refuses it.
			pic.referrerPolicy = '';
			try {
				if (/^https?:/i.test(shownUrl) && new URL(shownUrl).origin !== location.origin)
					pic.referrerPolicy = 'no-referrer';
			} catch {}
			pic.src = shownUrl;
			pic.alt = shownName;
			prepareShareFile(shownUrl, shownName);
			preloadNeighbours(idx);
		};
		const moveBy = (step) => {
			var target = galleryStep(gallery.length, galleryIndex, step);
			if (target !== galleryIndex) showPicture(target);
		};
		stepGallery = moveBy;
		showPicture(galleryIndex);

		const stagePadding = () => {
			var css = getComputedStyle(stage);
			return {
				left: parseFloat(css.paddingLeft),
				right: parseFloat(css.paddingRight),
				top: parseFloat(css.paddingTop),
				bottom: parseFloat(css.paddingBottom),
			};
		};
		// A touch point relative to the centre of the stage's content box.
		const centerOf = (point) => {
			var bounds = stage.getBoundingClientRect();
			var pad = stagePadding();
			return {
				x: point.clientX - bounds.left - pad.left - (stage.clientWidth - pad.left - pad.right) / 2,
				y: point.clientY - bounds.top - pad.top - (stage.clientHeight - pad.top - pad.bottom) / 2,
			};
		};
		const pinchOf = (points) => {
			var first = centerOf(points[0]),
				second = centerOf(points[1]);
			return {
				x: (first.x + second.x) / 2,
				y: (first.y + second.y) / 2,
				distance: Math.hypot(first.x - second.x, first.y - second.y),
			};
		};
		const applyZoom = () => {
			if (!overlay || !overlay.contains(pic)) return; // an old picture finished loading late
			var pad = stagePadding();
			view = clampPan(view, {
				imageWidth: pic.offsetWidth,
				imageHeight: pic.offsetHeight,
				viewportWidth: stage.clientWidth - pad.left - pad.right,
				viewportHeight: stage.clientHeight - pad.top - pad.bottom,
			});
			if (view.scale <= 1.001) resetZoom();
			overlay.classList.toggle('pinch', view.scale > 1);
			pic.style.transform =
				view.scale > 1 ? `translate(${view.x}px, ${view.y}px) scale(${view.scale})` : '';
		};
		const touchStarted = (event) => {
			if (event.touches.length >= 2) {
				// Real-size mode changes the layout; a pinch always starts from fit-to-screen.
				if (overlay.classList.contains('that')) {
					overlay.classList.remove('that');
					resetZoom();
					applyZoom();
				}
				lastPinch = pinchOf(event.touches);
				lastDrag = null;
				event.preventDefault();
			} else if (event.touches.length === 1) {
				lastDrag = centerOf(event.touches[0]);
				lastPinch = null;
				// One finger on a fitted picture may be a swipe; touchend decides.
				swipeStart = { x: event.touches[0].clientX, y: event.touches[0].clientY };
			}
		};
		const pinchMoved = (event) => {
			var pinchNow = pinchOf(event.touches);
			if (lastPinch && lastPinch.distance > 0 && pinchNow.distance > 0) {
				view = pinchStep(view, lastPinch, pinchNow);
				applyZoom();
				draggedAt = Date.now();
			}
			lastPinch = pinchNow;
		};
		// Drag a zoomed picture; at real size, scroll the stage instead (touch-action:none blocks
		// native scrolling there).
		const dragMoved = (event, zoomed) => {
			var point = centerOf(event.touches[0]);
			if (lastDrag) {
				if (zoomed) {
					view.x += point.x - lastDrag.x;
					view.y += point.y - lastDrag.y;
					applyZoom();
				} else {
					stage.scrollLeft -= point.x - lastDrag.x;
					stage.scrollTop -= point.y - lastDrag.y;
				}
				draggedAt = Date.now();
			}
			lastDrag = point;
			lastPinch = null;
		};
		const touchMoved = (event) => {
			var fingers = event.touches.length;
			if (fingers >= 2) {
				pinchMoved(event);
				lastDrag = null;
			} else if (fingers === 1 && view.scale > 1) dragMoved(event, true);
			else if (fingers === 1 && overlay.classList.contains('that')) dragMoved(event, false);
			else return;
			event.preventDefault();
		};
		const touchEnded = (event) => {
			var lifted = event.changedTouches && event.changedTouches[0];
			var fitted = view.scale <= 1 && !overlay.classList.contains('that');
			if (swipeStart && event.type === 'touchend' && !event.touches.length && lifted && fitted) {
				var step = swipeDirection(lifted.clientX - swipeStart.x, lifted.clientY - swipeStart.y);
				if (step) {
					draggedAt = Date.now();
					moveBy(step);
				}
			}
			if (event.touches.length !== 1) swipeStart = null;
			lastPinch = event.touches.length >= 2 ? pinchOf(event.touches) : null;
			lastDrag = event.touches.length === 1 ? centerOf(event.touches[0]) : null;
		};
		stage.addEventListener('touchstart', touchStarted, { passive: false });
		stage.addEventListener('touchmove', touchMoved, { passive: false });
		stage.addEventListener('touchend', touchEnded);
		stage.addEventListener('touchcancel', touchEnded);
		pic.addEventListener('load', applyZoom);
		// A tap leaves zoom, else toggles fit and real size. Going to real size keeps the tapped
		// spot under the finger, so a large picture opens where the reader was looking.
		pic.addEventListener('click', (event) => {
			event.stopPropagation();
			if (Date.now() - draggedAt < 400) return void event.preventDefault();
			if (view.scale > 1) {
				resetZoom();
				applyZoom();
				return;
			}
			var measurable =
				typeof pic.getBoundingClientRect === 'function' && typeof event.clientX === 'number';
			var before = measurable ? pic.getBoundingClientRect() : null;
			var fracX = before && before.width ? (event.clientX - before.left) / before.width : 0.5;
			var fracY = before && before.height ? (event.clientY - before.top) / before.height : 0.5;
			if (overlay.classList.toggle('that') && before) {
				var after = pic.getBoundingClientRect();
				stage.scrollLeft += after.left + fracX * after.width - event.clientX;
				stage.scrollTop += after.top + fracY * after.height - event.clientY;
			}
		});
		var BAR_ACTIONS = Object.assign(Object.create(null), {
			tai: downloadShown,
			tab: () => window.open(shownUrl, '_blank', 'noopener'),
			truoc: () => moveBy(-1),
			sau: () => moveBy(1),
		});
		overlay.addEventListener('click', (event) => {
			var control = event.target.closest ? event.target.closest('[data-lb]') : null;
			if (control) {
				event.stopPropagation();
				var action = BAR_ACTIONS[control.getAttribute('data-lb')] || closeOverlay;
				return action();
			}
			if (Date.now() - draggedAt < 400 && event.target.closest('.nt-lb-khung')) return;
			if (!event.target.closest('.nt-lb-bar, .nt-lb-note')) closeOverlay(); // the dark backdrop
		});
		document.body.appendChild(overlay);
		document.body.classList.add('nt-lb-open');
		// The phone's Back button and edge swipe must close the picture, not leave Naota, so a
		// history entry is pushed for them to pop.
		if (!pushedHistory) {
			try {
				history.pushState({ jvlb: 1 }, '');
				pushedHistory = true;
			} catch {}
		}
	};

	// ---- page wiring (only where a DOM exists) ----
	// A click with a modifier key or a non-primary button is left to the browser (new tab etc.).
	const isPlainClick = (event) =>
		!(event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button > 0);
	const closestTo = (event, selector) =>
		event.target.closest ? event.target.closest(selector) : null;

	// In-app hash links: each opens its page through a hook another script provides. Pressed again,
	// the same link opens again, which a hashchange listener would miss.
	var HASH_LINKS = [
		['a.nt-cs', 'data-cs', () => window.NaotaOpenCongSu, (value) => value],
		['a.nt-ht', 'data-ht', () => window.NaotaOpenConv, (value) => parseInt(value, 10)],
		['a.nt-task', 'data-task', () => window.NaotaOpenTask, (value) => value],
	];
	// Each route returns true when it has dealt with the click, which ends the search.
	const followHashLink = (event) =>
		HASH_LINKS.some((route) => {
			var link = closestTo(event, route[0]);
			var value = link && link.getAttribute(route[1]);
			if (!value) return false;
			if (!isPlainClick(event)) return true;
			event.preventDefault();
			var open = route[2]();
			if (typeof open === 'function') open(route[3](value));
			return true;
		});
	// The tick box of a task card under a reminder: ticked without leaving the chat.
	const tickTaskCard = (event) => {
		var tick = closestTo(event, '.nt-mt-ck');
		if (!tick) return false;
		event.preventDefault();
		callMineCards('toggle', tick);
		return true;
	};
	// A wikilink travels to its note, in the editor's rendered view too; its text is edited in
	// source mode.
	const openWikiTarget = (event) => {
		var wikiLink = closestTo(event, 'a.nt-wikilink');
		if (!wikiLink) return false;
		if (!isPlainClick(event)) return true; // the #open= href opens a new tab
		event.preventDefault();
		followWikilink(wikiLink);
		return true;
	};
	// A brain file or folder link opens in the app, in the editor's rendered view as well (that
	// view is contenteditable, and links there used to go nowhere). A picture inside the editor is
	// left alone so it can be dragged and deleted like a character.
	const openBrainLink = (event) => {
		var brainLink = closestTo(event, 'a.nt-floc');
		if (!brainLink || brainLink.getAttribute('data-vault-path') == null) return false;
		if (!isPlainClick(event)) return true;
		var vaultPath = brainLink.getAttribute('data-vault-path') || '';
		var hasImage = !!(brainLink.querySelector && brainLink.querySelector('img'));
		if (hasImage && insideEditor(event.target)) return false;
		event.preventDefault();
		var cleanPath = vaultPath.replace(/\/+$/, '');
		var leaf = cleanPath.split('/').pop();
		// Something with an extension is a file (same rule as the Files page).
		var folder = /\/$/.test(vaultPath) || leaf === '' || leaf.indexOf('.') < 0;
		if (!hasImage && !folder) openBrainFile(cleanPath);
		else if (typeof window.NaotaOpenFiles === 'function') window.NaotaOpenFiles(vaultPath);
		else window.open(brainLink.href, '_blank'); // console.js not ready yet
		return true;
	};
	// Inside an editor the browser only places the caret on a web link, so it is opened here.
	const openOutsideLinkInEditor = (event) => {
		var outside = closestTo(event, 'a[href]');
		if (!outside || !insideEditor(event.target)) return false;
		if (!/^(https?:|mailto:)/i.test(outside.getAttribute('href') || '')) return false;
		if (!isPlainClick(event)) return true;
		event.preventDefault();
		window.open(outside.getAttribute('href'), '_blank', 'noopener');
		return true;
	};
	// Artifact cards open the viewer, also inside the editor: the viewer only shows, so this must
	// come before the editor guard, or a card in a note could never be opened.
	const openArtifactCard = (event) => {
		var cardEl = closestTo(event, '.nt-art');
		if (!cardEl || !cardEl.dataset.art) return false;
		event.preventDefault();
		showArtifact(cardEl.dataset.art);
		return true;
	};
	// The editor guard: anything else clicked while writing (a picture, plain text) is being edited,
	// so nothing opens. Every route that must work inside the editor sits above it.
	const stopInsideEditor = (event) => insideEditor(event.target);
	var CLICK_ROUTES = [
		followHashLink,
		tickTaskCard,
		openWikiTarget,
		openBrainLink,
		openOutsideLinkInEditor,
		openArtifactCard,
		stopInsideEditor,
	];

	// iPhone/iPad downloads. The home screen app has no Back button, and a download link opened in
	// the same window replaces the whole app with a file preview, leaving no way back. Every
	// download lands here (chat links, the lightbox, the Files page, the editor, code blocks):
	//   - a picture opens in the lightbox inside the app;
	//   - a PDF opens in the app's own viewer (file-editor.js), with Close, Back and share;
	//   - other files open in a new window, which iOS shows as a sheet with a Done button;
	//   - blob: and data: go through the share sheet, since a new window cannot read them.
	// Desktop and Android are untouched: <a download> works there.
	const appleDownload = (event) => {
		if (!isAppleMobile() || event.defaultPrevented || !isPlainClick(event)) return;
		var link = event.target && event.target.closest ? event.target.closest('a[href]') : null;
		if (!link || !isDownloadLink(link)) return;
		if (event.target.closest('[contenteditable="true"]')) return;
		var url = link.href || link.getAttribute('href') || '';
		var viewUrl = url.replace(/([?&])dl=1(&|$)/, (whole, lead, rest) => (rest ? lead : ''));
		var fileName = link.getAttribute('data-vault-path') || link.getAttribute('download') || '';
		fileName = (
			fileName || decodeURIComponent((/[?&](?:path|name)=([^&]*)/.exec(url) || [0, ''])[1] || '')
		)
			.split('/')
			.pop();
		var kindOf = fileName || viewUrl.split('?')[0];
		var pdfViewer = window.NaotaFileEditor && window.NaotaFileEditor.openPdf;
		if (PDF_EXT.test(kindOf) && typeof pdfViewer === 'function' && !/^(blob|data):/i.test(url)) {
			event.preventDefault();
			event.stopPropagation();
			pdfViewer(viewUrl, fileName);
			return;
		}
		if (link.target === '_blank') return; // already a new window
		event.preventDefault();
		event.stopPropagation();
		if (/^(blob|data):/i.test(url))
			return void shareBlob(url, link.getAttribute('download') || 'file');
		// From inside the lightbox (its Download button) a picture opens in a window to long-press.
		if (IMAGE_EXT.test(kindOf) && !overlay) return void openOverlay(viewUrl, fileName);
		// What Safari can display opens without dl=1; the rest keeps it for the Quick Look sheet.
		window.open(VIEWABLE_EXT.test(kindOf) ? viewUrl : url, '_blank');
	};
	// "- [ ]" boxes: in the editor (.ne-wys) a tick is kept and saved (the editor listens for
	// nt-task-toggle); in chat and read-only views the box is locked. Dataview results have their
	// own handler in dataview.js.
	const taskBoxClicked = (event) => {
		var box = event.target;
		if (!box || box.tagName !== 'INPUT' || box.type !== 'checkbox') return;
		if (!(box.classList && box.classList.contains('md-cb')) || box.closest('.nt-dataview')) return;
		var editorRoot = box.closest('.ne-wys');
		if (!editorRoot) return void event.preventDefault();
		var localLink = event.target.closest ? event.target.closest('a.nt-flocal') : null;
		if (localLink && localLink.getAttribute('data-local-path')) {
			event.preventDefault();
			openOnComputer(localLink.getAttribute('data-local-path'));
			return;
		}
		// Mirror the property into the attribute, so the saved markdown reads [x] or [ ].
		if (box.checked) box.setAttribute('checked', '');
		else box.removeAttribute('checked');
		var item = box.closest('li');
		if (item) item.classList.toggle('task-done', box.checked);
		try {
			editorRoot.dispatchEvent(new CustomEvent('nt-task-toggle', { bubbles: true }));
		} catch {}
	};
	// Task card behaviour and its real state live in mine-cards.js (lazy group "theviec").
	const callMineCards = (method, arg) => {
		if (window.NaotaNapCham)
			window.NaotaNapCham.goi('theviec', () => window.NaotaMineCards[method](arg));
	};
	// Code box Copy button, delegated on the document so it works in every place that renders
	// markdown (main chat, Team chat, file viewer).
	const codeCopyClicked = (event) => {
		var button = event.target;
		if (!button || !button.classList || !button.classList.contains('code-copy')) return;
		var box = button.closest('.code-wrap');
		var codeEl = box && box.querySelector('pre');
		if (!codeEl) return;
		copyToClipboard(codeEl.innerText).then(() => showCopied(button, '\u29c9 Copy'));
	};
	const pictureClicked = (event) => {
		var link = event.target.closest ? event.target.closest('a.nt-img-link') : null;
		// Modified clicks open a new tab; inside an editor the picture is being edited.
		if (!link || !isPlainClick(event)) return;
		if (event.target.closest('[contenteditable="true"], .jvfe-modal, .note-editor')) return;
		event.preventDefault();
		event.stopPropagation();
		openFromLink(link);
	};

	if (typeof document !== 'undefined') {
		// Assigned in here: under node there is no window, and the tests load this file there.
		window.NaotaLightbox = { open: openOverlay, close: closeOverlay, openFrom: openFromLink };
		document.addEventListener('keydown', (event) => {
			if (overlay && event.key === 'Escape') {
				event.preventDefault();
				closeOverlay();
			} else if (
				overlay &&
				stepGallery &&
				(event.key === 'ArrowLeft' || event.key === 'ArrowRight')
			) {
				event.preventDefault();
				stepGallery(event.key === 'ArrowLeft' ? -1 : 1);
			}
		});
		window.addEventListener('popstate', () => {
			if (!overlay) return;
			pushedHistory = false; // the entry just popped is ours, so no second back()
			closeOverlay();
		});
		// Capture phase, registered first, so no vault link handler takes picture clicks.
		document.addEventListener('click', pictureClicked, true);
		document.addEventListener('click', appleDownload, true);
		document.addEventListener('click', taskBoxClicked);
		// A card drawn again (page switch, reload) must show the stored tick, not an empty box.
		var hydrateTimer = 0;
		if (typeof MutationObserver !== 'undefined')
			new MutationObserver(() => {
				if (hydrateTimer || !document.querySelector('.nt-mt:not([data-st])')) return;
				hydrateTimer = setTimeout(() => {
					hydrateTimer = 0;
					callMineCards('hydrate');
				}, 120);
			}).observe(document.documentElement, { childList: true, subtree: true });
		document.addEventListener('click', (event) => {
			CLICK_ROUTES.some((route) => route(event));
		});
		document.addEventListener('click', codeCopyClicked);
		document.addEventListener('keydown', (event) => {
			var active = document.activeElement;
			var onCard = active && active.classList && active.classList.contains('nt-art');
			if ((event.key === 'Enter' || event.key === ' ') && onCard) {
				event.preventDefault();
				showArtifact(active.dataset.art);
			}
		});
		// Capture phase: Esc closes the viewer before it can shrink a maximised chat behind it.
		document.addEventListener(
			'keydown',
			(event) => {
				if (event.key !== 'Escape' || !viewer || !viewer.classList.contains('open')) return;
				event.stopPropagation();
				hideViewer();
			},
			true,
		);
	}

	if (typeof window !== 'undefined') {
		window.mdToHtml = renderMarkdown;
		window.NaotaMath = { upgrade: renderPendingMath, load: requestKatex };
		window.NaotaVisibleMarkdown = stripHidden;
		window.NaotaStreamCut = settledLength;
		// Shared colouring: code-hl.js calls back here for C-like languages.
		window.NaotaHighlight = colorize;
		window.ntImgGone = onImageError; // used by the inline onerror of <img>
		// get(id) lets the editor's converter turn a card back into its original fence.
		window.NaotaArtifacts = {
			open: showArtifact,
			close: hideViewer,
			get: (id) => artifacts[id] || null,
		};
		// console.js uses the same file: URI rule for deep links and open-file chips.
		window.NaotaFileRef = fileRefFromHref;
	}
	if (typeof module !== 'undefined' && module.exports) {
		module.exports = {
			mdToHtml: renderMarkdown,
			visibleMarkdown: stripHidden,
			streamCut: settledLength,
			highlight: colorize,
			wkResolve: findWikiTarget,
			appFilePath: filePathFromHref,
			appFileRef: fileRefFromHref,
			fileUriPath: pathFromFileUri,
			localTarget: classifyAbsolute,
			codeLocalTarget: absoluteFromCode,
			splitLineSuffix: splitLineAnchor,
			// Tests set whether local files may open (true, false, or null to ask again).
			setLocalOpen: (value) => {
				localOpenAllowed = value;
			},
			isDownloadFile: downloadsOnClick,
			imageSize: parseImageSize,
			laLinkTaiFile: isDownloadLink,
			laIOS: isAppleMobile,
			// The picture fallback chain, run for real by the tests.
			ungVienAnh: imageCandidates,
			ghepDuong: joinRelative,
			imgGone: onImageError,
			lightboxPinchStep: pinchStep,
			lightboxClampPan: clampPan,
			lightboxGalleryStep: galleryStep,
			lightboxSwipe: swipeDirection,
			lightboxFileName: downloadName,
		};
	}
})();
