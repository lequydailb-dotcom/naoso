/* chat-steps.js: the step-by-step progress block above a Naota chat reply.

   Why it exists: the server already emits a tool_call event for every engine (main.py), yet the
   page used to have a single status line (showActivity) that each new step overwrote and the end
   of the turn wiped. On a long turn the user watched one flickering line and never learned what
   had been done.

   This file collects those steps into one block sitting on top of the answer bubble:
     - The block starts FOLDED, both while the turn runs and after it ends, because twenty
       "Calling: Bash" rows would flood the chat. The summary line still says it is running, how
       many steps ran and which one is current; a click unfolds it, and a block the user opened
       stays open.
     - Each step names the actual work, e.g. "Run command: git status" or "Read file: wiki/a.md".
       The server sends a `detail` field pulled from the call arguments (server/tool_label.py).

   Two layers so node can test it: the reducers (`nhan`, `tomTat`, the plan helpers) are pure and
   touch no DOM, while `taoKhoi` and `ve` only draw. No MCP calls, no engine dependency.

   Safety: step labels are text from the server (tool names, labels chosen by the model), so all
   of it is escaped before it goes into innerHTML. No em dash anywhere in this file. */
(function () {
	'use strict';

	// How many steps are kept for drawing. A loop calling hundreds of tools would otherwise turn the
	// chat into a log. The total (`so`) still counts every step, so the summary stays truthful.
	var MAX_KEPT_STEPS = 50;

	// Text comes from the dictionary: window.t in the browser. Under node, where a test requires this
	// file directly, `window` is not even declared, so check with typeof and read vi.json instead.
	// Same pattern as chat-ask.js.
	function translate(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		var template;
		try {
			template = require('./i18n/vi.json')[key] || key;
		} catch (err) {
			return key;
		}
		return String(template).replace(/\{(\w+)\}/g, (whole, name) =>
			vars && vars[name] != null ? String(vars[name]) : whole,
		);
	}

	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	var escapeHtml = (value) =>
		(value == null ? '' : String(value)).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);

	// Tool name to the i18n key of a readable verb (keys written out in full so test_i18n can find
	// them). Names follow the real engines (Claude Code, Codex, Grok, Antigravity, API brains); an
	// unknown name is shown as it is rather than guessed. The Antigravity names were read from
	// agy 1.5.15 (init.tools): replace_file_content, sed_file, invoke_subagent and so on.
	var VERB_BY_TOOL = [
		{
			key: 'app.step_v_run',
			names:
				'bash shell run_shell_command command_execution local_shell_call run_terminal_command run_command exec',
		},
		{
			key: 'app.step_v_read',
			names: 'read read_file view view_file view_file_outline notebookread read_many_files cat',
		},
		{ key: 'app.step_v_write', names: 'write write_file create_file write_to_file' },
		{
			key: 'app.step_v_edit',
			names:
				'edit multiedit notebookedit str_replace str_replace_editor apply_patch edit_file replace patch ' +
				'replace_file_content multi_replace_file_content sed_file notebook_edit',
		},
		{ key: 'app.step_v_grep', names: 'grep search_file_content grep_search codebase_search' },
		{ key: 'app.step_v_find', names: 'glob ls list_directory list_dir find find_by_name' },
		{ key: 'app.step_v_web', names: 'webfetch web_fetch fetch read_url_content fetch_url' },
		{
			key: 'app.step_v_search',
			names: 'websearch web_search web_search_call google_search search_web',
		},
		{ key: 'app.step_v_agent', names: 'task agent invoke_subagent browser_subagent' },
		{
			key: 'app.step_v_todo',
			names: 'todowrite todo_write update_plan todo_list naota_plan taskcreate taskupdate',
		},
		{ key: 'app.step_v_skill', names: 'skill naota_use_skill' },
	];
	var VERB_LOOKUP = {};
	VERB_BY_TOOL.forEach(function (group) {
		group.names.split(' ').forEach((name) => (VERB_LOOKUP[name] = group.key));
	});

	function verbKey(toolName) {
		var name = String(toolName || '')
			.toLowerCase()
			.trim();
		return Object.prototype.hasOwnProperty.call(VERB_LOOKUP, name) ? VERB_LOOKUP[name] : '';
	}

	// "mcp__zalo__zalo_send_message" becomes "zalo_send_message": the prefix is only the server name.
	var MCP_PREFIX = /^mcp__[^_]+(?:_[^_]+)*?__(.+)$/;
	function shortToolName(toolName) {
		var name = String(toolName || '').trim();
		var match = MCP_PREFIX.exec(name);
		return match ? match[1] : name;
	}

	var squash = (value) =>
		String(value == null ? '' : value)
			.replace(/\s+/g, ' ')
			.trim();

	// The label of one step row. With a `detail` (taken by the server from the call arguments) it
	// names the work: "Run command: git status". Without one it keeps the server's own sentence
	// ("Calling: pos_order") minus the leading gear sign U+2699, since this block draws its own icon.
	// Everything before the first letter or digit is cut, instead of writing the gear itself here:
	// test_icons.py forbids emoji in dashboard files, and the broad rule survives a different sign.
	function stepLabel(event) {
		var ev = event || {};
		if (ev.type === 'thinking') return translate('app.step_v_think') + ': ' + gist(ev.content);
		var rawName = String(ev.tool || '').trim();
		var shortName = shortToolName(rawName);
		var verb = verbKey(shortName);
		var detail = squash(ev.detail);
		if (detail) {
			var head = verb ? translate(verb) : shortName || translate('app.step_unknown');
			return head + ': ' + detail;
		}
		if (verb) return translate(verb);
		var spoken = String(ev.content || '')
			.replace(/^[^\p{L}\p{N}]+/u, '')
			.trim();
		return spoken || rawName || translate('app.step_unknown');
	}

	/* ---------- What the model is thinking (Antigravity through agy acp, server/agy_acp.py) ----------
	   While no answer is written yet, agy sends a summary of what the model weighs every few seconds.
	   On Gemini Flash High that gap lasts 12 to 18 seconds and used to look like an empty wait. Every
	   summary becomes one step, readable whole once the block is opened; the chip and the folded line
	   show its first sentence. A thought is not a tool call and is not counted in "Ran N steps". */
	var THOUGHT_LIMIT = 1500;
	var GIST_LIMIT = 120;

	// The chip's short form: a leading bold title ("**Weighing the options**") wins, otherwise the
	// first sentence when it is long enough, cut at a word boundary.
	function gist(text) {
		var flat = squash(text);
		var bold = /^\*\*([^*]{3,100})\*\*/.exec(flat);
		if (bold) return bold[1].trim();
		var plain = flat.replace(/\*\*/g, '');
		var sentence = /^(.+?[.!?])(\s|$)/.exec(plain);
		if (sentence && sentence[1].length >= 20) plain = sentence[1];
		if (plain.length <= GIST_LIMIT) return plain;
		return plain.slice(0, GIST_LIMIT - 1).replace(/\s+\S*$/, '') + '…';
	}

	var containsThought = (steps) => steps.some((step) => !!(step && step.thought));

	function normalize(state) {
		var s = state || {};
		var steps = Array.isArray(s.ds) ? s.ds : [];
		var count = typeof s.so === 'number' && isFinite(s.so) ? s.so : steps.length;
		var result = { ds: steps, so: count };
		if (Array.isArray(s.plan) && s.plan.length) result.plan = s.plan;
		return result;
	}

	function attachPlan(state, plan) {
		if (Array.isArray(plan) && plan.length) state.plan = plan;
		return state;
	}

	var keepNewest = (steps) =>
		steps.length > MAX_KEPT_STEPS ? steps.slice(-MAX_KEPT_STEPS) : steps;

	/* ---------- The plan of the turn ----------
	   The engine's own checklist for a long job: Claude Code TodoWrite / TaskCreate / TaskUpdate, Codex
	   update_plan, Grok todo_write. The server parses it out of the tool call (server/turn_plan.py)
	   and sends one op per frame under `plan`: "set" replaces the list, "add" appends one item whose
	   id arrives later in the tool result, "update" changes one item by id.
	   An item is { id, text, st } where st is "pending", "active" or "done". Pure, tested under node. */
	var PLAN_LIMIT = 30;
	var STATUS_ALIASES = {
		pending: 'pending',
		active: 'active',
		in_progress: 'active',
		inprogress: 'active',
		done: 'done',
		completed: 'done',
		complete: 'done',
	};
	var planStatus = (value, fallback) =>
		STATUS_ALIASES[String(value || '').toLowerCase()] || fallback;

	function replacePlan(items) {
		var rows = [];
		items.slice(0, PLAN_LIMIT).forEach(function (item, index) {
			var text = String((item && item.text) || '');
			if (!text) return;
			rows.push({
				id: String(index + 1),
				text: text,
				st: planStatus(item && item.status, 'pending'),
			});
		});
		return rows;
	}

	function updatePlanItem(plan, op) {
		var targetId = String(op.id);
		var found = false;
		var rows = [];
		plan.forEach(function (item) {
			if (item.id !== targetId) {
				rows.push(item);
				return;
			}
			found = true;
			if (op.status === 'deleted') return;
			rows.push({
				id: item.id,
				text: op.text ? String(op.text) : item.text,
				st: planStatus(op.status, item.st),
			});
		});
		// An id from an earlier turn is ignored: this turn has no text to show for it.
		return found ? rows : plan;
	}

	function applyPlanChange(plan, op) {
		var current = Array.isArray(plan) ? plan : [];
		if (!op || typeof op !== 'object') return current;
		switch (op.op) {
			case 'set':
				return Array.isArray(op.items) ? replacePlan(op.items) : current;
			case 'add':
				if (!op.text || current.length >= PLAN_LIMIT) return current;
				// The id is still unknown; Claude Code reports it in the tool result ("Task #3 created").
				return current.concat([{ id: '', text: String(op.text), st: 'pending', waiting: true }]);
			case 'update':
				return op.id == null ? current : updatePlanItem(current, op);
			default:
				return current;
		}
	}

	// A tool result that names the id of a task made this turn ("Task #3 created successfully: ...")
	// gives that id to the first item still waiting for one.
	function assignTaskId(plan, content) {
		var current = Array.isArray(plan) ? plan : [];
		var named = /task\s*#\s*(\w+)/i.exec(String(content || ''));
		if (!named) return current;
		var slot = -1;
		for (var i = 0; i < current.length && slot < 0; i++) {
			if (current[i].waiting) slot = i;
		}
		if (slot < 0) return current;
		var updated = current.slice();
		updated[slot] = { id: named[1], text: current[slot].text, st: current[slot].st };
		return updated;
	}

	// { n, done, now }: item count, items done, and the running item's text (or the first open one).
	function summarizePlan(plan) {
		var items = Array.isArray(plan) ? plan : [];
		var doneCount = 0;
		var activeText = '';
		var firstOpen = '';
		items.forEach(function (item) {
			if (item.st === 'done') {
				doneCount += 1;
			} else if (item.st === 'active' && !activeText) {
				activeText = item.text;
			} else if (!firstOpen) {
				firstOpen = item.text;
			}
		});
		return { n: items.length, done: doneCount, now: activeText || firstOpen };
	}

	// The activity chip line under the chat, like "Plan 2/5: Write the tests". Empty with no plan.
	function planLine(state) {
		var plan = normalize(state).plan;
		if (!plan) return '';
		var summary = summarizePlan(plan);
		var progress = translate('app.plan_progress', { done: summary.done, n: summary.n });
		if (summary.now && summary.done < summary.n) return progress + ': ' + summary.now;
		return progress;
	}

	/* Fold one WebSocket event into the step state. Pure: returns a NEW state, never edits the old.
	   Only tool_call adds a step; `status` ("thinking...") and `stream` describe the whole turn,
	   not work that was done. */
	function onToolCall(current, event) {
		var step = { tool: String(event.tool || ''), label: stepLabel(event), xong: false };
		var plan = event.plan ? applyPlanChange(current.plan, event.plan) : current.plan;
		return attachPlan({ ds: keepNewest(current.ds.concat([step])), so: current.so + 1 }, plan);
	}

	function onThinking(current, event) {
		var thought = squash(event.content).replace(/\*\*/g, '');
		if (!thought) return current;
		if (thought.length > THOUGHT_LIMIT) thought = thought.slice(0, THOUGHT_LIMIT - 1) + '…';
		var step = {
			tool: '',
			label: translate('app.step_v_think') + ': ' + thought,
			xong: true,
			thought: true,
			gist: gist(event.content),
		};
		return attachPlan({ ds: keepNewest(current.ds.concat([step])), so: current.so }, current.plan);
	}

	function onToolResult(current, event) {
		var plan = current.plan ? assignTaskId(current.plan, event.content) : current.plan;
		// Close the newest open step. A stray result with no open step is not an error: the engine
		// reported something that never passed through here.
		var steps = current.ds;
		for (var i = steps.length - 1; i >= 0; i--) {
			if (steps[i].xong) continue;
			var closed = steps.slice();
			closed[i] = { tool: steps[i].tool, label: steps[i].label, xong: true };
			return attachPlan({ ds: closed, so: current.so }, plan);
		}
		return attachPlan({ ds: steps, so: current.so }, plan);
	}

	var REDUCERS = { tool_call: onToolCall, thinking: onThinking, tool_result: onToolResult };

	function reduce(state, event) {
		var current = normalize(state);
		var type = event && event.type;
		if (!Object.prototype.hasOwnProperty.call(REDUCERS, type)) return current;
		return REDUCERS[type](current, event);
	}

	/* A turn that called no tool reports `hien` = false, so app.js builds no block at all: a grey
	   "Ran 0 steps" line under every greeting would be clutter. */
	function summarize(state) {
		var current = normalize(state);
		// The model only thought and ran no tool.
		var thoughtOnly = current.so === 0 && containsThought(current.ds);
		var text = thoughtOnly
			? translate('app.steps_thought')
			: translate('app.steps_done', { n: current.so });
		return { hien: current.ds.length > 0, so: current.so, nhan: text };
	}

	var iconHtml = (name) => (typeof ic === 'function' ? ic(name) : '');

	var PLAN_ICONS = { done: 'circle-check', active: 'circle-dot' };

	// The plan card stays open even when the step list is folded: it is the part worth reading.
	function renderPlanCard(plan, running) {
		var summary = summarizePlan(plan);
		var items = plan
			.map(function (item) {
				var classes = 'plan-item plan-' + item.st;
				if (running && item.st === 'active') classes += ' plan-live';
				return (
					'<li class="' +
					classes +
					'">' +
					iconHtml(PLAN_ICONS[item.st] || 'circle') +
					'<span class="plan-text">' +
					escapeHtml(item.text) +
					'</span></li>'
				);
			})
			.join('');
		var progress = translate('app.plan_progress', { done: summary.done, n: summary.n });
		return (
			'<div class="plan-head">' +
			iconHtml('list-checks') +
			'<span>' +
			escapeHtml(progress) +
			'</span></div>' +
			'<ul class="plan-list">' +
			items +
			'</ul>'
		);
	}

	var toggleArrow = () => (typeof ic === 'function' ? ic('chevron-down') : '›');

	var BLOCK_HTML_TAIL = [
		'<span class="steps-sum-text"></span>',
		'<span class="steps-sum-now"></span>',
		'</button>',
		'<div class="steps-plan" hidden></div>',
		'<div class="steps-list"></div>',
	].join('');

	function createBlock() {
		var block = document.createElement('div');
		block.className = 'msg msg-steps steps-fold';
		block.innerHTML = '<button class="steps-sum" type="button">' + toggleArrow() + BLOCK_HTML_TAIL;
		var toggle = block.querySelector('.steps-sum');
		if (!toggle) return block;
		toggle.setAttribute('aria-label', translate('app.steps_toggle'));
		toggle.addEventListener('click', function () {
			block.classList.toggle('steps-fold');
			// Remember the user's choice so the next redraw (a new step) does not fold it back.
			block._userOpened = !block.classList.contains('steps-fold');
			if (toggle.setAttribute) {
				toggle.setAttribute('aria-expanded', block._userOpened ? 'true' : 'false');
			}
		});
		toggle.setAttribute('aria-expanded', 'false');
		return block;
	}

	function headlineText(current, running, last) {
		if (!running) return summarize(current).nhan;
		if (current.so === 0 && last && last.thought) return translate('app.steps_thinking');
		return translate('app.steps_running_n', { n: current.so });
	}

	// The "now" line: the newest step while running. A thought shows only its gist (the whole text
	// is in the list) and drops the "Thinking:" prefix when the headline already says so.
	function currentLine(current, running, last) {
		if (!running || !last) return '';
		if (!last.thought) return last.label;
		var brief = last.gist || gist(last.label.replace(/^[^:]*:\s*/, ''));
		return current.so === 0 ? brief : translate('app.step_v_think') + ': ' + brief;
	}

	function stepRowHtml(step, isLive) {
		var classes = 'step';
		if (isLive) classes += ' step-live';
		if (step.xong) classes += ' step-done';
		if (step.thought) classes += ' step-think';
		var label = escapeHtml(step.label);
		return '<div class="' + classes + '" title="' + label + '">' + label + '</div>';
	}

	/* Redraw a block from the step state. FOLDED by default, also while running: the summary line
	   already tells that it runs, how many steps and the newest one. It opens only after the user
	   clicked it (`_userOpened`). */
	function render(block, state, running) {
		var node = block || createBlock();
		// Keep the state so the block can be redrawn when the dictionary arrives (listener below).
		node._st = state;
		node._running = !!running;
		var current = normalize(state);
		var steps = current.ds;
		var last = steps.length ? steps[steps.length - 1] : null;
		var headline = node.querySelector('.steps-sum-text');
		if (headline) headline.textContent = headlineText(current, running, last);
		var nowLine = node.querySelector('.steps-sum-now');
		if (nowLine) nowLine.textContent = currentLine(current, running, last);
		var planBox = node.querySelector('.steps-plan');
		if (planBox) {
			planBox.innerHTML = current.plan ? renderPlanCard(current.plan, !!running) : '';
			planBox.hidden = !current.plan;
		}
		var list = node.querySelector('.steps-list');
		if (list) {
			list.innerHTML = steps
				.map(function (step, index) {
					var isLive = running && index === steps.length - 1 && !step.xong;
					return stepRowHtml(step, isLive);
				})
				.join('');
		}
		node.classList.toggle('steps-fold', node._userOpened !== true);
		return node;
	}

	var API = {
		nhan: reduce,
		tomTat: summarize,
		taoKhoi: createBlock,
		ve: render,
		nhanDong: stepLabel,
		TRAN: MAX_KEPT_STEPS,
		applyPlan: applyPlanChange,
		planResult: assignTaskId,
		planSummary: summarizePlan,
		planLine: planLine,
		planHtml: renderPlanCard,
	};
	var hasWindow = typeof window !== 'undefined';
	if (hasWindow) window.NaotaSteps = API;
	// Reopening a conversation (restoreSession) draws step blocks BEFORE the dictionary has loaded,
	// when t() still returns the bare key and the user would read "app.steps_done". Once the
	// dictionary arrives, every block on the page is drawn again.
	if (hasWindow && window.addEventListener) {
		window.addEventListener('naota:i18n', function () {
			var blocks = document.querySelectorAll('.msg-steps');
			for (var i = 0; i < blocks.length; i++) {
				var block = blocks[i];
				if (!block._st) continue;
				try {
					render(block, block._st, block._running);
				} catch (err) {}
			}
		});
	}
	if (typeof module !== 'undefined' && module.exports) module.exports = API;

	/* The naota_plan switch in the composer "+" menu: the plan tool of the API brains
	   (server/plan_tool.py). Claude Code, Codex and Grok plan with their own tools and do not care.
	   The value lives on the server (settings.chat.plan_tool) and is read once. */
	var browserReady =
		typeof document !== 'undefined' &&
		hasWindow &&
		typeof fetch === 'function' &&
		typeof document.addEventListener === 'function';
	if (!browserReady) return;

	var planSwitch = { enabled: true, loaded: false };
	var PLAN_MENU_ICON =
		'<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
		'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
		'<path d="M13 5h8M13 12h8M13 19h8M3 17l2 2 4-4M3 7l2 2 4-4"/></svg>';

	function fetchPlanSwitch() {
		if (planSwitch.loaded) return;
		planSwitch.loaded = true;
		fetch('/chat/plan', { credentials: 'same-origin' })
			.then((res) => (res.ok ? res.json() : null))
			.then((data) => {
				if (data && data.enabled === false) planSwitch.enabled = false;
			})
			.catch(() => {});
	}

	function savePlanSwitch(on) {
		var form = new FormData();
		form.append('section', 'chat');
		form.append('data', JSON.stringify({ plan_tool: !!on }));
		return fetch('/settings', { method: 'POST', body: form, credentials: 'same-origin' })
			.then((res) => res.json())
			.then((data) => {
				if (data && data.ok !== false) planSwitch.enabled = !!on;
			})
			.catch(() => {});
	}

	function addPlanMenuItem() {
		var menu = window.NaotaComposerMenu;
		if (!menu || !menu.register) return false;
		fetchPlanSwitch();
		menu.register({
			id: 'plan-tool',
			order: 91,
			label: 'app.plan_menu',
			icon: PLAN_MENU_ICON,
			hint: () => translate(planSwitch.enabled ? 'app.plan_menu_on' : 'app.plan_menu_off'),
			run: () => savePlanSwitch(!planSwitch.enabled),
		});
		return true;
	}
	if (!addPlanMenuItem()) document.addEventListener('DOMContentLoaded', addPlanMenuItem);
})();
