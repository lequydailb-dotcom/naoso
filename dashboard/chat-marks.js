/* chat-marks.js - the chat outline: jump straight back to an earlier question.
 *
 * Each question the owner asked is a mark, and so is every PINNED answer (the pin button under
 * an answer, app.js doiGhim), placed where it sits in the chat and drawn with a pin icon
 * instead of a number. Together they work as the chat's table of contents.
 *
 * People know this from ChatGPT: a column of small ticks on the right, one per question, and
 * hovering opens a list that jumps back to the old prompt. Without it, finding an old question
 * in a long chat means dragging the whole pane by hand.
 *
 * Three design choices, written down because each has a wrong version that looks nicer:
 *
 * 1. app.js is NOT edited. The module watches #chatArea with a MutationObserver and rebuilds
 *    the outline. Hooking appendUserMessage, loading an old chat and clearing the chat is three
 *    places, and the fourth one added later will not get hooked. Watching the RESULT misses
 *    nothing.
 *
 * 2. The outline lives INSIDE #chatArea as position:sticky, not as a position:fixed layer.
 *    #chatArea is MOVED between the main screen and the Chat page (console.js borrows the node).
 *    As a child it travels along for free; a fixed layer would have to chase the pane, and that
 *    chase never lines up with page switches.
 *
 *    EXCEPTION: on a PHONE the "≡ n/m" button stands in the LABEL ROW above the chat (next to
 *    the zoom button), not in a corner of the scrolling pane. The first version stuck it in the
 *    top-right corner of the pane: the owner's bubbles are right-aligned, so wherever you
 *    scrolled the button covered text, while the label row above had room to spare. So every
 *    rebuild asks again where the button belongs (phoneSlot) instead of assuming it is still a
 *    child of #chatArea, and body class changes (the Chat page borrowing #chatArea) rebuild too.
 *
 * 3. Insert LAZILY and remove it when there are too few marks. `.transcript:empty::after` is the
 *    "speak or type to start" prompt; a permanent child would make #chatArea non-empty and that
 *    prompt would vanish silently. app.js already notes this trap for #newMsgBtn.
 */
(function () {
	'use strict';

	var MIN_MARKS = 2; // a single question leaves nothing to jump back to, so show nothing
	var MAX_GAP = 11; // gap between two ticks (px) while there is room
	var MIN_GAP = 4; // long chats are squeezed, but below this the ticks merge
	var NARROW_BELOW = 860; // the same narrow breakpoint as the Chat page (console.js)
	var PREVIEW_CHARS = 70; // characters shown per entry in the list
	var OPEN_DELAY = 260; // ms the pointer must rest on the strip before the list opens
	var CLOSE_DELAY = 220;
	var REBUILD_DELAY = 120;
	var FLASH_MS = 1200;

	var area = null;
	var host = null;
	var rail = null;
	var panel = null;
	var sheet = null;
	var marks = []; // [{el, text, ghim}]
	var lastSignature = ''; // content signature, so a rebuild that changes nothing is skipped
	var rebuildTimer = null;
	var scrollFrame = 0;
	var closeTimer = null;
	var openTimer = null;

	// Narrow screens get a DIFFERENT mode, not a shrunken strip. Ticks need hovering, which a
	// finger cannot do, and a touch strip on the right edge would steal the swipe that scrolls.
	// So the phone gets one button that opens a bottom sheet with rows big enough to tap.
	function isNarrow() {
		try {
			return window.innerWidth < NARROW_BELOW;
		} catch (e) {
			return false;
		}
	}

	// Where the phone "≡ n/m" button stands: the label row right above the chat. On the Naota
	// screen that is the .panel-acts group (next to zoom), on the Chat page the .chatpage-bar,
	// and on the Partners page (no label row) the end of the partner's name row, .ws-marks-host
	// (workspace.js). Looked up from the FRAME that holds #chatArea, never a fixed id, because the
	// node moves between pages. Nothing found: fall back to the pane corner.
	function phoneSlot() {
		if (!area || !area.closest) return null;
		var frame = area.closest('.hud-right, .chatpage-main, .ws-main');
		if (!frame) return null;
		return frame.querySelector('.panel-label .panel-acts, .chatpage-bar, .ws-marks-host');
	}

	function shorten(text) {
		var flat = String(text == null ? '' : text)
			.replace(/\s+/g, ' ')
			.trim();
		if (flat.length <= PREVIEW_CHARS) return flat;
		return flat.slice(0, PREVIEW_CHARS - 1) + '…';
	}

	// Title of a pinned answer: its first heading (# ...), else its first line of text, with the
	// markdown marks removed. It reads the source markdown (dataset.md), not the rendered text,
	// because a table, code block or image drawn on screen makes the first line junk.
	function pinnedTitle(el) {
		var source = el.dataset && el.dataset.md != null ? el.dataset.md : '';
		if (window.NaotaVisibleMarkdown) {
			try {
				source = window.NaotaVisibleMarkdown(source);
			} catch (e) {}
		}
		var lines = [];
		String(source || el.textContent || '')
			.split('\n')
			.forEach(function (raw) {
				var line = raw.trim();
				if (line && !/^(```|\||---|!\[)/.test(line)) lines.push(line);
			});
		var heading = null;
		for (var i = 0; i < lines.length && heading === null; i++) {
			if (/^#{1,6}\s/.test(lines[i])) heading = lines[i];
		}
		var title = (heading || lines[0] || '')
			.replace(/^#{1,6}\s+/, '')
			.replace(/^([-*+]|\d+[.)])\s+/, '')
			.replace(/\[([^\]]*)\]\([^)]*\)/g, '$1')
			.replace(/[*_`~]+/g, '');
		return shorten(title);
	}

	// Marks = the owner's questions plus pinned answers (`data-pinned`), in chat order.
	function collectMarks() {
		if (!area) return [];
		var found = area.querySelectorAll('.msg-user, .msg-naota[data-pinned]');
		return Array.prototype.map.call(found, function (el) {
			if (el.classList.contains('msg-naota')) {
				return { el: el, text: pinnedTitle(el) || window.t('cmark.answer_untitled'), ghim: true };
			}
			// dataset.text is exactly what the owner typed (app.js keeps it for resend and edit).
			// Fall back to the bubble's text for messages built some other way.
			var typed = el.dataset && el.dataset.text != null ? el.dataset.text : el.textContent;
			return { el: el, text: shorten(typed) || window.t('cmark.attachment_only') };
		});
	}

	function onHostClick(e) {
		var hit = e.target.closest ? e.target.closest('[data-cm]') : null;
		if (!hit) return;
		e.preventDefault();
		jumpTo(parseInt(hit.getAttribute('data-cm'), 10));
	}

	function ensureHost() {
		if (host) return host;
		host = document.createElement('div');
		host.id = 'chatMarks';
		// rebuild() fills the inside, because the desktop and phone modes are built differently.
		// These handlers only matter on desktop, but binding them once is enough: the phone mode
		// has no matching nodes, so they quietly do nothing.
		//
		// Hovering anywhere in the block opens the list and leaving closes it. They listen on the
		// WRAPPER, not the strip alone, so moving from the strip into the list still counts as
		// inside. Opening by pointer is DELAYED: a pointer that only brushes the right edge (to
		// select to the end of a line, or drag the scrollbar) does not pop a list over the text.
		// Resting on the strip for a moment is the intent to open. Keyboard focus opens at once.
		host.addEventListener('mouseenter', scheduleOpen);
		host.addEventListener('mouseleave', function () {
			clearTimeout(openTimer);
			closePanel();
		});
		host.addEventListener('focusin', openPanel);
		host.addEventListener('focusout', function (e) {
			if (!host.contains(e.relatedTarget)) closePanel();
		});
		host.addEventListener('click', onHostClick);
		return host;
	}

	// While the owner is selecting text, do NOT open the list. Both signs matter:
	//   - a non-zero `e.buttons`: the button is held, the drag is still going on;
	//   - a non-empty selection: the drag is done and the owner is heading for Copy or Ctrl+C,
	//     and a box popping across now would break exactly that.
	// Without this, copying any old sentence gets blocked by the list.
	function isSelecting(e) {
		if (e && typeof e.buttons === 'number' && e.buttons !== 0) return true;
		try {
			var picked = window.getSelection();
			return Boolean(picked && !picked.isCollapsed && String(picked).trim());
		} catch (err) {
			return false;
		}
	}

	function scheduleOpen(e) {
		clearTimeout(openTimer);
		// Already open (the pointer looped out and back): keep it open without waiting.
		if (panel && !panel.hidden) return openPanel(e);
		if (isSelecting(e)) return;
		openTimer = setTimeout(function () {
			openPanel();
		}, OPEN_DELAY);
	}

	function openPanel(e) {
		clearTimeout(closeTimer);
		if (isSelecting(e) || !panel || !marks.length) return;
		panel.hidden = false;
		// Bring the entry being read into view: in a long chat the list scrolls, and opening it
		// at the top while reading the middle would mean scrolling by hand again.
		var current = panel.querySelector('.cm-muc.active');
		if (current && current.scrollIntoView) {
			try {
				current.scrollIntoView({ block: 'nearest' });
			} catch (err) {}
		}
	}

	// Closing is DELAYED. The layout already removes the gap between ticks and list, but real
	// pointers do not move straight: drifting a little past the edge and back is normal, and
	// closing at once would miss every time. A second guard for "it opens too far away to reach".
	function closePanel(now) {
		clearTimeout(closeTimer);
		if (now) {
			if (panel) panel.hidden = true;
			return;
		}
		closeTimer = setTimeout(function () {
			if (panel) panel.hidden = true;
		}, CLOSE_DELAY);
	}

	function jumpTo(index) {
		var mark = marks[index];
		if (!mark || !area) return;
		// Measured as the difference of two getBoundingClientRect calls, NOT offsetTop: offsetTop
		// is relative to offsetParent, which changes as #chatArea moves between pages.
		var shift = mark.el.getBoundingClientRect().top - area.getBoundingClientRect().top;
		var destination = area.scrollTop + shift - 12;
		try {
			area.scrollTo({ top: destination, behavior: 'smooth' });
		} catch (e) {
			area.scrollTop = destination;
		}
		closePanel(true);
		closeSheet();
		mark.el.classList.add('cm-vua-nhay');
		setTimeout(function () {
			mark.el.classList.remove('cm-vua-nhay');
		}, FLASH_MS);
	}

	function toggleEach(nodes, activeIndex) {
		for (var i = 0; i < nodes.length; i++) nodes[i].classList.toggle('active', i === activeIndex);
	}

	// Which mark is being read: the LAST one at or above the sight line.
	//
	// The sight line is NOT the top edge. Measured in Chromium: at the edge, question 4 and its
	// answer were plainly on screen while the strip still lit tick 3, only because a few dozen
	// pixels of answer 3 hung at the top. Lowering the line makes the lit tick match what fills
	// the screen. It is capped at 180px so chats with short answers do not skip several at once.
	function markCurrent() {
		// Do NOT bail out on a missing rail: the phone mode has none, and bailing would freeze the
		// "4/9" on its button at the first build, wrong while looking alive.
		if (!area || !marks.length) return;
		var sightLine = area.getBoundingClientRect().top + Math.min(180, area.clientHeight * 0.4);
		var at = 0;
		for (var i = 0; i < marks.length; i++) {
			if (marks[i].el.getBoundingClientRect().top > sightLine) break;
			at = i;
		}
		// Select ticks by class, not rail.children: the list box is also a child of the rail,
		// so counting children would mix it in as soon as anyone reorders the build.
		if (rail) toggleEach(rail.querySelectorAll('.cm-vach'), at);
		// The phone has no ticks to show the position, so its button says it in text.
		var counter = host && host.querySelector('.cm-nut-so');
		if (counter) counter.textContent = at + 1 + '/' + marks.length;
		// Highlight the current entry in BOTH the hover list and the sheet; only one is alive.
		toggleEach((host || document).querySelectorAll('.cm-muc'), at);
		if (sheet) toggleEach(sheet.querySelectorAll('.cm-muc'), at);
	}

	function pinIcon() {
		return window.ic ? window.ic('pin') : '';
	}

	function entriesHtml() {
		return marks
			.map(function (mark, i) {
				var badge = mark.ghim ? pinIcon() : i + 1;
				return (
					'<button type="button" class="cm-muc' +
					(mark.ghim ? ' cm-ghim' : '') +
					'" data-cm="' +
					i +
					'"><span class="cm-so">' +
					badge +
					'</span>' +
					escapeHtml(mark.text) +
					'</button>'
				);
			})
			.join('');
	}

	function tickLabel(mark, i) {
		if (mark.ghim) return window.t('cmark.pinned_answer', { ten: mark.text });
		return window.t('cmark.question_n', { so: i + 1 });
	}

	function buildPhone() {
		// PHONE: no pointer to hover, so no ticks. A small button that opens a sheet rising from
		// the bottom, within reach of the thumb, rows big enough to tap. The button always says
		// "question n of m", which the desktop ticks say with their shape.
		host.innerHTML =
			'<button type="button" class="cm-nut" aria-haspopup="dialog">' +
			'<span class="cm-nut-ic" aria-hidden="true"></span>' +
			'<span class="cm-nut-so"></span></button>';
		rail = null;
		panel = null;
		host.querySelector('.cm-nut').onclick = openSheet;
	}

	function buildDesktop() {
		host.innerHTML =
			'<div class="cm-ray" role="navigation" aria-label="' +
			escapeHtml(window.t('cmark.ray_aria')) +
			'"></div>';
		rail = host.querySelector('.cm-ray');
		var ticks = marks
			.map(function (mark, i) {
				return (
					'<button type="button" class="cm-vach' +
					(mark.ghim ? ' cm-ghim' : '') +
					'" data-cm="' +
					i +
					'" tabindex="-1" aria-label="' +
					escapeHtml(tickLabel(mark, i)) +
					'"></button>'
				);
			})
			.join('');
		// Ticks and list are written in ONE pass: the list is a child of the rail, so writing the
		// rail's innerHTML on its own would wipe it and leave `panel` pointing at a detached node.
		// Hover would then have nothing to open, while the code still "assigns panel".
		rail.innerHTML = ticks + '<div class="cm-hop" hidden>' + entriesHtml() + '</div>';
		panel = rail.querySelector('.cm-hop');
		closeSheet(); // leaving phone size leaves the sheet nowhere to stand
	}

	function place(slot) {
		// Into #chatArea it goes FIRST: app.js inserts new messages before #newMsgBtn, which stays
		// last, so the two never fight over a spot. Sticky still holds across the scroll area.
		if (slot === area) area.insertBefore(host, area.firstChild);
		// In the label row it stands BEFORE the zoom buttons (.panel-acts sits on the right
		// edge); on the Chat page bar it goes last, after the project chip.
		else if (slot.classList.contains('panel-acts')) slot.insertBefore(host, slot.firstChild);
		else slot.appendChild(host);
	}

	function rebuild() {
		if (!area) return;
		marks = collectMarks();
		if (marks.length < MIN_MARKS) return detach();
		var narrow = isNarrow();
		// Switching mode (rotating a phone, resizing the window) must rebuild from scratch: the
		// two modes have different nodes, and keeping the old ones leaves ticks on a phone.
		var signature =
			(narrow ? 'm|' : 'd|') +
			marks.length +
			'|' +
			marks
				.map(function (mark) {
					return (mark.ghim ? '\u0001' : '') + mark.text;
				})
				.join('');
		// The phone button sits in the label row, the desktop strip inside the pane.
		var slot = (narrow && phoneSlot()) || area;
		var placed = Boolean(host) && host.parentNode === slot;
		if (placed && signature === lastSignature) {
			sizeRail();
			markCurrent();
			return;
		}
		lastSignature = signature;
		ensureHost();
		if (narrow) buildPhone();
		else buildDesktop();
		if (!placed) place(slot);
		// The pane keeps a right margin for the strip only while the strip really shows, and only
		// on desktop (the phone has a corner button, nothing to avoid).
		try {
			area.classList.toggle('cm-co-thanh', !isNarrow());
		} catch (e) {}
		sizeRail();
		markCurrent();
	}

	// ---- The bottom sheet (phone only) ---------------------------------------------------
	// Attached to BODY, not to #chatMarks. #chatMarks sits in the scrolling chat pane, while a
	// full-screen overlay must be anchored to the SCREEN; inside the pane it would scroll with
	// the content and its dim backdrop would cover only the pane. In exchange it is cleaned up
	// by hand when closed.
	function onSheetClick(e) {
		// Tapping outside the sheet (on the dim backdrop) closes it: the first thing anyone tries
		// before hunting for the X, especially one-handed.
		var onClose = e.target.closest && e.target.closest('.cm-tam-dong');
		if (e.target === sheet || onClose) return closeSheet();
		var hit = e.target.closest ? e.target.closest('[data-cm]') : null;
		if (hit) jumpTo(parseInt(hit.getAttribute('data-cm'), 10));
	}

	function openSheet() {
		closeSheet();
		var title = window.t('cmark.sheet_title');
		sheet = document.createElement('div');
		sheet.className = 'cm-tam-lop';
		sheet.innerHTML =
			'<div class="cm-tam" role="dialog" aria-label="' +
			escapeHtml(title) +
			'"><div class="cm-tam-dau"><b>' +
			title +
			'</b><button type="button" class="cm-tam-dong" aria-label="' +
			escapeHtml(window.t('common.close')) +
			'">\u2715</button></div><div class="cm-tam-ds">' +
			entriesHtml() +
			'</div></div>';
		document.body.appendChild(sheet);
		sheet.addEventListener('click', onSheetClick);
		markCurrent();
		var current = sheet.querySelector('.cm-muc.active');
		if (current && current.scrollIntoView) {
			try {
				current.scrollIntoView({ block: 'center' });
			} catch (e) {}
		}
	}

	function closeSheet() {
		if (sheet && sheet.parentNode) sheet.parentNode.removeChild(sheet);
		sheet = null;
	}

	function sizeRail() {
		if (!rail || !area || !marks.length) return; // the phone mode has no rail
		var paneHeight = area.clientHeight;
		rail.style.height = paneHeight + 'px';
		// Roomy gaps while there is space, squeezed as the chat grows. At the floor it stops
		// squeezing: merged ticks are only decoration, and from then on the hover list (which
		// scrolls on its own) is the real way in.
		var room = Math.max(0, paneHeight - 48);
		var gap = marks.length > 1 ? room / (marks.length - 1) : MAX_GAP;
		gap = Math.min(MAX_GAP, Math.max(MIN_GAP, gap));
		rail.style.setProperty('--cm-cach', gap + 'px');
	}

	function detach() {
		closeSheet();
		if (host && host.parentNode) host.parentNode.removeChild(host);
		// Drop the right margin too, or the pane keeps blank space for a strip that is gone.
		try {
			if (area) area.classList.remove('cm-co-thanh');
		} catch (e) {}
		lastSignature = '';
		marks = [];
	}

	function escapeHtml(text) {
		return String(text)
			.replace(/&/g, '&amp;')
			.replace(/</g, '&lt;')
			.replace(/>/g, '&gt;')
			.replace(/"/g, '&quot;');
	}

	function scheduleRebuild() {
		clearTimeout(rebuildTimer);
		rebuildTimer = setTimeout(rebuild, REBUILD_DELAY);
	}

	function onScroll() {
		if (scrollFrame) return;
		scrollFrame = requestAnimationFrame(function () {
			scrollFrame = 0;
			markCurrent();
		});
	}

	function start() {
		area = document.getElementById('chatArea');
		if (!area) return;
		// childList only, NOT subtree: while Naota answers, the bubble redraws word by word.
		// Watching the subtree would rebuild the outline dozens of times per answer while the
		// number of QUESTIONS never changes.
		try {
			new MutationObserver(scheduleRebuild).observe(area, { childList: true });
		} catch (e) {}
		// Pinning or unpinning an answer changes an ATTRIBUTE of a bubble, not a child of
		// #chatArea, so the observer above misses it. app.js fires "nt-pins" on #chatArea instead
		// (still nobody calls anybody directly).
		area.addEventListener('nt-pins', scheduleRebuild);
		area.addEventListener('scroll', onScroll, { passive: true });
		window.addEventListener('resize', scheduleRebuild);
		// A page switch (into or out of Chat) is not a childList change of #chatArea, the node is
		// borrowed whole, yet the phone button stands OUTSIDE the pane and has to follow. The Chat
		// page toggles the on-chat class on body: listen to exactly that.
		try {
			new MutationObserver(scheduleRebuild).observe(document.body, {
				attributes: true,
				attributeFilter: ['class'],
			});
		} catch (e) {}
		// While the button is held for a drag, the strip ignores the pointer (.cm-dang-chon in
		// the CSS). Listen on the DOCUMENT, not the pane: a drag often starts in a bubble and ends
		// outside, and that `mouseup` lands outside #chatArea. Listening narrowly would never
		// clear the class and the strip would stay dead.
		document.addEventListener(
			'mousedown',
			function (e) {
				if (e.button !== 0 || !area) return;
				// A press on the strip itself is not a selection, it is a click to jump back.
				if (host && e.target && host.contains(e.target)) return;
				area.classList.add('cm-dang-chon');
			},
			true,
		);
		document.addEventListener(
			'mouseup',
			function () {
				if (area) area.classList.remove('cm-dang-chon');
			},
			true,
		);
		// Esc closes the sheet. Tablets with a keyboard fall into this narrow size too, and a
		// full-screen overlay with no Esc becomes a trap.
		document.addEventListener('keydown', function (e) {
			if (e.key === 'Escape' && sheet) closeSheet();
		});
		rebuild();
	}

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
	else start();

	window.NaotaChatMarks = { refresh: rebuild, jump: jumpTo };
})();
