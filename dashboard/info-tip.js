/* The "i" button that opens an explanation.
 *
 * An assistant's Settings tab carries a lot of reading, so the explanations are hidden behind a small (i) button
 * and opened only when wanted. Each section keeps in view what must be seen or clicked (status, figures, choices);
 * the explanation sits in a hidden `.info-body` block right below the title, and the `.info-i` button beside the
 * title opens or closes it.
 *
 * In a module that draws HTML:
 *   the title:  '<div class="...">Section name' + NaotaInfo.btn(label) + '</div>'
 *   right after (a following sibling, possibly a few elements later): NaotaInfo.body(escapedHtml)
 * The button looks for the FIRST `.info-body` after its own element (or after the nearest parent that has one). That
 * block always stays hidden: a click opens a popup next to the button (a sheet from the bottom on a phone) holding
 * exactly the block's content, see the end of this file. A module running without this file (Node tests) draws the
 * explanation open by itself, so no text is lost.
 *
 * The rule covers the whole dashboard (explanations are folded behind the (i) button rather than laid out in the open);
 * it is written in docs/quy-uoc-dev.md and enforced by tests/python/test_info_tip_rule.py.
 *   NaotaInfo.pair(html, label)  the button with its hidden block next to it, for a spot with no title to sit beside.
 * In static HTML: <button type="button" class="info-i" aria-expanded="false" data-i18n-aria="info.more" data-i18n-title="info.more"><i data-ic="info"></i></button>
 * followed (as a sibling, or as a sibling of a parent up to three levels up) by <div class="info-body" hidden>...</div>. */
(function () {
	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	var LEVELS_UP = 3;
	var MARGIN = 8;

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}
	function glyph(name, fallback) {
		return typeof window.ic === 'function' ? window.ic(name) : fallback;
	}
	function btn(label) {
		var safe = esc(label);
		return (
			'<button type="button" class="info-i" aria-expanded="false" aria-label="' +
			safe +
			'" title="' +
			safe +
			'">' +
			glyph('info', 'i') +
			'</button>'
		);
	}
	function body(html) {
		return '<div class="info-body" hidden>' + html + '</div>';
	}
	// On its own a bare round icon looks like decoration, so the pair's button also carries its label ("Xem giải thích").
	function pair(html, label) {
		var button = btn(label)
			.replace('class="info-i"', 'class="info-i with-text"')
			.replace('</button>', '<span>' + esc(label) + '</span></button>');
		return '<span class="info-pair">' + button + '</span>' + body(html);
	}

	function isBlock(node) {
		return !!(node.classList && node.classList.contains('info-body'));
	}
	function blockAfter(node) {
		for (var next = node.nextElementSibling; next; next = next.nextElementSibling) {
			if (isBlock(next)) return next;
		}
		return null;
	}
	// The button may sit inside a child of the title (the section name span in a title row), so climb up to three
	// levels, and at each one look for the first explanation block that follows.
	function blockFor(button) {
		var found = blockAfter(button);
		var parent = button.parentElement;
		for (var level = 0; !found && parent && level < LEVELS_UP; level++) {
			found = blockAfter(parent);
			parent = parent.parentElement;
		}
		return found;
	}

	// A click on an (i) shows a popup, never a tooltip underneath.
	// The explanation opens in ONE popup beside the button (a bottom sheet on a phone) rather than unfolding in the page
	// and pushing everything down. The `.info-body` stays hidden in the page and only feeds the popup, so modules keep
	// writing btn() + body() as before. The popup closes with its x, with Escape (focus returns to the button), with a
	// click outside, or when the button leaves the page (a redraw).
	var popup = null;
	var backdrop = null;
	var owner = null;

	function isPhone() {
		try {
			return window.matchMedia('(max-width: 600px)').matches;
		} catch (e) {
			return false;
		}
	}

	function place() {
		if (!popup || !owner) return;
		if (!document.body.contains(owner)) {
			close(false);
			return;
		}
		if (isPhone()) {
			popup.classList.add('sheet');
			popup.style.left = popup.style.top = '';
			return;
		}
		popup.classList.remove('sheet');
		var anchor = owner.getBoundingClientRect();
		var width = popup.offsetWidth;
		var height = popup.offsetHeight;
		var centred = anchor.left + anchor.width / 2 - width / 2;
		var left = Math.min(Math.max(MARGIN, centred), window.innerWidth - width - MARGIN);
		var below = anchor.bottom + MARGIN;
		var fitsBelow = below + height <= window.innerHeight - MARGIN;
		var top = fitsBelow ? below : Math.max(MARGIN, anchor.top - MARGIN - height);
		popup.style.left = Math.round(left) + 'px';
		popup.style.top = Math.round(top) + 'px';
	}

	function close(refocus) {
		if (!popup) return;
		var button = owner;
		popup.remove();
		if (backdrop) backdrop.remove();
		popup = backdrop = owner = null;
		if (!button) return;
		button.setAttribute('aria-expanded', 'false');
		button.classList.remove('on');
		if (refocus && document.body.contains(button)) button.focus();
	}

	function closeAndRefocus() {
		close(true);
	}

	function open(button, block) {
		close(false);
		owner = button;
		backdrop = document.createElement('div');
		backdrop.className = 'info-pop-bg';
		backdrop.addEventListener('click', closeAndRefocus);
		popup = document.createElement('div');
		popup.className = 'info-pop';
		popup.setAttribute('role', 'dialog');
		popup.setAttribute('aria-label', button.getAttribute('aria-label') || '');
		popup.tabIndex = -1;
		var closeLabel = esc(window.t ? window.t('common.close') : 'Close');
		popup.innerHTML =
			'<button type="button" class="info-pop-x" aria-label="' +
			closeLabel +
			'">' +
			glyph('x', 'x') +
			'</button><div class="info-pop-c">' +
			block.innerHTML +
			'</div>';
		popup.querySelector('.info-pop-x').addEventListener('click', closeAndRefocus);
		document.body.appendChild(backdrop);
		document.body.appendChild(popup);
		button.setAttribute('aria-expanded', 'true');
		button.classList.add('on');
		place();
		try {
			popup.focus({ preventScroll: true });
		} catch (e) {
			popup.focus();
		}
	}

	function nearest(target, selector) {
		return target && target.closest && target.closest(selector);
	}

	if (typeof document !== 'undefined') {
		document.addEventListener('click', function (ev) {
			var button = nearest(ev.target, 'button.info-i');
			if (!button) {
				// a click outside the popup closes it (phones have the backdrop; a computer has none)
				if (popup && !nearest(ev.target, '.info-pop')) close(false);
				return;
			}
			var block = blockFor(button);
			if (!block) return;
			ev.preventDefault();
			ev.stopPropagation();
			if (popup && owner === button) close(false);
			else open(button, block);
		});
		document.addEventListener(
			'keydown',
			function (ev) {
				if (ev.key !== 'Escape' || !popup) return;
				ev.stopPropagation();
				close(true);
			},
			true,
		);
		window.addEventListener('resize', place);
		// any scroll (the page or a panel in it) moves the button: follow it, or close once it is gone
		document.addEventListener('scroll', place, true);
	}
	window.NaotaInfo = { btn: btn, body: body, pair: pair, close: close };
})();
