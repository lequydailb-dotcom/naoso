/* chat-viec.js
   Background-work cards inside the Naota chat.

   Before this file, a background result came back as a flat text bubble: a hard-coded emoji in
   front, an unclickable "see the Tasks page" sentence at the end, and a voice hand-off was a single
   faint italic line that a reload erased. The owner found it ugly.

   The server now prefixes such messages with a hidden block, shaped like NAOTA_ASK:
       <!-- NAOTA_VIEC: {"kind":"task","status":"done","title":"...","id":"..."} -->
   This file pulls the block out and renders:
     - a RESULT card: a head line with a status icon, a label ("finished", "blocked"...), the job
       name and a button to its page, followed by the usual markdown body;
     - a HANDED-OFF line (status "giao"): one compact row under the voice confirmation.
   The block is part of the saved text, so reloads, reopened chats and localStorage all redraw it.

   Reminders and loops that ran cleanly fold into a single strip (icon, name, run time, toggle),
   since a few schedules a day made the chat grow fast. Failed, blocked, asking and unverified
   cards stay open because those need the owner's eyes.

   `tach` is pure and covered by Node tests. No em dash anywhere in this file. */
(function () {
	'use strict';

	const BLOCK_PATTERN = /<!--\s*NAOTA_VIEC:\s*([\s\S]*?)\s*-->\s*/;

	const translate = (key, vars) => {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			const template = String(require('./i18n/vi.json')[key] || key);
			return template.replace(/\{(\w+)\}/g, (whole, name) =>
				vars && vars[name] != null ? String(vars[name]) : whole,
			);
		} catch (err) {
			return key;
		}
	};

	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	const escapeHtml = (value) => {
		const text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
	};

	// Icon and label key per status. Exported as TRANG_THAI, so the {ic, nhan} shape stays.
	const STATUS_INFO = {
		done: { ic: 'circle-check', nhan: 'viec.st_done' },
		review: { ic: 'clipboard-check', nhan: 'viec.st_review' },
		// Hourglass rather than a warning: a paused job is for Naota to resume, not for the owner.
		blocked: { ic: 'hourglass', nhan: 'viec.st_blocked' },
		hoi: { ic: 'circle-help', nhan: 'viec.st_hoi' },
		// The acceptance check rejected a finished job; the owner decides on the Tasks page.
		kiem: { ic: 'circle-alert', nhan: 'viec.st_kiem' },
		failed: { ic: 'circle-x', nhan: 'viec.st_failed' },
		timeout: { ic: 'hourglass', nhan: 'viec.st_timeout' },
		cancelled: { ic: 'circle-stop', nhan: 'viec.st_cancelled' },
		giao: { ic: 'loader', nhan: 'viec.st_giao' },
	};

	const statusOf = (card) => STATUS_INFO[card.status] || STATUS_INFO.done;

	/* Split the NAOTA_VIEC block off a message. `clean` never contains the block, even when its
	   JSON is broken: a broken block must not appear on screen or be read aloud. */
	const tach = (text) => {
		const source = text == null ? '' : String(text);
		const found = source.match(BLOCK_PATTERN);
		if (!found) return { clean: source, viec: null };

		const before = source.slice(0, found.index);
		const after = source.slice(found.index + found[0].length);
		const clean = (before + after).trim();
		let data = null;
		try {
			data = JSON.parse(found[1]);
		} catch (err) {
			data = null;
		}
		if (!data || typeof data !== 'object') return { clean, viec: null };

		const status = String(data.status || 'done');
		const card = {
			kind: String(data.kind || 'task'),
			status: STATUS_INFO[status] ? status : 'done',
			title: String(data.title || '').slice(0, 200),
			id: String(data.id || ''),
		};
		if (data.acceptance_check) {
			const check = String(data.acceptance_check).slice(0, 40);
			if (check) card.acceptance_check = check;
		}
		const ranAt = Number(data.at);
		if (ranAt > 0) card.at = ranAt;
		return { clean, viec: card };
	};

	const iconHtml = (name, cls) => {
		if (typeof ic !== 'function') return '';
		return ic(name, cls ? { cls } : undefined);
	};

	// Which page a card links to. Loops, reminders, incidents and page watches live on the
	// Recurring work page; webhooks have their own page; tracked shell jobs have no page at all.
	const pageFor = (kind) => {
		if (kind === 'job') return '';
		if (kind === 'webhook') return 'webhooks';
		const recurring = ['loop', 'reminder', 'incident', 'watch'];
		return recurring.includes(kind) ? 'selfimprove' : 'kanban';
	};

	const openPage = (page) => {
		try {
			window.Alpine.store('nav').go(page);
		} catch (err) {
			location.hash = '#p=' + page;
		}
	};

	const isUnverified = (card) => {
		if (!card || card.acceptance_check !== 'unverified') return false;
		return card.status === 'done' || card.status === 'review';
	};

	// A kind-specific label ("viec.loop_done") wins over the generic one for the status.
	const labelFor = (card) => {
		if (isUnverified(card)) return translate('viec.st_unverified');
		const specificKey = `viec.${card.kind}_${card.status}`;
		const specific = translate(specificKey);
		if (specific && specific !== specificKey) return specific;
		return translate(statusOf(card).nhan);
	};

	const iconNameFor = (card) => {
		if (isUnverified(card)) return 'triangle-alert';
		if (card.kind === 'reminder' && card.status === 'done') return 'alarm-clock';
		return statusOf(card).ic;
	};

	// Reminders and loops that finished cleanly collapse to their head strip.
	const folds = (viec) => {
		if (!viec || viec.status !== 'done') return false;
		if (viec.kind !== 'reminder' && viec.kind !== 'loop') return false;
		return !isUnverified(viec);
	};

	const pad2 = (num) => (num < 10 ? '0' : '') + num;

	// "15:00" for a run today, "15:00 01/12" for another day.
	const runTime = (at, nowMs) => {
		if (!at) return '';
		const ran = new Date(Number(at) * 1000);
		if (isNaN(ran.getTime())) return '';
		const now = new Date(nowMs != null ? nowMs : Date.now());
		const clock = pad2(ran.getHours()) + ':' + pad2(ran.getMinutes());
		const sameDay =
			ran.getFullYear() === now.getFullYear() &&
			ran.getMonth() === now.getMonth() &&
			ran.getDate() === now.getDate();
		if (sameDay) return clock;
		return `${clock} ${pad2(ran.getDate())}/${pad2(ran.getMonth() + 1)}`;
	};

	// Icon-only button to the card's page; the page name goes in the tooltip and aria-label.
	const pageButton = (page) => {
		if (!page) return '';
		const isKanban = page === 'kanban';
		const title = escapeHtml(translate(isKanban ? 'viec.mo_trang' : 'viec.mo_dinh_ky'));
		const glyph = iconHtml(isKanban ? 'square-kanban' : 'calendar');
		return `<button type="button" class="viec-mo" data-trang="${page}" title="${title}" aria-label="${title}">${glyph}</button>`;
	};

	/* Head of a folding card, styled like the background strip in the top bar: kind icon, schedule
	   name, run time and a caret. The strip toggles the result open; the page button beside it is
	   only visible while the card is open. */
	const stripHead = (card, nowMs) => {
		const when = runTime(card.at, nowMs);
		const isLoop = card.kind === 'loop';
		const label = isLoop ? translate('viec.loop_short') : labelFor(card);
		const name = card.title || label;
		const spoken = label + ': ' + name + (when ? ', ' + when : '');
		const meta = when ? `<span class="viec-pill-meta">${escapeHtml(when)}</span>` : '';
		const pill = [
			`<button type="button" class="viec-pill" aria-expanded="false" title="${escapeHtml(label + ': ' + name)}" aria-label="${escapeHtml(spoken)}">`,
			`<span class="viec-kico" aria-hidden="true">${iconHtml(isLoop ? 'repeat' : 'alarm-clock')}</span>`,
			`<span class="viec-pill-txt">${escapeHtml(name)}</span>`,
			meta,
			'<span class="viec-caret" aria-hidden="true"></span></button>',
		].join('');
		return `<div class="viec-head viec-strip">${pill}${pageButton(pageFor(card.kind))}</div>`;
	};

	/* Head line of a result card, as escaped HTML. */
	const dauThe = (viec, nowMs) => {
		if (folds(viec)) {
			return stripHead(viec, nowMs);
		}
		const title = viec.title;
		const titleHtml = title
			? `<span class="viec-ten" title="${escapeHtml(title)}">${escapeHtml(title)}</span>`
			: '';
		return (
			'<div class="viec-head">' +
			`<span class="viec-ico">${iconHtml(iconNameFor(viec))}</span>` +
			`<span class="viec-nhan">${escapeHtml(labelFor(viec))}</span>` +
			titleHtml +
			pageButton(pageFor(viec.kind)) +
			'</div>'
		);
	};

	/* Compact "handed off to the background" row under the voice confirmation. */
	const dongGiao = (viec) => {
		const titleHtml = viec.title ? `<span class="viec-ten">${escapeHtml(viec.title)}</span>` : '';
		const label = escapeHtml(translate('viec.da_giao'));
		return `<div class="viec-giao">${iconHtml('list-todo')}<span>${label}</span>${titleHtml}</div>`;
	};

	/* Answer box under an "asking" card: the reply lets the job continue without leaving the chat. */
	const oTraLoi = (viec) => {
		const placeholder = escapeHtml(translate('viec.hoi_ph'));
		const sendLabel = escapeHtml(translate('viec.hoi_gui'));
		return (
			`<div class="viec-tl" data-id="${escapeHtml(viec.id)}">` +
			`<textarea class="viec-tl-o" rows="2" placeholder="${placeholder}"></textarea>` +
			`<button type="button" class="viec-tl-gui">${iconHtml('send')}<span>${sendLabel}</span></button>` +
			'<div class="viec-tl-bao" hidden></div></div>'
		);
	};

	const wireAnswerBox = (msgEl) => {
		const box = msgEl.querySelector && msgEl.querySelector('.viec-tl');
		if (!(box && box.addEventListener)) return;
		const input = box.querySelector('.viec-tl-o');
		const sendBtn = box.querySelector('.viec-tl-gui');
		const errorLine = box.querySelector('.viec-tl-bao');

		const showError = (message) => {
			sendBtn.disabled = false;
			errorLine.hidden = false;
			errorLine.textContent = message;
		};

		sendBtn.addEventListener('click', () => {
			const answer = String(input.value || '').trim();
			if (!answer) {
				input.focus();
				return;
			}
			sendBtn.disabled = true;
			const form = new FormData();
			form.append('id', box.getAttribute('data-id'));
			form.append('answer', answer);
			fetch('/kanban/task/answer', { method: 'POST', body: form })
				.then((res) => res.json())
				.then((reply) => {
					if (!reply || !reply.ok) {
						showError((reply && reply.error) || translate('viec.hoi_loi'));
						return;
					}
					const done = escapeHtml(translate('viec.hoi_da_gui'));
					box.innerHTML = `<div class="viec-tl-xong">${iconHtml('circle-check')}<span>${done}</span></div>`;
				})
				.catch(() => showError(translate('viec.hoi_loi')));
		});
	};

	const renderHandoff = (msgEl, card) => {
		const previous = msgEl.querySelector && msgEl.querySelector('.viec-giao');
		if (previous && previous.parentNode) previous.parentNode.removeChild(previous);
		const bubble = msgEl.querySelector('.bubble');
		if (bubble && bubble.insertAdjacentHTML) bubble.insertAdjacentHTML('afterend', dongGiao(card));
		return msgEl;
	};

	// Move everything after the head into one .viec-than block so even bare text folds away.
	const wrapBody = (bubble) => {
		try {
			const head = bubble && bubble.querySelector && bubble.querySelector('.viec-head');
			const canBuild = typeof document !== 'undefined' && document.createElement;
			if (!head || !head.nextSibling || !canBuild) return;
			const body = document.createElement('div');
			body.className = 'viec-than';
			for (let next = head.nextSibling; next; next = head.nextSibling) body.appendChild(next);
			bubble.appendChild(body);
		} catch (err) {
			// the simplified DOM used by the Node tests
		}
	};

	const makeFoldable = (msgEl, bubble) => {
		wrapBody(bubble);
		msgEl.classList.add('viec-gon');
		const pill = msgEl.querySelector('.viec-pill');
		if (!pill || !pill.addEventListener) return;
		pill.addEventListener('click', () => {
			// Folded right now means this click opens it.
			const opening = msgEl.classList.contains('viec-gon');
			if (opening) msgEl.classList.remove('viec-gon');
			else msgEl.classList.add('viec-gon');
			pill.setAttribute('aria-expanded', opening ? 'true' : 'false');
		});
	};

	/* Decorate an already rendered .msg-naota bubble according to its card. */
	const ve = (msgEl, viec) => {
		if (!viec || !msgEl) return msgEl;
		if (viec.status === 'giao') return renderHandoff(msgEl, viec);

		const classes = msgEl.classList;
		['msg-viec', 'viec-' + viec.status, 'viec-k-' + viec.kind].forEach((cls) => classes.add(cls));
		if (isUnverified(viec)) classes.add('viec-unverified');

		const bubble = msgEl.querySelector('.bubble');
		const canInsert = Boolean(bubble && bubble.insertAdjacentHTML);
		if (canInsert) bubble.insertAdjacentHTML('afterbegin', dauThe(viec));
		if (canInsert && viec.status === 'hoi' && viec.id) {
			bubble.insertAdjacentHTML('beforeend', oTraLoi(viec));
			wireAnswerBox(msgEl);
		}

		const pageBtn = msgEl.querySelector('.viec-mo');
		if (pageBtn && pageBtn.addEventListener) {
			const page = pageFor(viec.kind);
			pageBtn.addEventListener('click', () => openPage(page));
		}
		if (folds(viec)) makeFoldable(msgEl, bubble);
		return msgEl;
	};

	const api = {
		tach,
		ve,
		dauThe,
		dongGiao,
		oTraLoi,
		TRANG_THAI: STATUS_INFO,
		folds,
		runTime,
	};
	if (typeof window !== 'undefined') window.NaotaViec = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
