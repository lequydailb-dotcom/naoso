/* The "daily self-run limit" part of an assistant's Pulse panel (T3 part L).

   Part P builds the panel from GET /agents/{slug}/pulse; this part's data is `view.parts.lessons`
   (registered server side with `register_view_part("lessons", ...)`). This file adds its renderer
   to the page registry `window.NaotaPulseParts` ({name, render}) under agent-pulse.js's contract:
   `render(view)` returns escaped HTML.

   Trimmed version: per-scope lesson lists, old MEMORY.md lessons, self-review changes and proposals
   confused people (revoke here, use everywhere there), so the screen now only shows today's
   self-started turns and the limit picker. Lessons are managed by chatting ("stop doing that"),
   which NAOTA handles with the `naota_memory` tool (op=lessons, lesson_revoke, lesson_add).

   The picker calls POST /agents/{slug}/budget. "Saved" and the redraw only happen AFTER the server
   answers 200; on an error the reason is shown and the old value restored. `partHtml`, `capHtml`,
   `budgetLine` and `actionRequest` are pure (no DOM, no network) so node can test them. */
(function () {
	'use strict';

	const CAP_CHOICES = [0, 2, 4, 6, 10, 20];
	const UNLIMITED = 'unlimited';
	const hasWindow = () => typeof window !== 'undefined';

	const tw = (key, vars) => {
		if (hasWindow() && window.t) return window.t(key, vars);
		try {
			const text = require('./i18n/vi.json')[key] || key;
			return String(text).replace(/\{(\w+)\}/g, (whole, name) =>
				vars && vars[name] != null ? String(vars[name]) : whole,
			);
		} catch (err) {
			return key;
		}
	};

	const ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ESCAPES[ch]);

	// The "i" button (info-tip.js) hides the explanation behind a button next to the title. Without
	// it (node tests) the explanation is drawn inline.
	const infoTip = () => (hasWindow() && window.NaotaInfo) || null;
	const infoBtn = () => (infoTip() ? infoTip().btn(tw('info.more')) : '');
	const infoBody = (html) =>
		infoTip() ? infoTip().body(html) : '<div class="info-body">' + html + '</div>';

	const budgetLine = (budget) => {
		const b = budget || {};
		const used = b.used || 0;
		if (b.cap == null) return tw('lessons.budget_unlimited', { used: used });
		const reserved = b.reserved == null ? 2 : b.reserved;
		return tw('lessons.budget_line', { used: used, cap: b.cap, reserved: reserved });
	};

	/** The lessons section of a pulse view, or null when there is none. */
	const sectionOf = (view) => ((view || {}).parts && view.parts.lessons) || null;

	/** The value the picker shows: the cap as text, or "unlimited". */
	const currentValue = (budget) => (budget.cap == null ? UNLIMITED : String(budget.cap));

	/** The <option> list: the usual caps plus an unusual saved one, sorted, then "unlimited". */
	const optionsHtml = (budget, unlimitedLabel) => {
		const current = currentValue(budget);
		const caps = CAP_CHOICES.slice();
		const saved = Number(budget.cap);
		if (budget.cap != null && !caps.includes(saved)) caps.push(saved);
		caps.sort((a, b) => a - b);
		const option = (value, label) =>
			'<option value="' +
			value +
			'"' +
			(String(value) === current ? ' selected' : '') +
			'>' +
			esc(label) +
			'</option>';
		return caps.map((n) => option(n, String(n))).join('') + option(UNLIMITED, unlimitedLabel);
	};

	/** The confirmation or error line the caller asked for, if any. */
	const statusHtml = (opts) => {
		if (opts.err) {
			const text = tw('lessons.error', { e: opts.err });
			return '<div class="pulse-line pulse-err" role="alert">' + esc(text) + '</div>';
		}
		if (opts.msg)
			return '<div class="pulse-line pulse-ok" role="status">' + esc(opts.msg) + '</div>';
		return '';
	};

	/* The whole part. `view` is GET /agents/{slug}/pulse (only `view.parts.lessons` is read);
	   `opts` is {msg, err, busy}. */
	const partHtml = (view, opts) => {
		const o = opts || {};
		const section = sectionOf(view);
		if (!section) return '';
		if (section.error) {
			return (
				'<div class="pulse-sub">' +
				esc(tw('lessons.title')) +
				'</div><div class="pulse-line pulse-err">' +
				esc(tw('lessons.error_load')) +
				'</div>'
			);
		}
		const budget = section.budget || {};
		const note = '<div class="pulse-line pulse-note">' + esc(tw('lessons.budget_note')) + '</div>';
		const select =
			'<select class="lessons-budget-sel" data-prev="' +
			esc(currentValue(budget)) +
			'"' +
			(o.busy ? ' disabled' : '') +
			'>' +
			optionsHtml(budget, tw('lessons.unlimited')) +
			'</select>';
		return [
			'<div class="lessons-part" data-slug="' + esc(section.slug || ''),
			'" data-agent="' + esc(section.agent_key || '') + '">',
			'<div class="pulse-sub">' + esc(tw('lessons.title')) + infoBtn() + '</div>',
			infoBody(note),
			'<div class="pulse-line">' + esc(budgetLine(budget)) + '</div>',
			'<label class="lessons-budget"><span>' + esc(tw('lessons.budget_label')) + '</span>',
			select + '</label>',
			statusHtml(o),
			'</div>',
		].join('');
	};

	/* The single plain line of the Auto block in an assistant's settings ("Do it at most [6] times
	   a day") plus how many it did today. No reserve numbers and no explanation box; the same
	   picker and the same save path as the full part. */
	const capHtml = (view, opts) => {
		const section = sectionOf(view);
		if (!section || section.error) return '';
		const budget = section.budget || {};
		const today = tw('lessons.cap_today', { used: budget.used || 0 });
		return [
			'<div class="lessons-part lessons-cap" data-compact="1" data-slug="',
			esc(section.slug || '') + '">',
			'<label class="lessons-budget"><span>' + esc(tw('lessons.cap_before')) + '</span>',
			'<select class="lessons-budget-sel" data-prev="' + esc(currentValue(budget)) + '">',
			optionsHtml(budget, tw('lessons.cap_unlimited')) + '</select>',
			'<span>' + esc(tw('lessons.cap_after')) + '</span></label>',
			'<div class="pulse-line pulse-note">' + esc(today) + '</div>',
			statusHtml(opts || {}),
			'</div>',
		].join('');
	};

	const brainName = () => {
		try {
			return (window.NaotaSessions && window.NaotaSessions.brain()) || 'brain';
		} catch (err) {
			return 'brain';
		}
	};

	/* Resolves to {code, j}; only code 200 with j.ok === true counts as success. */
	const post = (url, body) => {
		const init = {
			method: 'POST',
			credentials: 'same-origin',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(body || {}),
		};
		return fetch(url, init).then((res) =>
			res.json().then(
				(j) => ({ code: res.status, j: j }),
				() => ({ code: res.status, j: {} }),
			),
		);
	};

	/* URL and body of the change-limit call. Pure, for the tests. */
	const actionRequest = (slug, brain, value) => {
		const query = '?brain=' + encodeURIComponent(brain || 'brain');
		const dailyCalls = value === UNLIMITED ? UNLIMITED : Number(value);
		return {
			url: '/agents/' + encodeURIComponent(slug) + '/budget' + query,
			body: { daily_calls: dailyCalls },
		};
	};

	const redraw = (box, view, opts) => {
		const compact = box.getAttribute && box.getAttribute('data-compact') === '1';
		if (compact) {
			box.outerHTML = capHtml(view, opts);
			return;
		}
		const panel = box.closest ? box.closest('.pulse-part') : null;
		(panel || box.parentNode || box).innerHTML = partHtml(view, opts);
	};

	const makeNote = () => {
		const note = document.createElement('div');
		note.className = 'pulse-line pulse-err lessons-note';
		note.setAttribute('role', 'alert');
		return note;
	};

	const showError = (box, error) => {
		const note = box.querySelector('.lessons-note') || box.appendChild(makeNote());
		const reason = (error && error.error) || tw('lessons.error_generic');
		note.textContent = tw('lessons.error', { e: reason });
	};

	const setBudget = (box, sel) => {
		const slug = box.getAttribute('data-slug');
		if (!slug) return;
		const request = actionRequest(slug, brainName(), sel.value);
		post(request.url, request.body)
			.then((res) => {
				const reply = res.j;
				if (res.code !== 200 || !reply || reply.ok !== true) throw reply;
				const fresh = reply.view && reply.view.name === 'lessons' ? reply.view : null;
				if (fresh) redraw(box, { parts: { lessons: fresh } }, { msg: tw('lessons.done') });
			})
			.catch((error) => {
				// A refused limit puts the picker back on the stored value, never one the server
				// did not accept.
				sel.value = sel.getAttribute('data-prev');
				showError(box, error);
			});
	};

	if (typeof document !== 'undefined' && document.addEventListener) {
		document.addEventListener('change', (ev) => {
			const target = ev.target;
			const isPicker =
				target && target.classList && target.classList.contains('lessons-budget-sel');
			const box = isPicker ? target.closest('.lessons-part') : null;
			if (box) setBudget(box, target);
		});
	}

	const part = {
		name: 'lessons',
		render: (view) => partHtml(view, {}),
		compact: (view) => capHtml(view, {}),
	};
	if (hasWindow()) {
		const registry = (window.NaotaPulseParts = window.NaotaPulseParts || []);
		if (!registry.some((entry) => entry && entry.name === 'lessons')) registry.push(part);
	}
	const exported = { partHtml, capHtml, budgetLine, actionRequest, part };
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
