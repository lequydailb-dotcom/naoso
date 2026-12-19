/* ht-media.js - photos and files that CUSTOMERS send, shown in the bot inbox.

   Before this, a customer's photo showed up in the bot inbox as a bare "image https://...jpg" line and a file
   as just its name. Now a photo appears inside the conversation and a file becomes a card to download.

   Both kinds of data were already in each message; the old screen simply ignored them:
     - Personal Zalo keeps LINKS: metadata.image_url for a photo, metadata.attachment {url, name, size} for a file.
     - Every other bot channel (Telegram, Zalo Bot, Slack, WhatsApp, Messenger, Discord, Lark) DOWNLOADS into the
       bot's brain and writes a "[... downloaded to: <path>]" line into the message. Such a file is served through
       /conversations/<id>/media, where the server checks that it sits in the brain's inbox/ or attachments/.

   Only the PURE logic lives here so node can test it (tests/js/test_ht_media.js). No em dash characters. */
(function () {
	'use strict';

	var IMAGE_EXT = /\.(png|jpe?g|gif|webp|bmp|heic)$/i;
	// The download note the gateway appends, in Vietnamese or English (localefmt.chu). The escapes spell the
	// accented Vietnamese words for "downloaded to", so this file holds no raw Vietnamese text.
	var SAVED_NOTE = /\[[^\]\n]*?(?:\u0111\u00e3 t\u1ea3i v\u1ec1|downloaded to):\s*([^\]\n]+)\]/i;
	var BRACKETED = /^\[([^\]\n]+)\]$/;

	function isHttps(value) {
		return /^https:\/\/\S+$/i.test(String(value || '').trim());
	}

	function baseName(value) {
		var trimmed = String(value || '').replace(/[\\/]+$/, '');
		return trimmed.split(/[\\/]/).pop() || trimmed;
	}

	function coDungLuong(bytes) {
		var size = Number(bytes);
		if (!isFinite(size) || size <= 0) return '';
		if (size < 1024) return size + ' B';
		if (size < 1048576) return Math.round(size / 1024) + ' KB';
		return (size / 1048576).toFixed(1) + ' MB';
	}

	// What the sender actually wrote: the download note is dropped, and so is "filler" text (a bare photo link,
	// "[chat.photo]", "[Zalo ca nhan: khach gui image]"), because the customer never typed it.
	function chuThich(text) {
		var words = String(text || '')
			.replace(SAVED_NOTE, '')
			.trim();
		if (!words || isHttps(words) || /^\[[^\]\n]*\]$/.test(words)) return '';
		return words;
	}

	function mediaUrl(conversation, filePath, asDownload) {
		var url =
			'/conversations/' +
			encodeURIComponent(String(conversation || '')) +
			'/media?p=' +
			encodeURIComponent(filePath);
		return asDownload ? url + '&dl=1' : url;
	}

	// One stored message -> { anh: src or "", file: {href, ten, coDung} or null, chu: caption }.
	// `cid` is the conversation id, used to build /conversations/<cid>/media for files saved on this machine.
	function phanTich(message, cid) {
		var msg = message || {};
		var meta = msg.metadata || {};
		var text = String(msg.text || '');
		var note = SAVED_NOTE.exec(text);
		var savedPath = note ? note[1].trim() : '';
		var conversation = cid || msg.conversation_id || '';
		var local = function (filePath, asDownload) {
			return mediaUrl(conversation, filePath, asDownload);
		};
		var out = { anh: '', file: null, chu: chuThich(text) };
		// the owner's own photo or file, sent from the inbox + button and served from this machine the same way
		var own = meta.sent_file;
		if (own && typeof own === 'object' && own.p) {
			var ownName = String(own.name || baseName(own.p));
			if (IMAGE_EXT.test(ownName)) out.anh = local(String(own.p), false);
			else
				out.file = {
					href: local(String(own.p), true),
					ten: ownName,
					coDung: coDungLuong(own.size),
				};
			return out;
		}
		var isImage = String(msg.message_type || '') === 'image';
		if (isImage || (savedPath && IMAGE_EXT.test(savedPath))) {
			if (isHttps(meta.image_url)) out.anh = String(meta.image_url).trim();
			else if (savedPath) out.anh = local(savedPath, false);
			else if (isHttps(text.trim())) out.anh = text.trim();
			if (out.anh) return out;
		}
		var linked = meta.attachment && typeof meta.attachment === 'object' ? meta.attachment : null;
		if (linked && isHttps(linked.url)) {
			out.file = {
				href: String(linked.url).trim(),
				ten: String(linked.name || baseName(linked.url)),
				coDung: coDungLuong(linked.size),
			};
		} else if (savedPath) {
			out.file = { href: local(savedPath, true), ten: baseName(savedPath), coDung: '' };
		}
		if (out.file && out.chu === out.file.ten) out.chu = '';
		return out;
	}

	function photoHtml(src, esc, ic, tw) {
		var safe = esc(src);
		return [
			'<a class="ht-anh" href="' + safe + '" target="_blank" rel="noopener noreferrer">',
			'<img src="' + safe + '" alt="" loading="lazy" referrerpolicy="no-referrer"',
			' onerror="this.parentNode.classList.add(\'hong\')">',
			'<span class="ht-anh-hong">' + ic('image') + ' ' + esc(tw('ht.anh_hong')) + '</span></a>',
		].join('');
	}

	function fileHtml(file, esc, ic, tw) {
		var size = file.coDung ? esc(file.coDung) + ' · ' : '';
		return [
			'<a class="ht-file" href="' +
				esc(file.href) +
				'" target="_blank" rel="noopener noreferrer" download>',
			'<span class="ht-file-ico">' + ic('paperclip') + '</span>',
			'<span class="ht-file-info"><span class="ht-file-ten">' + esc(file.ten) + '</span>',
			'<span class="ht-file-meta">' + size + esc(tw('ht.tai_ve')) + '</span></span>',
			'<span class="ht-file-dl">' + ic('download') + '</span></a>',
		].join('');
	}

	// The media part of a bubble, without the caption. `esc` escapes HTML, `ic` draws an icon, `tw` translates.
	function html(parsed, esc, ic, tw) {
		if (parsed.anh) return photoHtml(parsed.anh, esc, ic, tw);
		if (parsed.file) return fileHtml(parsed.file, esc, ic, tw);
		return '';
	}

	// The preview line in the conversation list must not expose a "[... downloaded to: <server path>]" note or
	// a long photo link. A photo reads "Photo" (plus its caption, if any); a downloaded file reads its name.
	function tomTat(text, tw) {
		var whole = String(text || '');
		var trimmed = whole.trim();
		var note = SAVED_NOTE.exec(whole);
		if (note) {
			var name = baseName(note[1].trim());
			var caption = chuThich(whole);
			return (IMAGE_EXT.test(name) ? tw('ht.anh') : name) + (caption ? ': ' + caption : '');
		}
		var photoLink = isHttps(trimmed) && (IMAGE_EXT.test(trimmed) || /zdn\.vn\//i.test(whole));
		var wrapped = BRACKETED.exec(trimmed);
		if (photoLink || (wrapped && IMAGE_EXT.test(wrapped[1]))) return tw('ht.anh');
		return whole;
	}

	// The name in the lightbox bar: the file name, read from ?p= for photos served by /conversations/<id>/media.
	function tenAnh(href) {
		try {
			var parsed = new URL(href, 'http://x/');
			return baseName(parsed.searchParams.get('p') || parsed.pathname);
		} catch (e) {
			return '';
		}
	}

	// A click on a customer's photo opens it inside Naota (the chat lightbox: a close button, Back closes it)
	// rather than in a new tab, so getting back to the messages is easy. Ctrl/Cmd/middle click, and a photo that
	// failed to load, keep the link's normal new-tab behaviour.
	if (typeof document !== 'undefined') {
		document.addEventListener(
			'click',
			function (e) {
				var a = e.target && e.target.closest ? e.target.closest('a.ht-anh') : null;
				if (!a || a.classList.contains('hong') || !window.NaotaLightbox) return;
				if (e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button > 0) return;
				e.preventDefault();
				e.stopPropagation();
				// opened with every photo of the conversation, so swiping or the arrows reach the others
				if (window.NaotaLightbox.openFrom) {
					window.NaotaLightbox.openFrom(a);
					return;
				}
				var href = a.getAttribute('href') || '';
				window.NaotaLightbox.open(href, tenAnh(href));
			},
			true,
		);
	}

	var API = {
		phanTich: phanTich,
		html: html,
		chuThich: chuThich,
		coDungLuong: coDungLuong,
		tomTat: tomTat,
		tenAnh: tenAnh,
	};
	if (typeof window !== 'undefined') window.NaotaHtMedia = API;
	if (typeof module !== 'undefined' && module.exports) module.exports = API;
})();
