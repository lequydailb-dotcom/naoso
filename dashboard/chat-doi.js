/* chat-doi.js - the small "Đã tạo lịch · Hoàn tác" line that follows an answer.

   A chat turn that creates, edits or removes a schedule, loop, partner, workflow or skill makes the server push one
   short line into the chat (server/change_receipt.py) with a hidden block:
       <!-- NAOTA_DOI: {"brain": "<brain key>", "items": [{"kind", "id", "title", "act": "new|updated|removed"}]} -->
   Here the block is lifted out and the line is drawn. A NEW item gets an Undo button wired to the route that
   already deletes that kind (cancel a reminder; delete a loop, partner, workflow or skill). Because the block is
   stored with the message, a refresh draws the same line again.

   `tach` and `lineHtml` stay pure so node can test them. */
(function () {
	'use strict';

	var RE = /<!--\s*NAOTA_DOI:\s*([\s\S]*?)\s*-->\s*/;
	var MAX_ROWS = 6;
	// `chat_project` is this chat, either placed alone in a project ("moved", with Undo) or matching a project it may
	// join ("suggest", with a button that adds it). Its `id` is the chat and `pid` the project.
	var KINDS = ['reminder', 'loop', 'agent', 'workflow', 'skill', 'chat_project'];
	// per kind: dictionary key of its name, icon, and (for kinds that can be undone) the delete route
	var KIND_INFO = {
		reminder: ['doi.k_reminder', 'alarm-clock', '/reminders/cancel'],
		loop: ['doi.k_loop', 'repeat', '/loops/delete'],
		agent: ['doi.k_agent', 'bot', '/agents/delete'],
		workflow: ['doi.k_workflow', 'workflow', '/workflows/delete'],
		skill: ['doi.k_skill', 'book-open', '/skills/delete'],
		chat_project: ['doi.k_project', 'folder', ''],
	};
	var ACTS = {
		new: 'doi.new',
		updated: 'doi.updated',
		removed: 'doi.removed',
		moved: 'doi.moved',
		suggest: 'doi.suggest',
	};
	// Undo of a new item: the delete or cancel route that kind already has, sent as a form like elsewhere.
	var UNDO = {};
	Object.keys(KIND_INFO).forEach(function (kind) {
		if (KIND_INFO[kind][2]) UNDO[kind] = KIND_INFO[kind][2];
	});

	function fill(template, vars) {
		return String(template).replace(/\{(\w+)\}/g, function (whole, name) {
			return vars && vars[name] != null ? String(vars[name]) : whole;
		});
	}

	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			return fill(require('./i18n/vi.json')[key] || key, vars);
		} catch (e) {
			return key;
		}
	}

	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}

	function normalItem(raw) {
		return {
			kind: raw.kind,
			id: String(raw.id || ''),
			title: String(raw.title || raw.id || ''),
			act: Object.prototype.hasOwnProperty.call(ACTS, raw.act) ? raw.act : 'updated',
			pid: String(raw.pid || ''),
		};
	}

	function tach(text) {
		var whole = String(text == null ? '' : text);
		var found = whole.match(RE);
		if (!found) return { clean: whole, doi: null };
		var rest = whole.slice(0, found.index) + whole.slice(found.index + found[0].length);
		var clean = rest.replace(/^\s+|\s+$/g, '');
		var block = null;
		try {
			block = JSON.parse(found[1]);
		} catch (e) {
			block = null;
		}
		var listed =
			block && typeof block === 'object' && Array.isArray(block.items) ? block.items : [];
		var items = listed
			.filter(function (raw) {
				return raw && KINDS.indexOf(raw.kind) >= 0;
			})
			.slice(0, MAX_ROWS)
			.map(normalItem);
		if (!items.length) return { clean: clean, doi: null };
		return { clean: clean, doi: { brain: String(block.brain || ''), items: items } };
	}

	function actionButton(item) {
		if (item.kind === 'chat_project' && item.id) {
			// moved: Undo takes the chat back out of the project; suggest: a single button adds it
			var suggesting = item.act === 'suggest';
			return (
				'<button type="button" class="nho-undo doi-proj" data-id="' +
				esc(item.id) +
				'" data-pid="' +
				esc(suggesting ? item.pid : '') +
				'">' +
				esc(tw(suggesting ? 'doi.apply' : 'nho.undo')) +
				'</button>'
			);
		}
		if (item.act !== 'new' || !item.id) return '';
		return (
			'<button type="button" class="nho-undo doi-undo" data-kind="' +
			esc(item.kind) +
			'" data-id="' +
			esc(item.id) +
			'">' +
			esc(tw('nho.undo')) +
			'</button>'
		);
	}

	function rowHtml(item) {
		var info = KIND_INFO[item.kind];
		var glyph = typeof ic === 'function' ? ic(info[1] || 'check') : '';
		var sentence = tw(ACTS[item.act], { kind: tw(info[0]) });
		return [
			'<div class="nho-row"><span class="nho-ic" aria-hidden="true">' + glyph + '</span>',
			'<span class="nho-txt">' +
				esc(sentence) +
				': <strong>' +
				esc(item.title) +
				'</strong></span>',
			actionButton(item),
			'</div>',
		].join('');
	}

	function lineHtml(doi) {
		var rows = (doi.items || []).map(rowHtml).join('');
		return '<div class="nho-line" role="status">' + rows + '</div>';
	}

	// Send the form, then replace the row text with `doneKey` and drop the button; on failure the button says so.
	function post(btn, url, form, accepted, doneKey, after) {
		btn.disabled = true;
		fetch(url, { method: 'POST', credentials: 'same-origin', body: form })
			.then(function (r) {
				if (!accepted(r.status)) throw new Error(String(r.status));
				var row = btn.parentNode;
				var label = row && row.querySelector('.nho-txt');
				if (label) label.textContent = tw(doneKey);
				if (row) row.removeChild(btn);
				if (after) after();
			})
			.catch(function () {
				btn.disabled = false;
				btn.textContent = tw('nho.undo_err');
			});
	}

	function undo(btn, brain) {
		var kind = btn.getAttribute('data-kind');
		var url = UNDO[kind];
		if (!url) return;
		var form = new FormData();
		form.append(kind === 'reminder' ? 'id' : 'slug', btn.getAttribute('data-id'));
		form.append('brain', brain || 'brain');
		post(
			btn,
			url,
			form,
			function (status) {
				return status === 200 || status === 404;
			},
			'doi.undone',
		);
	}

	// Place the chat in project `pid`, or take it out with "", through the chat list's own route.
	function setProject(btn, brain) {
		var id = btn.getAttribute('data-id');
		var pid = btn.getAttribute('data-pid') || '';
		var form = new FormData();
		form.append('project_id', pid);
		form.append('brain', brain || 'brain');
		var route = '/sessions/' + encodeURIComponent(id) + '/project';
		post(
			btn,
			route,
			form,
			function (status) {
				return status === 200;
			},
			pid ? 'doi.applied' : 'doi.undone',
			function () {
				try {
					window.dispatchEvent(new CustomEvent('naota:sessions-changed'));
				} catch (e) {}
			},
		);
	}

	function wire(root, selector, handler, brain) {
		Array.prototype.forEach.call(root.querySelectorAll(selector), function (btn) {
			btn.addEventListener('click', function () {
				handler(btn, brain);
			});
		});
	}

	function ve(msgEl, doi) {
		if (!msgEl || !doi) return msgEl;
		msgEl.classList.add('msg-nho');
		var bubble = msgEl.querySelector('.bubble');
		if (bubble) bubble.innerHTML = lineHtml(doi);
		var actions = msgEl.querySelector('.msg-acts');
		if (actions && actions.parentNode) actions.parentNode.removeChild(actions);
		wire(msgEl, '.doi-undo', undo, doi.brain);
		wire(msgEl, '.doi-proj', setProject, doi.brain);
		return msgEl;
	}

	var API = { tach: tach, ve: ve, lineHtml: lineHtml, UNDO: UNDO };
	if (typeof window !== 'undefined') window.NaotaDoi = API;
	if (typeof module !== 'undefined' && module.exports) module.exports = API;
})();
