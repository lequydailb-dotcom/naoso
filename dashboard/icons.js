// The dashboard's icon layer, a thin wrapper over the vendored Lucide set.
//
// Why it exists: the dashboard builds HTML from template strings everywhere (innerHTML = `...`),
// so what it needs most is a function that RETURNS AN SVG STRING to drop straight into that HTML.
// Official Lucide works the other way, scanning the DOM for data-lucide attributes. That does not
// fit here: the dashboard re-renders constantly, and rescanning after every innerHTML change is
// slow and easily misses icons.
//
// Three ways to use it:
//   1. In a template string:  `<button>${ic("save")} Save</button>`
//   2. In static HTML:        <i data-ic="save"></i>   (Icons.render() swaps it)
//   3. Status strings:        el.innerHTML = Icons.msg("triangle-alert", err)
//
// Way 3 MATTERS for security: many places used to do el.textContent = "warning " + r.error.
// Adding an icon forces innerHTML, and r.error comes from the server, so plain concatenation
// would open an XSS hole. Icons.msg() escapes the text itself and closes that risk for good.
//
// Icons are drawn with stroke="currentColor", so they FOLLOW the light/dark theme and the text
// colour of wherever they sit, which emoji never could.
(function () {
	'use strict';

	var RAW = window.LucideIcons || {};
	var FALLBACK = 'circle-help';

	// ---- Naota's OWN icons (not in Lucide) -------------------------------------------------
	// "naota-pet" is the mascot's own face: a round orange body, a thin orbit ring, and eyes that
	// GLANCE up and to the right, exactly like the pet at the screen edge and the sidebar badge.
	// The Mascot page used to borrow Lucide's generic smiley, so the tab leading to the pet was the
	// one thing in the app that did not look like it.
	//
	// It works inside the ic() frame (fill="none" stroke="currentColor") because every child shape
	// declares its own fill and stroke, and a child's attribute always beats the inherited one.
	// Coordinates are scaled from pet.js's 320x320 original (body radius 78, eyes offset +16/-12)
	// down to the 24x24 box, so changing the glance there means changing it here too.
	var OWN = {
		'naota-pet':
			'<circle cx="12" cy="12" r="11" fill="none" stroke="#F28C28" stroke-width="1.3" opacity=".55"/>' +
			'<circle cx="12" cy="12" r="8.2" fill="#F28C28" stroke="none"/>' +
			'<ellipse cx="12.1" cy="10.74" rx=".76" ry="1.84" fill="#201E1E" stroke="none"/>' +
			'<ellipse cx="15.26" cy="10.74" rx=".76" ry="1.84" fill="#201E1E" stroke="none"/>',
	};
	var missing = Object.create(null);
	var cache = Object.create(null);

	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}

	// A missing icon is an INVISIBLE icon, a bug that is very hard to spot by eye. So it is
	// reported loudly on the console and a question mark is drawn in its place.
	function bodyOf(name) {
		var body = OWN[name] || RAW[name];
		if (body) return body;
		if (!missing[name]) {
			missing[name] = true;
			console.warn(
				"[icons] Missing icon '" +
					name +
					"'. Add the name to dashboard/icons.manifest.json, then run: python tools/gen_icons.py",
			);
		}
		return RAW[FALLBACK] || '';
	}

	// ic(name, opts) -> an SVG string.
	//   opts.cls   extra classes (e.g. "ic-fill", "ic-lg", "ic-warn")
	//   opts.size  an explicit CSS size (e.g. "18px"); empty means the icon follows the font size
	//   opts.title a label for screen readers; with a title the icon is no longer hidden from them
	function ic(name, opts) {
		var options = opts || {};
		var cls = options.cls || '';
		var size = options.size || '';
		var title = options.title || '';
		var key = [name, cls, size, title].join('|');
		if (cache[key]) return cache[key];

		var attrs = [
			'class="' + esc(cls ? 'ic ' + cls : 'ic') + '"',
			'width="1em" height="1em" viewBox="0 0 24 24"',
			'fill="none" stroke="currentColor" stroke-width="2"',
			'stroke-linecap="round" stroke-linejoin="round"',
		];
		if (size) attrs.push('style="width:' + esc(size) + ';height:' + esc(size) + '"');
		var inner = bodyOf(name);
		if (title) {
			attrs.push('role="img"');
			inner = '<title>' + esc(title) + '</title>' + inner;
		} else {
			attrs.push('aria-hidden="true" focusable="false"');
		}
		var svg = '<svg ' + attrs.join(' ') + '>' + inner + '</svg>';
		cache[key] = svg;
		return svg;
	}

	// msg(name, text) -> safe HTML: the icon plus the text, ESCAPED.
	// Used wherever a status message may carry a string from the server.
	function msg(name, text, opts) {
		return ic(name, opts) + ' ' + esc(text);
	}

	// Shortcuts for the two status strings the dashboard uses most.
	// WARNING: only for text that is NOT escaped yet. Where esc() already ran, put ic() and the
	// text together by hand, or it is escaped twice and the user sees "&amp;lt;" on screen.
	function warn(text) {
		return msg('triangle-alert', text, { cls: 'ic-warn' });
	}

	function okMsg(text) {
		return msg('circle-check', text, { cls: 'ic-ok' });
	}

	// Swap <i data-ic="save"></i> in static HTML for the real SVG. The tag's own classes are
	// carried over so CSS aimed at it still applies.
	function render(root) {
		var scope = root || document;
		var nodes = scope.querySelectorAll ? scope.querySelectorAll('[data-ic]') : [];
		Array.prototype.forEach.call(nodes, function (placeholder) {
			var name = placeholder.getAttribute('data-ic');
			if (!name) return;
			var holder = document.createElement('span');
			holder.innerHTML = ic(name, {
				cls: placeholder.getAttribute('class') || '',
				size: placeholder.getAttribute('data-ic-size') || '',
				title: placeholder.getAttribute('data-ic-title') || '',
			});
			var svg = holder.firstElementChild;
			if (!svg) return;
			if (placeholder.id) svg.id = placeholder.id;
			if (placeholder.parentNode) placeholder.parentNode.replaceChild(svg, placeholder);
		});
	}

	function has(name) {
		return Boolean(RAW[name] || OWN[name]);
	}

	// ---- Messaging CHANNEL marks (Telegram, Zalo...) ----------------------------------------
	//
	// Why not ic() like every other icon: Lucide draws one-colour strokes that follow the text
	// colour, right for function icons and WRONG for telling platforms apart. Two bots side by side
	// in one card grid that differ only by a small word get mixed up; COLOUR is what the eye catches
	// before reading. So these are solid shapes that keep the brand colour on light and dark.
	//
	// Drawn by hand as inline SVG rather than embedded images: crisp at every resolution, no binary
	// files in the repo, and no extra network request while the card grid draws. (Zalo and Meta
	// are now the real logos, see their entries.)
	function channel(label, colour, body) {
		return { nhan: label, mau: colour, than: body };
	}

	// The square comment box used for comments and replies in the inbox, so they never read as the
	// round bubble of a private chat. Only the fill (and Threads' outline) differs.
	var COMMENT_BOX_D =
		'M5.2 3h13.6A2.7 2.7 0 0 1 21.5 5.7v9.1a2.7 2.7 0 0 1-2.7 2.7H10l-4.6 3.6c-.4.3-.9 0-.9-.5' +
		'v-3.1A2.7 2.7 0 0 1 2.5 14.8V5.7A2.7 2.7 0 0 1 5.2 3z';
	var COMMENT_BOX_LINES =
		'<rect x="6.3" y="7" width="11.4" height="1.7" rx=".85" fill="#fff"/>' +
		'<rect x="6.3" y="11.2" width="7.6" height="1.7" rx=".85" fill="#fff"/>';

	function commentBox(fill, outline) {
		return (
			'<path fill="' +
			fill +
			'" d="' +
			COMMENT_BOX_D +
			'"' +
			(outline || '') +
			'/>' +
			COMMENT_BOX_LINES
		);
	}

	var CHANNELS = {
		// A WHITE paper plane on a BLUE ground.
		telegram: channel(
			'Telegram',
			'#229ED9',
			'<rect width="24" height="24" rx="7" fill="#229ED9"/>' +
				'<path fill="#fff" d="M18.75 5.6 4.6 11.25c-.62.25-.6.72.02.9l3.5 1.05 1.35 4.1c' +
				'.17.5.5.58.87.2l1.9-1.85 3.55 2.62c.42.31.86.14.97-.4L19.6 6.2c.11-.55-.24-.8-.85-.6z"/>' +
				'<path fill="#c8e6f7" d="M9.55 13.75 16.5 8.3c.3-.24.6.1.35.4l-5.55 6.2-.12 2.55z"/>',
		),
		// The hand-drawn white Z in a blue bubble looked like one more Messenger bubble beside the
		// real one, so this is the official Zalo mark (the "Zalo" word in its speech bubble).
		// logos/zalo-mark.png is that mark cut out of the white ground of logos/zalo.png (white made
		// transparent, edges kept smooth) and cropped tight, so it fills its box like Messenger's.
		zalo: channel(
			'Zalo',
			'#0068FF',
			'<image href="/static/logos/zalo-mark.png" x="0" y="0" width="24" height="24" preserveAspectRatio="xMidYMid meet"/>',
		),
		// Slack: the four-colour pinwheel as four rounded bars.
		slack: channel(
			'Slack',
			'#4A154B',
			'<rect x="8" y="3" width="3.2" height="9" rx="1.6" fill="#36C5F0"/>' +
				'<rect x="12" y="8" width="9" height="3.2" rx="1.6" fill="#2EB67D"/>' +
				'<rect x="12.8" y="12" width="3.2" height="9" rx="1.6" fill="#ECB22E"/>' +
				'<rect x="3" y="12.8" width="9" height="3.2" rx="1.6" fill="#E01E5A"/>',
		),
		// WhatsApp: the green speech bubble with a handset.
		whatsapp: channel(
			'WhatsApp',
			'#25D366',
			'<path fill="#25D366" d="M12 2.5a9.5 9.5 0 0 0-8.2 14.3L2.5 21.5l4.8-1.26A9.5 9.5 0 1 0 12 2.5z"/>' +
				'<path fill="#fff" d="M8.9 7.2c-.2-.45-.42-.46-.62-.47h-.53c-.18 0-.48.07-.73.34-.25.27-.96.94' +
				'-.96 2.29s.98 2.66 1.12 2.84c.14.18 1.9 3.03 4.68 4.13 2.31.91 2.78.73 3.28.68.5-.05 1.62-.66' +
				' 1.85-1.3.23-.64.23-1.19.16-1.3-.07-.12-.25-.18-.53-.32-.27-.14-1.62-.8-1.87-.89-.25-.09-.43' +
				'-.14-.62.14-.18.27-.71.89-.87 1.07-.16.18-.32.21-.6.07-.27-.14-1.15-.42-2.19-1.35-.81-.72' +
				'-1.36-1.62-1.52-1.89-.16-.27-.02-.42.12-.56.12-.12.27-.32.41-.48.14-.16.18-.27.27-.46.09' +
				'-.18.05-.34-.02-.48-.07-.14-.6-1.5-.84-2.04z"/>',
		),
		// WeChat: two green speech bubbles, the big one behind and the small one in front, two eyes each.
		wechat: channel(
			'WeChat',
			'#07C160',
			'<path fill="#07C160" d="M9.2 3.6c-3.9 0-7 2.6-7 5.9 0 1.9 1.05 3.55 2.7 4.65l-.7 2.1 2.5-1.25c.8.22 ' +
				'1.63.35 2.5.35 3.9 0 7-2.6 7-5.85s-3.1-5.9-7-5.9z"/>' +
				'<circle cx="6.9" cy="8.3" r="1" fill="#fff"/><circle cx="11.5" cy="8.3" r="1" fill="#fff"/>' +
				'<path fill="#07C160" stroke="#fff" stroke-width="1" d="M16 10.4c-3.2 0-5.8 2.15-5.8 4.85s2.6 4.85 5.8 ' +
				'4.85c.68 0 1.33-.1 1.94-.27l2.06 1.07-.57-1.75c1.42-.9 2.37-2.3 2.37-3.9 0-2.7-2.6-4.85-5.8-4.85z"/>' +
				'<circle cx="14.1" cy="14.5" r=".85" fill="#fff"/><circle cx="17.9" cy="14.5" r=".85" fill="#fff"/>',
		),
		// Messenger: the blue speech bubble with the lightning zigzag.
		messenger: channel(
			'Messenger',
			'#0866FF',
			'<path fill="#0866FF" d="M12 2.2C6.5 2.2 2.2 6.2 2.2 11.6c0 2.8 1.15 5.25 3.03 6.95v3.25l2.9-1.6c1.18.33 ' +
				'2.48.5 3.87.5 5.5 0 9.8-4 9.8-9.4S17.5 2.2 12 2.2z"/>' +
				'<path fill="#fff" d="M6.4 14.3l3.06-4.86a1.2 1.2 0 0 1 1.74-.32l2.43 1.82 2.23-1.69c.3-.23.69.13.49.45' +
				'l-3.06 4.86a1.2 1.2 0 0 1-1.74.32l-2.43-1.82-2.23 1.69c-.3.23-.69-.13-.49-.45z"/>',
		),
		// Meta: the infinity mark, used by the Facebook Messenger card on the Connections page since
		// that one connection covers messages, comments and posting; the Messenger channel keeps its
		// own bubble. A hand-drawn stroke looked wrong, so this is the official gradient mark from the
		// owner's file, background removed, as a 128px PNG in the same 24x24 svg box.
		meta: channel(
			'Meta',
			'#0866FF',
			'<image href="/static/logos/meta.png" x="0" y="0" width="24" height="24" preserveAspectRatio="xMidYMid meet"/>',
		),
		// The Meta connection card names every app it covers. Facebook: a white "f" on a blue disc.
		facebook: channel(
			'Facebook',
			'#0866FF',
			'<circle cx="12" cy="12" r="10.5" fill="#0866FF"/>' +
				'<path fill="#fff" d="M13.4 22.4v-7.9h2.3l.35-2.7H13.4v-1.7c0-.78.22-1.3 1.33-1.3h1.42V6.4c-.25-.03-1.1-.1' +
				'-2.07-.1-2.05 0-3.45 1.25-3.45 3.55v2h-2.3v2.7h2.3v7.85z"/>',
		),
		// Instagram: a white camera outline over the warm gradient tile.
		instagram: channel(
			'Instagram',
			'#D62976',
			'<defs><linearGradient id="kenh-ig-g" x1="0" y1="1" x2="1" y2="0"><stop offset="0" stop-color="#FEDA75"/>' +
				'<stop offset=".35" stop-color="#FA7E1E"/><stop offset=".65" stop-color="#D62976"/><stop offset="1" stop-color="#4F5BD5"/>' +
				'</linearGradient></defs><rect width="24" height="24" rx="7" fill="url(#kenh-ig-g)"/>' +
				'<rect x="5.5" y="5.5" width="13" height="13" rx="4" fill="none" stroke="#fff" stroke-width="1.7"/>' +
				'<circle cx="12" cy="12" r="3.1" fill="none" stroke="#fff" stroke-width="1.7"/><circle cx="15.8" cy="8.2" r=".95" fill="#fff"/>',
		),
		// Threads: the white "@"-like swirl on a black tile.
		threads: channel(
			'Threads',
			'#000000',
			'<rect width="24" height="24" rx="7" fill="#000"/>' +
				'<path fill="none" stroke="#fff" stroke-width="1.8" stroke-linecap="round" d="M15.2 11.1c-.4-1.9-1.7-2.9-3.5-2.9' +
				'-2.1 0-3.4 1.6-3.4 3.8s1.3 3.7 3.3 3.7c1.9 0 3.1-1.3 3.1-3.2 0-1.3-.9-2.1-2.3-2.1-1.5 0-2.4.9-2.2 2.1.2 1 1.1' +
				' 1.5 2.1 1.4 2.2-.2 3.2-2.1 2.9-4.5-.3-2.6-2.5-4.4-5.2-4.3C6.9 5.3 5.2 8 5.2 11.8c0 3.9 2.3 6.7 6.4 6.7 2.1 0' +
				' 3.8-.8 4.9-2.1"/>',
		),
		// A Facebook Page COMMENT in the inbox: the comment box in amber.
		fbcomment: channel('Comment', '#F2760B', commentBox('#F2760B')),
		// An Instagram COMMENT: the same box in Instagram pink, a comment and Instagram at a glance.
		igcomment: channel('Instagram comment', '#D62976', commentBox('#D62976')),
		// A Threads reply: the same box in Threads black, outlined so it shows on dark grounds.
		thcomment: channel(
			'Threads reply',
			'#000000',
			commentBox('#111', ' stroke="#fff" stroke-width=".8"'),
		),
		// Discord: the controller face on blurple.
		discord: channel(
			'Discord',
			'#5865F2',
			'<rect width="24" height="24" rx="7" fill="#5865F2"/>' +
				'<path fill="#fff" d="M17.3 7.4a12.3 12.3 0 0 0-3.05-.95l-.38.78a11.4 11.4 0 0 0-3.74 0' +
				'l-.39-.78c-1.07.18-2.1.5-3.05.95C4.76 10.3 4.24 13.1 4.5 15.88a12.4 12.4 0 0 0 3.74 1.9' +
				'l.8-1.3c-.44-.16-.86-.37-1.26-.6l.3-.24a8.8 8.8 0 0 0 7.84 0l.3.24c-.4.23-.82.44-1.26.6' +
				'l.8 1.3a12.4 12.4 0 0 0 3.74-1.9c.3-3.22-.53-6-2.2-8.48zM9.6 14.17c-.73 0-1.33-.68-1.33' +
				'-1.5s.58-1.52 1.33-1.52 1.34.68 1.33 1.52c0 .82-.59 1.5-1.33 1.5zm4.8 0c-.73 0-1.33-.68' +
				'-1.33-1.5s.58-1.52 1.33-1.52 1.34.68 1.33 1.52c0 .82-.58 1.5-1.33 1.5z"/>',
		),
		// Lark / Feishu: the swallow-tail wings as three overlapping shapes.
		lark: channel(
			'Lark',
			'#3370FF',
			'<path fill="#00D6B9" d="M11.2 4.5h5.6c.5 0 .8.2 1 .6l1.6 3.3c-2.3-.3-4.3.2-6.1 1.5z"/>' +
				'<path fill="#3370FF" d="M3.3 9.6c3.4 2.7 6.7 4.7 10.2 5.4 2.5.5 4.6-.2 6.3-2.1l-1.2 3.3' +
				'c-1.4 3.3-5.2 4.6-9.2 3.1-3-1.1-5-3.6-6.1-6.6z"/>' +
				'<path fill="#133C9A" d="M11.3 10.4c2.5-2.3 5.6-3 8.6-1.8 1 .4 1.6 1 1.9 1.6-.7.2-1.4.7-2' +
				' 1.3l-.9 1.4c-1.6 1.9-3.7 2.6-6.3 2.1-1.2-.2-2.4-.6-3.5-1.2z"/>',
		),
		// Internal API: a server you run asks a Chatbot over HTTP. Code brackets on slate.
		api: channel(
			'API',
			'#475569',
			'<rect width="24" height="24" rx="7" fill="#475569"/>' +
				'<path fill="none" stroke="#fff" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"' +
				' d="M9 8l-4 4 4 4M15 8l4 4-4 4M13.2 6.8l-2.4 10.4"/>',
		),
	};

	function channelKey(id) {
		return String(id || '').toLowerCase();
	}

	// kenh(id, opts) -> the platform mark as an SVG string. opts.size (default 1.15em), opts.cls.
	// An unknown channel gives an empty string, NOT a question mark: the caller always stands next
	// to words naming the channel, so an empty spot reads better than a wrong symbol.
	function kenh(id, opts) {
		var mark = CHANNELS[channelKey(id)];
		if (!mark) return '';
		var options = opts || {};
		var size = esc(options.size || '1.15em');
		return (
			'<svg class="kenh-logo ' +
			esc(options.cls || '') +
			'" viewBox="0 0 24 24" width="' +
			size +
			'" height="' +
			size +
			'" role="img" aria-label="' +
			esc(mark.nhan) +
			'" focusable="false">' +
			mark.than +
			'</svg>'
		);
	}

	// Names for networks that a pack listed without a logo (filled by learnChannels).
	var NAMES = {};

	function kenhNhan(id) {
		var key = channelKey(id);
		var mark = CHANNELS[key];
		if (mark) return mark.nhan;
		return NAMES[key] || '';
	}

	function kenhMau(id) {
		var mark = CHANNELS[channelKey(id)];
		return mark ? mark.mau : '';
	}

	// learnChannels(list): learn the logos of channels this file does not know (Store pack
	// channels). The server sends `logo_svg` already filtered to plain drawing elements; an id that
	// is already here keeps its own logo, so a pack can never repaint a core channel.
	// A channel's `network_logos` (#1633: Shopee, Lazada, TikTok Shop... reached through a Store
	// pack) are learnt the same way; an entry without a logo still gives its network a display name
	// (`kenhNhan`), never a logo.
	function learnChannels(list, networks) {
		(list || []).forEach(function (item) {
			if (item && Array.isArray(item.network_logos)) learnChannels(item.network_logos, true);
			var id = channelKey(item && (item.logo || item.id));
			if (!id || CHANNELS[id]) return;
			if (item.logo_svg) {
				CHANNELS[id] = {
					nhan: String(item.nhan || id),
					mau: String(item.mau || ''),
					than: String(item.logo_svg),
					pack: true,
				};
			} else if (networks && item.nhan && !NAMES[id]) {
				NAMES[id] = String(item.nhan);
			}
		});
	}

	window.ic = ic;
	window.Icons = {
		learnChannels: learnChannels,
		ic: ic,
		kenh: kenh,
		kenhNhan: kenhNhan,
		kenhMau: kenhMau,
		kenhDS: function () {
			return Object.keys(CHANNELS);
		},
		msg: msg,
		warn: warn,
		ok: okMsg,
		render: render,
		has: has,
		esc: esc,
		missing: function () {
			return Object.keys(missing);
		},
		count: function () {
			return Object.keys(RAW).length;
		},
		// The name of EVERY available icon, sorted, for places where the OWNER picks an icon (the
		// chat and project icon picker). Nothing else reads window.LucideIcons directly: this file
		// exists to be the one layer between the dashboard and the vendored set.
		names: function () {
			return Object.keys(RAW).sort();
		},
	};

	if (document.readyState === 'loading') {
		document.addEventListener('DOMContentLoaded', function () {
			render();
		});
	} else {
		render();
	}
})();
