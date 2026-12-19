/* text-size-box.js: the text size box at the top of Settings > General (lazy group "textsize").

   Four levels: Small, Medium, Large, Extra large. The inline script in index.html applies the
   size (window.NaotaTextSize) before the first paint; this box only shows the choice and
   changes it. Desktop browsers ignore the scaling viewport tag and have their own zoom, so they
   get a hint about that instead of four buttons that would do nothing.

   window.NaotaTextSizeBox.render(box) draws into `box`; the pure markup builder is exported
   for node tests. */
(() => {
	'use strict';

	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ENTITIES[char]);

	const hint = (text) => `<p class="ts-hint">${escapeHtml(text)}</p>`;

	function levelButton(level, label, current) {
		const pressed = level === current;
		const classes = pressed ? 'seg-btn sel' : 'seg-btn';
		return (
			`<button type="button" class="${classes}" data-text-size="${level}" aria-pressed="${pressed}">` +
			`<span class="ts-a ts-a-${level}" aria-hidden="true">A</span>` +
			`<span class="seg-lb">${escapeHtml(label)}</span></button>`
		);
	}

	// Markup of the box. `sizes` is window.NaotaTextSize, `tr` the dictionary lookup, `onMac`
	// whether the desktop hint should name Cmd.
	function html(sizes, tr, onMac) {
		const current = sizes.get();
		// Keys stay spelled out in full (no concatenation) so test_i18n can find them.
		const labels = {
			s: tr('settings.textsize.s'),
			m: tr('settings.textsize.m'),
			l: tr('settings.textsize.l'),
			xl: tr('settings.textsize.xl'),
		};
		const title = escapeHtml(tr('settings.textsize.title'));
		const header =
			`<div class="ts-head"><b>${title}</b>` +
			`<small>${escapeHtml(tr('settings.textsize.sub'))}</small></div>`;
		if (!sizes.touch()) {
			const key = onMac ? 'settings.textsize.desktop_mac' : 'settings.textsize.desktop';
			return header + hint(tr(key));
		}
		const buttons = sizes.levels.map((level) => levelButton(level, labels[level], current));
		// On a small phone the cap in index.html can make two levels the same real size; say so
		// rather than leave a button that looks dead.
		const sameAsLarge = sizes.scale('xl') === sizes.scale('l');
		const note = sameAsLarge ? hint(tr('settings.textsize.capped')) : '';
		return (
			header +
			`<div class="seg ts-seg" role="group" aria-label="${title}">${buttons.join('')}</div>` +
			note
		);
	}

	if (typeof module !== 'undefined' && module.exports) module.exports = { html };
	if (typeof document === 'undefined') return;

	function render(box) {
		const sizes = window.NaotaTextSize;
		if (!box || !sizes) return;
		box.innerHTML = html(sizes, window.t, /Mac/.test(navigator.platform || ''));
		for (const button of box.querySelectorAll('[data-text-size]')) {
			// The change event below redraws the box.
			button.onclick = () => sizes.set(button.getAttribute('data-text-size'));
		}
	}

	// Registered once per visit; render skips quietly when the box is not on the page.
	const redraw = () => render(document.getElementById('vpTextSizeBox'));
	window.addEventListener('naota-text-size-change', redraw);
	// A late dictionary or a language switch: draw the labels again.
	window.addEventListener('naota:i18n', redraw);

	window.NaotaTextSizeBox = { render };
})();
