// star-nudge.js: asks the user to give Naota a star on GitHub.
//
// The server decides WHETHER to ask (server/star_nudge.py holds the usage threshold, the wait
// between asks and one shared state for every device). This file does three things:
//
// 1. Tells the server about a happy moment, at a time the user's hands are free:
//    - heart: a reply just got a heart or a like (chat-reactions.js fires `naota:react-positive`).
//      The first heart is when people say yes most easily.
//    - work: background work just returned a result, or a multi-step Naota turn just finished
//      (app.js calls NaotaStar.moment('work')).
//    - load: the app opened (the server checks for a new milestone or a fresh update).
//    - manual: the user pressed a star button, bottom left or on the Updates page.
// 2. Draws the card for people who do NOT know what GitHub is: a mascot, a warm invitation, the
//    real star count with the next milestone, and a sketch showing exactly where the Star button
//    is (desktop and phone versions).
// 3. Records the choice: Gave a star / Later / Don't ask again / closed (X).
//
// It never pops up while the user is typing or the tab is hidden: it waits until they are free,
// and gives up after a while (the next happy moment will come).
(() => {
	'use strict';

	// How long after each kind of moment to wait before asking the server.
	const DELAYS = { heart: 1200, work: 8000, load: 15000, manual: 0 };
	// When the server says "not now", the same reason is not asked again for 30 minutes.
	const ASK_PAUSE_MS = 30 * 60 * 1000;
	const BUSY_RETRY_MS = 15000;
	const BUSY_MAX_TRIES = 20;
	const THANKS_CLOSE_MS = 6000;
	const LEAVE_MS = 260;
	const REPO_URL = 'https://github.com/vuongtex/naota';
	const lastNo = {};
	let card = null; // the open card
	let waiting = null; // the timer of a moment waiting to show

	const t = (key, vars) => (window.t ? window.t(key, vars) : key);
	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
	// Dictionary text made safe: escape the HTML first, then turn **bold** into <b>. The
	// dictionary holds no HTML tags (tests/js/test_i18n.mjs), so emphasis is written with two
	// asterisks on each side.
	const rich = (key, vars) => esc(t(key, vars)).replace(/\*\*(.+?)\*\*/g, '<b>$1</b>');
	const pretty = (n) => {
		try {
			return Number(n).toLocaleString(document.documentElement.lang || 'vi');
		} catch (err) {
			return String(n);
		}
	};
	const icon = (name) => (window.ic ? window.ic(name) : '');
	const isPhone = () => {
		try {
			return window.matchMedia('(max-width: 700px)').matches;
		} catch (err) {
			return false;
		}
	};
	// A hand-drawn mouse pointer: the app's Lucide set has no pointer icon, and emoji are banned in
	// the interface (tests/python/test_icons.py) because they ignore the light and dark themes.
	const POINTER =
		'<svg class="sn-gh-tro" viewBox="0 0 24 24" aria-hidden="true">' +
		'<path d="M5 3l14 7.5-6.2 1.7L9.6 18z"/></svg>';

	const post = (url, body) =>
		fetch(url, {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body || {}),
		})
			.then((res) => res.json())
			.catch(() => null);
	const sendAction = (action) => post('/star-nudge/action', { action });

	// The user is busy: halfway through typing in the chat box (or any input), or not looking at
	// this tab.
	const isBusy = () => {
		if (document.hidden) return true;
		const focus = document.activeElement;
		const typing =
			!!focus &&
			(focus.tagName === 'TEXTAREA' || focus.tagName === 'INPUT' || focus.isContentEditable);
		return typing && !!String(focus.value || focus.textContent || '').trim();
	};

	// The mascot: NAOTA's yellow rounded square, the same shape as the logo (dashboard/logo.svg)
	// and the pet.js mascot. Since 1.60.0 it replaces the star of the source's old logo. Only the
	// face changes per screen:
	//   happy: smiling ^^ eyes (the invitation);
	//   hope: tall round eyes like the live mascot, looking up and waiting ("done yet?");
	//   love: heart eyes (the thank-you screen).
	// When the square changes shape in pet.js (SHAPES.square), change it here too.
	const MASCOT_PATH =
		'M111 85 H209 Q235 85 235 111 V209 Q235 235 209 235 H111 Q85 235 85 209 V111 Q85 85 111 85 Z';
	const heartAt = (x, y) =>
		`<path class="sn-tim" transform="translate(${x} ${y}) scale(1.25)" ` +
		'd="M0 9C-3-1-15-1-13 -7C-11.5-12-4-12 0-5C4-12 11.5-12 13-7C15-1 3-1 0 9Z"/>';
	const FACES = {
		love: () => heartAt(134.5, 163) + heartAt(185.2, 163),
		hope: () =>
			'<g class="sn-mat"><ellipse cx="141" cy="152" rx="7.2" ry="15"/>' +
			'<ellipse cx="179" cy="152" rx="7.2" ry="15"/></g>',
		happy: () =>
			'<path class="sn-cuoi" ' +
			'd="M119.5 168.7 Q134.5 147.1 149.6 168.7 M170.2 168.7 Q185.2 147.1 200.1 168.7"/>',
	};
	const SPARKLES =
		'<g class="sn-lap"><path d="M60 70l5 12 12 5-12 5-5 12-5-12-12-5 12-5z"/>' +
		'<path d="M262 56l4 9 9 4-9 4-4 9-4-9-9-4 9-4z"/>' +
		'<path d="M268 214l3.5 8 8 3.5-8 3.5-3.5 8-3.5-8-8-3.5 8-3.5z"/></g>';
	const mascot = (face) =>
		'<svg class="sn-sao" viewBox="36 30 248 248" aria-hidden="true">' +
		SPARKLES +
		'<g class="sn-than">' +
		`<path class="sn-vien" d="${MASCOT_PATH}" ` +
		'transform="translate(160 160) scale(1.12) translate(-160 -160)"/>' +
		`<path class="sn-hinh" d="${MASCOT_PATH}"/>` +
		(FACES[face] || FACES.happy)() +
		'</g></svg>';

	// The sketch: exactly where the Star button sits on the GitHub page.
	const githubSketch = (stars) => {
		const phone = isPhone();
		const count = stars != null ? `<span class="sn-gh-so">${esc(pretty(stars))}</span>` : '';
		const tap = phone ? '<span class="sn-gh-cham" aria-hidden="true"></span>' : POINTER;
		const star = `<span class="sn-gh-star">${icon('star')} Star${count}${tap}</span>`;
		const fork = `<span class="sn-gh-nut">${icon('git-branch')} Fork</span>`;
		const owner = '<span class="sn-gh-ava"></span>vuongtex / <b>naota</b>';
		if (phone) {
			return (
				'<div class="sn-gh sn-gh-dt" aria-hidden="true">' +
				`<div class="sn-gh-ten">${owner}</div>` +
				'<div class="sn-gh-mota">NAOTA</div>' +
				`<div class="sn-gh-hang">${star}${fork}</div></div>`
			);
		}
		const watch = `<span class="sn-gh-nut">${icon('eye')} Watch</span>`;
		return (
			'<div class="sn-gh" aria-hidden="true">' +
			`<div class="sn-gh-ten">${owner} <span class="sn-gh-pub">Public</span></div>` +
			`<div class="sn-gh-hang">${watch}${fork}${star}</div></div>`
		);
	};

	// Keys are written WHOLE (never glued together) so the i18n checker can read every key in use.
	const GREETINGS = {
		heart: 'star.hi_heart',
		work: 'star.hi_work',
		update: 'star.hi_update',
		manual: 'star.hi_manual',
	};
	const ANNIVERSARIES = {
		30: 'star.d30',
		100: 'star.d100',
		365: 'star.d365',
		730: 'star.d730',
		1095: 'star.d1095',
	};
	const greeting = (offer) => {
		if (offer.kind === 'milestone') return t('star.hi_milestone', { n: pretty(offer.n) });
		if (offer.kind === 'anniversary') {
			return t('star.hi_anniv', { thoi: t(ANNIVERSARIES[offer.n] || 'star.d30') });
		}
		return t(GREETINGS[offer.kind] || 'star.hi_manual');
	};

	// The size of the step that leads up to a milestone.
	const stepBefore = (milestone) => {
		if (milestone <= 1000) return 100;
		if (milestone <= 5000) return 500;
		return milestone <= 20000 ? 1000 : 5000;
	};

	// The real star count, how many are left to the next milestone and a progress bar.
	const countBlock = (count) => {
		if (!count || typeof count.stars !== 'number') return '';
		const goal = count.milestone;
		const from = goal - stepBefore(goal);
		const share = Math.round(((count.stars - from) / (goal - from)) * 100);
		const pct = Math.max(4, Math.min(100, share));
		const strong = (n) => '**' + pretty(n) + '**';
		const words = rich('star.count', {
			n: strong(count.stars),
			con: strong(count.remaining),
			moc: strong(count.milestone),
		});
		return (
			`<div class="sn-so"><div class="sn-so-chu">${words}</div>` +
			'<div class="sn-thanh" role="progressbar" aria-valuemin="0" aria-valuemax="100" ' +
			`aria-valuenow="${pct}"><span style="width:${pct}%"></span></div></div>`
		);
	};

	const close = (action) => {
		if (!card) return;
		const leaving = card;
		card = null;
		if (action) sendAction(action);
		leaving.classList.add('sn-di');
		setTimeout(() => leaving.parentNode && leaving.parentNode.removeChild(leaving), LEAVE_MS);
	};

	const button = (cls, body) => `<button type="button" class="${cls}">${body}</button>`;
	const starButton = (cls, key) => button(cls, icon('star') + ' ' + esc(t(key)));
	const head = (face, inner) =>
		`<div class="sn-dau"><div class="sn-lv">${mascot(face)}</div><div>${inner}</div></div>`;
	const para = (body, extra) => `<p class="sn-p${extra || ''}">${body}</p>`;

	// Screen 1: the invitation.
	const invitePage = (offer) => {
		const phone = isPhone();
		const steps = ['star.step1', phone ? 'star.step2_dt' : 'star.step2', 'star.step3'].map(
			(key) => `<li>${rich(key)}</li>`,
		);
		return (
			'<div class="sn-trang sn-moi">' +
			head(
				'happy',
				`<div class="sn-chao">${esc(greeting(offer))}</div>` +
					`<h3 class="sn-tieude" id="snTitle">${esc(t('star.title'))}</h3>`,
			) +
			para(rich('star.body1')) +
			para(rich('star.body2')) +
			countBlock(offer.count) +
			starButton('sn-go', 'star.go') +
			`<details class="sn-cach"${phone ? '' : ' open'}><summary>${esc(t('star.how'))}</summary>` +
			githubSketch(offer.count && offer.count.stars) +
			`<ol class="sn-buoc">${steps.join('')}</ol></details>` +
			`<p class="sn-cuoi">${esc(t('star.thanks_line'))}</p>` +
			'<div class="sn-chan">' +
			button('sn-sau', esc(t('star.later'))) +
			button('sn-thoi', esc(t('star.never'))) +
			'</div></div>'
		);
	};

	// Screen 2: GitHub is open in another tab; did it work?
	const waitPage = () =>
		'<div class="sn-trang sn-cho" hidden>' +
		head('hope', `<h3 class="sn-tieude">${esc(t('star.wait_title'))}</h3>`) +
		para(rich('star.wait_body')) +
		starButton('sn-xong', 'star.done') +
		'<div class="sn-chan">' +
		button('sn-molai', esc(t('star.reopen'))) +
		button('sn-sau', esc(t('star.later'))) +
		'</div></div>';

	// Screen 3: thank you, with a little burst of stars.
	const thanksPage = () =>
		'<div class="sn-trang sn-cam" hidden>' +
		`<div class="sn-phao" aria-hidden="true">${`<i>${icon('star')}</i>`.repeat(12)}</div>` +
		`<div class="sn-lv sn-lv-to">${mascot('love')}</div>` +
		`<h3 class="sn-tieude sn-giua">${esc(t('star.thanks_title'))}</h3>` +
		para(esc(t('star.thanks_body')), ' sn-giua') +
		'</div>';

	const openRepo = (offer) => {
		try {
			window.open(offer.url || REPO_URL, '_blank', 'noopener');
		} catch (err) {
			// A blocked pop-up still moves on to the next screen.
		}
	};

	const showCard = (offer) => {
		if (card) return;
		const box = document.createElement('div');
		box.className = 'sn-wrap';
		box.setAttribute('role', 'dialog');
		box.setAttribute('aria-labelledby', 'snTitle');
		box.innerHTML =
			'<div class="sn-the">' +
			`<button type="button" class="sn-x" aria-label="${esc(t('star.close'))}">${icon('x')}</button>` +
			invitePage(offer) +
			waitPage() +
			thanksPage() +
			'</div>';
		document.body.appendChild(box);
		card = box;
		const part = (sel) => box.querySelector(sel);
		const swap = (from, to) => {
			part(from).hidden = true;
			part(to).hidden = false;
		};

		part('.sn-go').onclick = () => {
			openRepo(offer);
			sendAction('opened');
			swap('.sn-moi', '.sn-cho');
		};
		part('.sn-molai').onclick = () => openRepo(offer);
		part('.sn-xong').onclick = () => {
			sendAction('done');
			swap('.sn-cho', '.sn-cam');
			box.classList.add('sn-vui');
			const shown = card;
			setTimeout(() => card === shown && close(null), THANKS_CLOSE_MS);
		};
		box.querySelectorAll('.sn-sau').forEach((later) => {
			later.onclick = () => close('later');
		});
		part('.sn-thoi').onclick = () => close('never');
		part('.sn-x').onclick = () => {
			// Closing on the thank-you screen means the job is done. On the other two it means "not
			// now", and the server asks again in 3 days; a card the user opened by hand just closes.
			const thanked = !part('.sn-cam').hidden;
			close(thanked || offer.kind === 'manual' ? null : 'dismiss');
		};
		requestAnimationFrame(() => box.classList.add('sn-hien'));
	};

	const ask = (reason) =>
		post('/star-nudge/check', { reason }).then((offer) => {
			if (offer && offer.ok && offer.show) showCard(offer);
			else lastNo[reason] = Date.now();
		});

	// A happy moment just came. Give the user a beat to finish reading, then ask the server.
	const moment = (reason) => {
		if (!Object.prototype.hasOwnProperty.call(DELAYS, reason) || card) return;
		if (reason === 'manual') {
			clearTimeout(waiting);
			return ask('manual');
		}
		if (lastNo[reason] && Date.now() - lastNo[reason] < ASK_PAUSE_MS) return;
		// One moment is already waiting to show.
		if (waiting) return;
		let tries = 0;
		const attempt = () => {
			waiting = null;
			if (card) return;
			if (!isBusy()) return ask(reason);
			// Still busy: look again shortly. After about 5 minutes give up and wait for the next
			// happy moment.
			tries += 1;
			if (tries <= BUSY_MAX_TRIES) waiting = setTimeout(attempt, BUSY_RETRY_MS);
		};
		waiting = setTimeout(attempt, DELAYS[reason]);
	};

	window.addEventListener('naota:react-positive', () => moment('heart'));
	document.addEventListener('keydown', (event) => {
		const closer = card && card.querySelector('.sn-x');
		if (event.key === 'Escape' && closer) closer.click();
	});

	// The "Give a star" button always waits at the foot of the left rail, so anyone who wants to
	// give a star can find it. It is a row OF ITS OWN across the full width, under the version
	// number and the collapse button (squeezed into the version column, "Give a star" broke onto
	// two lines). The collapsed rail shows only the star.
	const paintRailButton = (btn) => {
		btn.innerHTML = icon('star') + `<span class="rf-star-chu">${esc(t('star.rail'))}</span>`;
		btn.title = t('star.go');
		btn.setAttribute('aria-label', t('star.go'));
	};
	const mountRailButton = () => {
		const foot = document.querySelector('.rail-foot');
		if (!foot || foot.querySelector('.rf-star')) return;
		const btn = document.createElement('button');
		btn.type = 'button';
		btn.className = 'rf-star';
		paintRailButton(btn);
		btn.onclick = () => moment('manual');
		foot.appendChild(btn);
	};
	const start = () => {
		mountRailButton();
		moment('load');
	};
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
	else start();
	window.addEventListener('naota:i18n', () => {
		const btn = document.querySelector('.rf-star');
		if (btn) paintRailButton(btn);
	});

	// The fixed "Support Naota" card on the Updates page (console.js wires up its button).
	const supportCard = () =>
		`<div class="sn-ho"><div class="sn-lv">${mascot('happy')}</div>` +
		`<div class="sn-ho-chu"><b>${esc(t('star.support_title'))}</b>` +
		`<span>${esc(t('star.support_body'))}</span></div>` +
		starButton('sn-go', 'star.go') +
		'</div>';

	window.NaotaStar = { moment, open: () => moment('manual'), theUngHo: supportCard };
})();
