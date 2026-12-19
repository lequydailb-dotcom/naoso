/* pin-bar.js: the bar of pinned messages shown above a chat (window.NaotaPinBar).

   Messages can be pinned to the top of a chat, in customer chats and in the main chat, the way Zalo does it:

   - A single bar over the messages shows the first pin: a chat icon, "Message", then "Who: text" on one line.
     With more than one pin, "+N pinned" opens the full list; the "..." next to a pin offers "Move to top" and "Unpin".
   - The open list ("Pinned messages (N)", "Collapse") floats over the messages instead of pushing them down.
   - Tapping a pin jumps to its message (the host keeps loading older pages until it appears, then highlights it).

   There are two hosts: customer chats on the Chatbot page (conversations.js, pins in `conversations` metadata.pins)
   and the main chat of Partners and Chat (chat-pins.js, table `message_pins` of the session store). Each passes a
   list whose first entry is the one the bar shows. This file only turns that list into HTML, so node tests can run
   it (tests/js/test_inbox_pins.js, tests/js/test_chat_pins.js). Styles live in pin-bar.css. */
(function () {
	'use strict';

	var inBrowser = typeof window !== 'undefined';
	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function nothing() {
		return '';
	}

	function translate(key, vars) {
		if (inBrowser && window.t) return window.t(key, vars);
		try {
			var template = require('./i18n/vi.json')[key] || key;
			return String(template).replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch (err) {
			return key;
		}
	}

	function asText(value) {
		return value === null || value === undefined ? '' : String(value);
	}

	function escapeHtml(value) {
		return asText(value).replace(/[&<>"']/g, function (ch) {
			return HTML_ESCAPES[ch];
		});
	}

	function oneLine(value) {
		return asText(value).replace(/\s+/g, ' ').trim();
	}

	function mediaHelper() {
		if (inBrowser && window.NaotaHtMedia) return window.NaotaHtMedia;
		try {
			return require('./ht-media.js');
		} catch (err) {
			return null;
		}
	}

	// The words after "Who:" for one pin: a photo becomes "Photo" (plus its caption), a file its name, text its first
	// words on one line. `icon` goes in front of the words (Zalo shows a photo icon before "Ảnh").
	function preview(pin) {
		var item = pin || {};
		var media = mediaHelper();
		var parsed = media ? media.phanTich(item, item.conversation_id) : null;
		if (parsed && parsed.anh) {
			var caption = parsed.chu ? ': ' + oneLine(parsed.chu) : '';
			return { icon: 'image', text: translate('pin.photo') + caption };
		}
		if (parsed && parsed.file) return { icon: 'paperclip', text: parsed.file.ten };
		var raw = item.text || '';
		var summary = oneLine(media && media.tomTat ? media.tomTat(raw, translate) : raw);
		var kind = item.message_type;
		if (summary === '' && kind && kind !== 'text') {
			return { icon: kind === 'audio' ? 'mic' : 'paperclip', text: kind };
		}
		return { icon: '', text: summary };
	}

	var LEAD_MARK_RE = /^\s{0,3}(#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)/;
	var LINK_RE = /!?\[([^\]]*)\]\([^)]*\)/g;
	var EMPHASIS_RE = /(\*\*|__|\*|~~|`)/g;
	var TAG_RE = /<[^>]+>/g;
	var RULE_ONLY_RE = /^[-=|:\s]+$/;

	// Main-chat answers are markdown: take the first line that has words, minus the marks around them (#, **, `, >,
	// list bullets, a link's address), so "## Báo cáo **tuần**" comes out as "Báo cáo tuần".
	function plain(md) {
		var rows = asText(md)
			.replace(/```[\s\S]*?```/g, ' ')
			.split(/\n/);
		for (var index = 0; index < rows.length; index++) {
			var stripped = rows[index]
				.replace(LEAD_MARK_RE, '')
				.replace(LINK_RE, '$1')
				.replace(EMPHASIS_RE, '')
				.replace(TAG_RE, '');
			var words = oneLine(stripped);
			if (words && !RULE_ONLY_RE.test(words)) return words;
		}
		return '';
	}

	function button(attrs, inner) {
		return '<button type="button" ' + attrs + '>' + inner + '</button>';
	}

	function menuHtml(messageId, alreadyFirst) {
		var toTop = alreadyFirst
			? ''
			: button(
					'role="menuitem" class="pb-mi" data-pin-act="top" data-mid="' + messageId + '"',
					escapeHtml(translate('pin.top')),
				);
		var unpin = button(
			'role="menuitem" class="pb-mi danger" data-pin-act="unpin" data-mid="' + messageId + '"',
			escapeHtml(translate('pin.unpin')),
		);
		return '<div class="pb-menu" role="menu">' + toTop + unpin + '</div>';
	}

	// One pin: the part that leads to the message, then its "...". `who` names the sender (conversations.js knows the
	// chat, the agent name and the generic names to leave out). `menu`: this pin's menu is open; `first`: it is
	// already on top, so its menu offers no "Move to top".
	function rowHtml(p, o) {
		var icon = o.ic || nothing;
		var shown = o.preview ? o.preview(p) : preview(p);
		var sender = o.who ? o.who(p) : p.sender_name || '';
		var messageId = escapeHtml(p.message_id);
		var prefix = sender ? sender + ': ' : '';
		var iconPart = shown.icon ? '<span class="pb-mic">' + icon(shown.icon) + '</span>' : '';
		var line = (sender ? escapeHtml(sender) + ': ' : '') + iconPart + escapeHtml(shown.text);
		var goLabel = translate('pin.go', { text: prefix + shown.text });
		var optionsLabel = escapeHtml(translate('pin.opts'));
		var classes = 'pb-row' + (p.gone ? ' gone' : '') + (o.menu ? ' menu-on' : '');
		var goButton = button(
			'class="pb-go" data-pin-go="' +
				messageId +
				'" aria-label="' +
				escapeHtml(goLabel) +
				'" title="' +
				escapeHtml(p.gone ? translate('pin.gone') : goLabel) +
				'"',
			'<span class="pb-ic" aria-hidden="true">' +
				icon('message-circle') +
				'</span><span class="pb-t"><b>' +
				escapeHtml(translate('pin.kind')) +
				'</b><span class="pb-line">' +
				line +
				'</span></span>',
		);
		var dotsButton = button(
			'class="pb-dots" data-pin-menu="' +
				messageId +
				'" aria-haspopup="menu" aria-expanded="' +
				(o.menu ? 'true' : 'false') +
				'" aria-label="' +
				optionsLabel +
				'" title="' +
				optionsLabel +
				'"',
			icon('ellipsis'),
		);
		var menu = o.menu ? menuHtml(messageId, o.first) : '';
		return (
			'<div class="' + classes + '">' + goButton + (o.more || '') + dotsButton + menu + '</div>'
		);
	}

	// The full bar. `o`: {open, menu (id of the message whose menu is open), ic, who, preview}. No pins gives "".
	function barHtml(pins, o) {
		var list = pins || [];
		var opts = o || {};
		if (list.length === 0) return '';
		var icon = opts.ic || nothing;
		var count = list.length;
		var drawRow = function (pin, position, extra) {
			return rowHtml(pin, {
				ic: icon,
				who: opts.who,
				preview: opts.preview,
				menu: String(opts.menu) === String(pin.message_id),
				first: position === 0,
				more: extra,
			});
		};
		var moreButton =
			count > 1
				? button(
						'class="pb-more" aria-expanded="' + (opts.open ? 'true' : 'false') + '"',
						escapeHtml(translate('pin.more', { n: count - 1 })) + icon('chevron-down'),
					)
				: '';
		var bar = '<div class="pb-bar">' + drawRow(list[0], 0, moreButton) + '</div>';
		if (!opts.open || count < 2) return bar;
		var title = escapeHtml(translate('pin.title', { n: count }));
		var rows = list
			.map(function (pin, position) {
				return drawRow(pin, position, '');
			})
			.join('');
		return (
			bar +
			'<div class="pb-panel" role="region" aria-label="' +
			title +
			'"><div class="pb-head"><b>' +
			title +
			'</b>' +
			button(
				'class="pb-less" aria-expanded="true"',
				escapeHtml(translate('pin.less')) + icon('chevron-up'),
			) +
			'</div><div class="pb-list">' +
			rows +
			'</div></div>'
		);
	}

	// Cheap fingerprint of the list so the bar is only redrawn on change (the 5-second poll sends it every time).
	function sig(pins) {
		return (pins || [])
			.map(function (pin) {
				var gone = pin.gone ? 1 : 0;
				var text = String(pin.text || '').slice(0, 80);
				return pin.message_id + ':' + gone + ':' + (pin.sender_name || '') + ':' + text;
			})
			.join(',');
	}

	var api = { preview: preview, plain: plain, rowHtml: rowHtml, barHtml: barHtml, sig: sig };
	if (inBrowser) window.NaotaPinBar = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
