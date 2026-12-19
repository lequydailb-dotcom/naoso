/* chat-card.js - interactive cards drawn inside a Naota answer.

   Borrowed from OpenMausBot's chat widgets. An answer can carry hidden blocks
       <!-- NAOTA_CARD: {"type": "chart" | "stats" | "buttons", ...} -->
   which the chat draws where they stand:
     chart    {"title", "kind": "bar"|"line", "labels": [..], "series": [{"name", "data": [numbers]}]}
     stats    {"title", "items": [{"label", "value", "delta"}]}        one row of number tiles
     buttons  {"title", "buttons": [{"label", "reply"}]}               each sends `reply` (else its label) as your message
   markdownToHtml (chat-render.js) draws the blocks, so live answers, history and pushed messages
   look alike. Telegram and the other text channels get a plain-text form (server/channel_context.py).

   Everything in a card is model output: it is escaped, numbers are coerced, sizes are capped and
   anything that looks like a secret is masked before drawing. Pressing a button only sends a chat
   message; it grants nothing.

   `parse` and `html` are pure functions (tested under node). */
(() => {
	'use strict';

	const BLOCK = /<!--\s*NAOTA_CARD:\s*([\s\S]*?)\s*-->/g;
	const LIMITS = { points: 24, series: 3, tiles: 6, buttons: 4, text: 80 };
	const SECRET =
		/\b(?:(?:sk|gsk|rk|xai)[_-][A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{8,}|AIza[0-9A-Za-z_-]{20,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}|\d{8,}:[-A-Za-z0-9_]{30,})/g;
	const COLORS = ['var(--accent, #4f8cff)', 'var(--green, #34a853)', 'var(--warn-ink, #e0a030)'];
	const ROW_STYLE = 'display:flex;gap:8px;flex-wrap:wrap';

	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);

	// Plain one-line text: secrets masked, whitespace folded, cut with an ellipsis at `max`.
	const clean = (value, max) => {
		const flat = String(value == null ? '' : value)
			.replace(SECRET, '••••')
			.replace(/\s+/g, ' ')
			.trim();
		const cap = max || LIMITS.text;
		return flat.length > cap ? flat.slice(0, cap - 1) + '…' : flat;
	};

	const toNumber = (value) => {
		const parsed =
			typeof value === 'number'
				? value
				: parseFloat(String(value == null ? '' : value).replace(/[^\d.\-]/g, ''));
		return isFinite(parsed) ? parsed : 0;
	};

	const listOf = (value) => (Array.isArray(value) ? value : []);

	const readChart = (spec, title) => {
		const labels = listOf(spec.labels)
			.slice(0, LIMITS.points)
			.map((label) => clean(label, 24));
		const series = listOf(spec.series)
			.slice(0, LIMITS.series)
			.map((entry) => ({
				name: clean(entry && entry.name, 40),
				data: listOf(entry && entry.data)
					.slice(0, labels.length)
					.map(toNumber),
			}))
			.filter((entry) => entry.data.length);
		if (!labels.length || !series.length) return null;
		return { type: 'chart', title, kind: spec.kind === 'line' ? 'line' : 'bar', labels, series };
	};

	const readStats = (spec, title) => {
		const items = listOf(spec.items)
			.map((tile) => ({
				label: clean(tile && tile.label, 40),
				value: clean(tile && tile.value, 24),
				delta: clean(tile && tile.delta, 24),
			}))
			.filter((tile) => tile.label && tile.value)
			.slice(0, LIMITS.tiles);
		return items.length ? { type: 'stats', title, items } : null;
	};

	const readButtons = (spec, title) => {
		const buttons = listOf(spec.buttons)
			.map((button) => ({
				label: clean(button && button.label, 40),
				reply: clean((button && button.reply) || (button && button.label), 400),
			}))
			.filter((button) => button.label)
			.slice(0, LIMITS.buttons);
		return buttons.length ? { type: 'buttons', title, buttons } : null;
	};

	const READERS = { chart: readChart, stats: readStats, buttons: readButtons };

	const parse = (json) => {
		let spec;
		try {
			spec = JSON.parse(json);
		} catch (e) {
			return null;
		}
		if (!spec || typeof spec !== 'object') return null;
		const reader = Object.prototype.hasOwnProperty.call(READERS, spec.type)
			? READERS[spec.type]
			: null;
		return reader ? reader(spec, clean(spec.title, 100)) : null;
	};

	const chartSvg = (card) => {
		const width = 320;
		const height = 160;
		const pad = 24;
		const count = card.labels.length;
		const values = [].concat(...card.series.map((entry) => entry.data));
		const top = Math.max(...values, 0);
		const bottom = Math.min(...values, 0);
		const range = top - bottom || 1;
		const yOf = (value) => height - pad - ((value - bottom) / range) * (height - 2 * pad);
		const step = (width - 2 * pad) / count;
		const centre = (index) => (pad + index * step + step / 2).toFixed(1);
		let marks = '';
		if (card.kind === 'bar') {
			const barWidth = Math.max(2, step / (card.series.length + 1));
			card.series.forEach((entry, seriesIndex) => {
				entry.data.forEach((value, index) => {
					const left = pad + index * step + seriesIndex * barWidth + barWidth / 2;
					const upper = yOf(Math.max(value, 0));
					const lower = yOf(Math.min(value, 0));
					const tip = esc(entry.name + ' ' + card.labels[index] + ': ' + value);
					marks +=
						`<rect x="${left.toFixed(1)}" y="${upper.toFixed(1)}" width="${barWidth.toFixed(1)}" ` +
						`height="${Math.max(1, lower - upper).toFixed(1)}" fill="${COLORS[seriesIndex]}">` +
						`<title>${tip}</title></rect>`;
				});
			});
		} else {
			card.series.forEach((entry, seriesIndex) => {
				const points = entry.data
					.map((value, index) => centre(index) + ',' + yOf(value).toFixed(1))
					.join(' ');
				marks += `<polyline fill="none" stroke="${COLORS[seriesIndex]}" stroke-width="2" points="${points}"/>`;
			});
		}
		const zero = yOf(0).toFixed(1);
		const axis = `<line x1="${pad}" y1="${zero}" x2="${width - pad}" y2="${zero}" stroke="var(--hairline, #ccc)"/>`;
		const every = Math.ceil(count / 6);
		const ticks = card.labels
			.map((label, index) =>
				index % every
					? ''
					: `<text x="${centre(index)}" y="${height - 6}" font-size="10" text-anchor="middle" ` +
						`fill="currentColor">${esc(label)}</text>`,
			)
			.join('');
		return (
			`<svg viewBox="0 0 ${width} ${height}" role="img" aria-label="${esc(card.title || 'chart')}" ` +
			`style="width:100%;max-width:520px;height:auto">${axis}${marks}${ticks}</svg>`
		);
	};

	const legendOf = (card) => {
		if (card.series.length <= 1) return '';
		const keys = card.series
			.map(
				(entry, index) =>
					`<span><span style="display:inline-block;width:10px;height:10px;background:${COLORS[index]};` +
					`margin-right:4px"></span>${esc(entry.name)}</span>`,
			)
			.join('');
		return `<div style="font-size:12px;display:flex;gap:10px;flex-wrap:wrap">${keys}</div>`;
	};

	const tileOf = (tile) => {
		const falling = /^\s*-/.test(tile.delta);
		const deltaColor = falling ? 'var(--red, #d33)' : 'var(--green, #2a8)';
		const delta = tile.delta
			? `<div style="font-size:12px;color:${deltaColor}">${esc(tile.delta)}</div>`
			: '';
		return (
			'<div style="flex:1 1 120px;padding:8px 10px;border:1px solid var(--hairline);border-radius:8px">' +
			`<div style="font-size:12px;color:var(--text3)">${esc(tile.label)}</div>` +
			`<div style="font-size:18px;font-weight:600">${esc(tile.value)}</div>${delta}</div>`
		);
	};

	const buttonOf = (button) =>
		`<button type="button" class="s-btn-ghost nt-card-btn" data-reply="${esc(button.reply)}">` +
		`${esc(button.label)}</button>`;

	const html = (card) => {
		if (!card) return '';
		const heading = card.title
			? `<div class="nt-card-title" style="font-weight:600;margin-bottom:6px">${esc(card.title)}</div>`
			: '';
		let body = '';
		if (card.type === 'chart') body = chartSvg(card) + legendOf(card);
		else if (card.type === 'stats')
			body = `<div style="${ROW_STYLE}">${card.items.map(tileOf).join('')}</div>`;
		else if (card.type === 'buttons')
			body = `<div style="${ROW_STYLE}">${card.buttons.map(buttonOf).join('')}</div>`;
		return (
			'<div class="nt-card" style="margin:8px 0;padding:10px 12px;border:1px solid var(--hairline);' +
			`border-radius:10px">${heading}${body}</div>`
		);
	};

	/* Swap every NAOTA_CARD block in `raw` for put(html) (the chat-render.js placeholder), keeping
     the rest; a block that does not parse simply disappears. */
	const replaceIn = (raw, put) =>
		String(raw == null ? '' : raw).replace(BLOCK, (_whole, json) => {
			const card = parse(json);
			return card ? '\n' + put(html(card)) + '\n' : '';
		});

	/* Where a button press goes: the main chat (window.NaotaSend) unless a page with its own chat
     registered a root. onSend(root, fn) routes presses of buttons inside `root` to fn(text, button)
     (the Team chat answers inside the team) and returns a function that undoes the registration.
     The newest registration containing the button wins. */
	const senders = [];
	const onSend = (root, fn) => {
		const entry = { root, fn };
		senders.push(entry);
		return () => {
			const at = senders.indexOf(entry);
			if (at >= 0) senders.splice(at, 1);
		};
	};
	const senderFor = (button) => {
		for (let index = senders.length - 1; index >= 0; index -= 1) {
			const root = senders[index].root;
			if (root && root.contains && root.contains(button)) return senders[index].fn;
		}
		return null;
	};

	const onCardClick = (event) => {
		const button = event.target.closest ? event.target.closest('.nt-card-btn') : null;
		if (!button || button.disabled) return;
		event.preventDefault();
		// One answer per card: every button of the row is locked once one is pressed.
		for (const sibling of Array.from(button.parentNode.querySelectorAll('.nt-card-btn')))
			sibling.disabled = true;
		button.classList.add('nt-ask-picked');
		const reply = button.getAttribute('data-reply');
		const own = senderFor(button);
		if (own) own(reply, button);
		else if (typeof window.NaotaSend === 'function') window.NaotaSend(reply);
	};
	if (typeof document !== 'undefined') document.addEventListener('click', onCardClick);

	const API = { parse, html, replaceIn, onSend, senderFor };
	if (typeof window !== 'undefined') window.NaotaCard = API;
	if (typeof module !== 'undefined' && module.exports) module.exports = API;
})();
