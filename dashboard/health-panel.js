/* The Health section of the Work page: what Naota Core is handling, plus a read-only health scan.
 *
 * Incidents come from server/incident_desk.py: a background run broke, and Naota Core either
 * retried it once or said what only the owner can fix. Every open row has a "Done" button that
 * closes it. The health scan (server/sentinel.py) gathers the last 24 hours of failures from every
 * store, grouped by cause and sorted by count. Interface errors reported by browsers
 * (loi-may-khach.js) get their own list. Nothing here starts or changes a job.
 *
 * The HTML builders are pure so node can test them; `mount` does the API calls.
 */
(function () {
	'use strict';

	const inBrowser = () => typeof window !== 'undefined';

	const tw = (key, vars) => {
		const text = inBrowser() && window.t ? window.t(key, vars) : key;
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, (whole, name) =>
			Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : whole,
		);
	};

	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const ic = (name) => (inBrowser() && window.ic ? window.ic(name) : '');

	// The (i) button of info-tip.js; without it (node tests) the explanation is drawn inline.
	const infoTip = () => (inBrowser() && window.NaotaInfo) || null;
	const infoBtn = () => (infoTip() ? infoTip().btn(tw('info.more')) : '');
	const infoBody = (html) =>
		infoTip() ? infoTip().body(html) : '<div class="info-body">' + html + '</div>';

	const STATUS_KEY = {
		open: 'hp.st_open',
		retrying: 'hp.st_retrying',
		needs_you: 'hp.st_needs_you',
		resolved: 'hp.st_resolved',
	};
	const SOURCE_KEY = {
		kanban: 'hp.src_kanban',
		loop: 'hp.src_loop',
		reminder: 'hp.src_reminder',
		webhook: 'hp.src_webhook',
		workflow: 'hp.src_workflow',
	};
	const sourceLabel = (source) => tw(SOURCE_KEY[source] || 'hp.src_kanban');
	const META_STYLE = 'font-size:12px;color:var(--text3)';
	const dimLine = (inner) => '<div class="dim" style="' + META_STYLE + '">' + inner + '</div>';

	/** "HH:MM DD/MM" in local time for a unix timestamp in seconds, '' when there is none. */
	const fmtTime = (ts) => {
		if (!ts) return '';
		const when = new Date(ts * 1000);
		const two = (n) => String(n).padStart(2, '0');
		const clock = two(when.getHours()) + ':' + two(when.getMinutes());
		return clock + ' ' + two(when.getDate()) + '/' + two(when.getMonth() + 1);
	};

	const incidentHtml = (incident) => {
		const icon = ic(incident.status === 'needs_you' ? 'triangle-alert' : 'rotate-cw');
		const facts = [
			esc(sourceLabel(incident.source)),
			esc(tw(STATUS_KEY[incident.status] || 'hp.st_open')),
			esc(fmtTime(incident.last_at || incident.at)),
		];
		if (incident.count > 1) facts.push(esc(tw('hp.times', { n: incident.count })));
		const parts = [
			'<div class="wf-card" data-id="' + esc(incident.id) + '">',
			'<b>' + icon + ' ' + esc(incident.title || incident.source) + '</b>',
			dimLine(facts.join(' · ')),
		];
		if (incident.message) {
			parts.push('<div style="font-size:13px;margin-top:4px">' + esc(incident.message) + '</div>');
		}
		if (incident.error) {
			const shown = esc(String(incident.error).slice(0, 220));
			parts.push(
				'<div class="dim" style="font-size:12px;color:var(--warn-ink);margin-top:4px">' +
					shown +
					'</div>',
			);
		}
		if (incident.status !== 'resolved') {
			parts.push(
				'<div class="wf-actions" style="margin-top:8px"><button class="s-btn-ghost hpDone">' +
					esc(tw('hp.done')) +
					'</button></div>',
			);
		}
		return parts.join('') + '</div>';
	};

	const issueHtml = (group) => {
		const examples = (group.examples || [])
			.map((sample) => esc(sourceLabel(sample.source)) + ': ' + esc(sample.title || sample.ref))
			.join(' · ');
		const head = '<b>' + esc(tw('hp.times', { n: group.count })) + '</b> ' + esc(group.error);
		return '<div class="le">' + head + (examples ? dimLine(examples) : '') + '</div>';
	};

	const DEVICES = [
		[/iPhone/, 'iPhone'],
		[/iPad/, 'iPad'],
		[/Android/, 'Android'],
		[/Mac OS X/, 'Mac'],
		[/Windows/, 'Windows'],
		[/Linux/, 'Linux'],
	];
	const BROWSERS = [
		[/Edg\//, 'Edge'],
		[/CriOS|Chrome\//, 'Chrome'],
		[/FxiOS|Firefox\//, 'Firefox'],
		[/Safari\//, 'Safari'],
	];
	const firstMatch = (table, text) =>
		(table.find(([pattern]) => pattern.test(text)) || [null, ''])[1];

	// "iPhone Safari" instead of the whole long User-Agent string.
	const shortUa = (ua) => {
		const agent = String(ua || '');
		if (!agent) return '';
		return [firstMatch(DEVICES, agent), firstMatch(BROWSERS, agent)].filter(Boolean).join(' ');
	};

	// One interface error group sent by a browser (loi-may-khach.js): same message, file and line.
	const clientErrorHtml = (group) => {
		const file = group.src ? group.src.replace(/^\/static\//, '') : '';
		const where = file + (group.dong ? ':' + group.dong : '');
		const meta = [
			tw('hp.times', { n: group.count || 1 }),
			fmtTime(group.last_at),
			group.version ? 'v' + group.version : '',
			group.trang || '',
			shortUa(group.ua),
		]
			.filter(Boolean)
			.join(' · ');
		const code = where ? ' <code style="font-size:12px">' + esc(where) + '</code>' : '';
		const message = esc(String(group.msg || '').slice(0, 300));
		return '<div class="le"><b>' + message + '</b>' + code + dimLine(esc(meta)) + '</div>';
	};

	/** GET `url`, or POST `body` as JSON when given; {} whenever anything fails. */
	const getJson = async (url, body) => {
		const init =
			body === undefined
				? undefined
				: {
						method: 'POST',
						headers: { 'Content-Type': 'application/json' },
						body: JSON.stringify(body),
					};
		try {
			const res = await fetch(url, init);
			return await res.json();
		} catch (err) {
			return {};
		}
	};

	const shellHtml = () => {
		const headStyle =
			'display:flex;align-items:center;gap:8px;margin:22px 0 8px;font-size:15px;color:var(--text);' +
			'font-weight:600;border-bottom:1px solid var(--hairline);padding-bottom:6px';
		return [
			'<div class="lp-group"><div style="' + headStyle + '">',
			'<span>' + ic('shield') + ' ' + esc(tw('hp.head')) + infoBtn() + '</span>',
			'<button class="s-btn-ghost" id="hpScan" style="margin-left:auto;font-size:13px">',
			esc(tw('hp.scan')) + '</button></div>',
			infoBody(esc(tw('hp.intro'))),
			'<div id="hpInc"></div><div id="hpIssues" class="si-log"></div>',
			'<div style="display:flex;align-items:center;gap:8px;margin:18px 0 6px">',
			'<h3 style="font-size:14px;color:var(--text);margin:0">' + esc(tw('hp.cerr_head')) + '</h3>',
			infoBtn(),
			'<button class="s-btn-ghost" id="hpCerrClear" style="margin-left:auto;font-size:13px" hidden>',
			esc(tw('hp.cerr_clear')) + '</button></div>',
			infoBody(esc(tw('hp.cerr_intro'))),
			'<div id="hpCerr" class="si-log"></div></div>',
		].join('');
	};

	const quietLine = (key) =>
		'<div class="dim" style="color:var(--text3)">' + esc(tw(key)) + '</div>';

	const mount = (box) => {
		if (!box) return;
		box.innerHTML = shellHtml();
		const find = (selector) => box.querySelector(selector);

		const loadIncidents = async () => {
			const reply = await getJson('/incidents');
			const open = (reply.incidents || []).filter((item) => item.status !== 'resolved');
			const host = find('#hpInc');
			if (!host) return;
			host.innerHTML = open.length
				? open.map(incidentHtml).join('')
				: '<div class="empty">' + esc(tw('hp.no_incidents')) + '</div>';
			host.querySelectorAll('.hpDone').forEach((button) => {
				button.onclick = async () => {
					const id = button.closest('[data-id]').dataset.id;
					await getJson('/incidents/resolve', { id: id });
					loadIncidents();
				};
			});
		};

		const scan = async () => {
			const host = find('#hpIssues');
			if (!host) return;
			host.innerHTML = '<div class="dim pg-loading">' + esc(tw('common.loading')) + '</div>';
			const reply = await getJson('/sentinel/scan');
			const issues = reply.issues || [];
			const title = esc(tw('hp.issues_head', { h: reply.window_h || 24 }));
			const rows = issues.length ? issues.map(issueHtml).join('') : quietLine('hp.no_issues');
			host.innerHTML = '<h3 style="font-size:14px;color:var(--text)">' + title + '</h3>' + rows;
		};

		const loadClientErrors = async () => {
			const host = find('#hpCerr');
			const clearButton = find('#hpCerrClear');
			if (!host) return;
			const reply = await getJson('/client-errors');
			const errors = reply.errors || [];
			host.innerHTML = errors.length
				? errors.map(clientErrorHtml).join('')
				: quietLine('hp.cerr_none');
			if (clearButton) clearButton.hidden = !errors.length;
		};

		find('#hpScan').onclick = scan;
		const clearAll = find('#hpCerrClear');
		if (clearAll) {
			clearAll.onclick = async () => {
				await getJson('/client-errors/clear', {});
				loadClientErrors();
			};
		}
		loadIncidents();
		scan();
		loadClientErrors();
	};

	const api = { mount, incidentHtml, issueHtml, clientErrorHtml, shortUa };
	if (inBrowser()) window.NaotaHealthPanel = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
