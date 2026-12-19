/*
 * dataview.js: a small query engine for ```dataview and ```tasks blocks in notes and chat.
 *
 * chat-render.js turns such a fence into <div class="nt-dataview" data-dv-q="...">. This file notices
 * those blocks (MutationObserver), fetches the note index from /files/mdindex, runs the query in the
 * browser and draws the result.
 *
 * What the query language covers (the commonly used part of Dataview):
 *   TASK | LIST | TABLE [WITHOUT ID] expr1, expr2 AS "Name"
 *   FROM "folder" | #tag, joined with AND / OR, negated with - or !
 *   WHERE expr, for example !completed, due <= date(today), status = "doing",
 *         contains(text, "call"), contains(tags, "#sales"), with AND / OR / ( )
 *   SORT field [ASC|DESC], LIMIT n, GROUP BY file.link (tasks are grouped by file anyway)
 * Not covered: dataviewjs, FLATTEN, dur(...), [[links]] in FROM.
 *
 * Tasks in a result can be ticked: POST /files/taskcheck writes into the source file, sending the
 * line it expects so a file that changed meanwhile is not overwritten. The Obsidian Tasks markers
 * (due, scheduled, start, done dates, priority) are parsed by the server into the index; this file
 * only shows them.
 *
 * No em dash anywhere in this file.
 */
(function () {
	'use strict';

	// Text comes from the dictionary. In the browser that is window.t (i18n/index.js loads first).
	// Under node, where the tests require() this file, `window` is not declared at all, so reading it
	// would throw: ask with typeof, and read vi.json directly so the result is still real text.
	function tw(key, vars) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
		try {
			var text = require('./i18n/vi.json')[key] || key;
			return String(text).replace(/\{(\w+)\}/g, function (whole, name) {
				return vars && vars[name] != null ? String(vars[name]) : whole;
			});
		} catch (e) {
			return key;
		}
	}

	// icons.js is loaded before this file in the page (index.html keeps the order). Under node there
	// is no icon layer, so icons are empty strings and the logic stays testable.
	var hasWindow = typeof window !== 'undefined';
	var ic =
		hasWindow && window.ic
			? window.ic
			: function () {
					return '';
				};

	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(value) {
		var text = String(value == null ? '' : value);
		return text.replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
	}

	function brainPath() {
		try {
			if (typeof window === 'undefined' || !window.currentBrainPath) return 'brain';
			return window.currentBrainPath() || 'brain';
		} catch (e) {
			return 'brain';
		}
	}

	// Local date as YYYY-MM-DD, moved by `shift` days.
	function todayIso(shift) {
		var day = new Date();
		if (shift) day.setDate(day.getDate() + shift);
		var two = (n) => String(n).padStart(2, '0');
		return day.getFullYear() + '-' + two(day.getMonth() + 1) + '-' + two(day.getDate());
	}

	// ---------- the note index ----------

	// Two savings. Within INDEX_FRESH_MS the last answer is reused without asking the server. After
	// that the request carries If-None-Match, and when no note changed the server answers an empty 304
	// and the copy we hold is used. One cache entry per brain and per folder scope.
	var INDEX_FRESH_MS = 15000;
	var EMPTY_INDEX = () => ({ files: [] });
	var indexCache = {}; // key -> { t: asked at, p: promise, etag, data }

	function indexUrl(brain, scope) {
		var query = '?brain=' + encodeURIComponent(brain);
		(scope || []).forEach((folder) => {
			query += '&path=' + encodeURIComponent(folder);
		});
		return '/files/mdindex' + query;
	}

	function loadIndex(scope) {
		var brain = brainPath();
		var now = Date.now();
		var scopeKey = scope && scope.length ? scope.slice().sort().join('|') : '*';
		var key = brain + '||' + scopeKey;
		var held = indexCache[key];
		if (held && held.p && now - held.t < INDEX_FRESH_MS) return held.p;
		var headers = {};
		if (held && held.etag) headers['If-None-Match'] = held.etag;
		var entry = { t: now, p: null, etag: held && held.etag, data: held && held.data };
		var fallback = () => entry.data || EMPTY_INDEX();
		entry.p = fetch(indexUrl(brain, scope), { headers: headers, cache: 'no-store' })
			.then((reply) => {
				// 304: nothing changed, keep the copy.
				if (reply.status === 304 && entry.data) return entry.data;
				if (!reply.ok) return fallback();
				return reply.json().then((index) => {
					entry.etag = (index && index.etag) || reply.headers.get('ETag') || '';
					entry.data = index;
					return index;
				});
			})
			.catch(fallback);
		indexCache[key] = entry;
		return entry.p;
	}

	// Data just changed (a task was ticked): keep etag and data, but make the next draw ask again.
	function dropCache() {
		Object.keys(indexCache).forEach((key) => {
			if (indexCache[key]) indexCache[key].t = 0;
		});
	}

	// The folders worth asking the server for, read from FROM. Every OR branch needs at least one
	// positive folder for that; a branch made only of tags has to scan the whole brain (null). The
	// answer is a superset: matchFrom still filters exactly on this side.
	function fromScope(from) {
		if (!from || !from.or) return null;
		var folders = [];
		var listed = {};
		for (var branch of from.or) {
			var positive = branch.filter((atom) => atom.kind === 'folder' && !atom.neg && atom.v);
			if (positive.length === 0) return null;
			positive.forEach((atom) => {
				if (atom.v in listed) return;
				listed[atom.v] = 1;
				folders.push(atom.v);
			});
		}
		return folders.length ? folders : null;
	}

	// ---------- parsing a query ----------

	// Split on a one-character separator at the outer level only: never inside "..", '..' or ( ).
	function splitTop(text, separator) {
		var pieces = [];
		var piece = '';
		var depth = 0;
		var openQuote = null;
		for (var i = 0; i < text.length; i++) {
			var ch = text[i];
			if (openQuote) {
				piece += ch;
				if (ch === openQuote && text[i - 1] !== '\\') openQuote = null;
				continue;
			}
			if (ch === '"' || ch === "'") {
				openQuote = ch;
				piece += ch;
				continue;
			}
			if (ch === '(') depth += 1;
			else if (ch === ')') depth -= 1;
			else if (ch === separator && depth === 0) {
				pieces.push(piece);
				piece = '';
				continue;
			}
			piece += ch;
		}
		if (piece.trim()) pieces.push(piece);
		return pieces.map((p) => p.trim()).filter(Boolean);
	}

	function blankQuery(type) {
		return {
			type: type,
			columns: [],
			from: null,
			where: null,
			sort: null,
			limit: 0,
			withoutId: false,
			warn: [],
		};
	}

	var CLAUSE_SPLIT = /\b(FROM|WHERE|SORT|GROUP\s+BY|LIMIT|FLATTEN)\b/i;
	var COLUMN_ALIAS = /^([\s\S]+?)\s+AS\s+("(?:[^"]*)"|'(?:[^']*)'|\S+)\s*$/i;

	function parseColumn(text) {
		var alias = COLUMN_ALIAS.exec(text);
		if (!alias) return { expr: text.trim(), name: text.trim() };
		return { expr: alias[1].trim(), name: alias[2].replace(/^["']|["']$/g, '') };
	}

	function parseQuery(src) {
		var text = String(src == null ? '' : src)
			.replace(/\r/g, '')
			.trim();
		if (!text) return { error: tw('dview.err.empty_query') };
		// Splitting with a capture group leaves [head, keyword, value, keyword, value, ...].
		var chunks = text.split(CLAUSE_SPLIT);
		var head = /^(TASK|LIST|TABLE)\b([\s\S]*)$/i.exec(chunks[0].trim());
		if (!head) return { error: tw('dview.err.unsupported_query') };
		var query = blankQuery(head[1].toUpperCase());
		var afterType = head[2].replace(/\n/g, ' ').trim();
		var withoutId = /^WITHOUT\s+ID\b/i;
		if (withoutId.test(afterType)) {
			query.withoutId = true;
			afterType = afterType.replace(withoutId, '').trim();
		}
		if (query.type === 'TABLE' && afterType) {
			query.columns = splitTop(afterType, ',').map(parseColumn);
		}
		for (var at = 1; at < chunks.length; at += 2) {
			var keyword = chunks[at].toUpperCase().replace(/\s+/g, ' ');
			var value = (chunks[at + 1] || '').replace(/\n/g, ' ').trim();
			switch (keyword) {
				case 'FROM':
					query.from = parseFrom(value);
					break;
				case 'WHERE':
					query.where = value;
					break;
				case 'SORT':
					query.sort = parseSort(value);
					break;
				case 'LIMIT':
					query.limit = parseInt(value, 10) || 0;
					break;
				case 'GROUP BY':
					// TASK results are grouped by file already.
					query.group = value;
					break;
				case 'FLATTEN':
					query.warn.push(tw('dview.warn.flatten'));
					break;
			}
		}
		if (query.from && query.from.error) return { error: query.from.error };
		return query;
	}

	function parseFromAtom(text) {
		var atom = text.trim();
		var negated = false;
		while (atom[0] === '-' || atom[0] === '!') {
			negated = !negated;
			atom = atom.slice(1).trim();
		}
		var quoted = /^"([^"]*)"$|^'([^']*)'$/.exec(atom);
		if (quoted) {
			var folder = quoted[1] != null ? quoted[1] : quoted[2];
			return { kind: 'folder', v: folder.replace(/^\/+|\/+$/g, ''), neg: negated };
		}
		if (atom[0] === '#') return { kind: 'tag', v: atom, neg: negated };
		// Anything else, [[links]] included, is not supported.
		return { kind: 'bad', v: atom };
	}

	function parseFrom(value) {
		if (!value) return null;
		var branches = value.split(/\bOR\b/i).map((side) => side.split(/\bAND\b/i).map(parseFromAtom));
		for (var branch of branches) {
			var bad = branch.find((atom) => atom.kind === 'bad');
			if (bad) return { error: tw('dview.err.from', { v: bad.v }) };
		}
		return { or: branches };
	}

	// ---------- the Obsidian Tasks language (```tasks blocks) ----------

	// Each filter line becomes a WHERE condition (the lines are ANDed, as in the plugin), and the result
	// runs on the same engine as dataview. An unknown line becomes a clear warning while the other lines
	// still apply. "happens" is approximated by the due date.
	var TASKS_PRIORITY = { highest: 0, high: 1, medium: 2, none: 3, low: 4, lowest: 5 };
	var TASKS_DATE_FIELD = {
		due: 'due',
		scheduled: 'scheduled',
		starts: 'start',
		start: 'start',
		done: 'done',
		created: 'created',
		happens: 'due',
	};
	var TASKS_SORT_FIELD = {
		due: 'due',
		priority: 'priority',
		description: 'text',
		path: 'file.path',
		scheduled: 'scheduled',
		start: 'start',
		done: 'done',
		created: 'created',
	};
	var TASKS_IGNORED =
		/^(group by |hide |show |short mode$|full mode$|explain$|is recurring$|is not recurring$)/i;
	var NAMED_DAYS = {
		today: 'date(today)',
		tomorrow: 'date(tomorrow)',
		yesterday: 'date(yesterday)',
	};
	var COMPARE_BY_RELATION = { before: ' < ', after: ' > ' };

	function tasksDateExpr(field, relation, when) {
		var named = when.toLowerCase();
		var day = Object.prototype.hasOwnProperty.call(NAMED_DAYS, named) ? NAMED_DAYS[named] : null;
		if (!day && /^\d{4}-\d{2}-\d{2}$/.test(when)) day = 'date("' + when + '")';
		if (!day) return null;
		return field + (COMPARE_BY_RELATION[relation] || ' = ') + day;
	}

	// contains(<field>, "<needle>"), negated when the verb says "not".
	function containsCondition(field, verb, needle) {
		var condition = 'contains(' + field + ', "' + needle + '")';
		return /not/i.test(verb) ? '!' + condition : condition;
	}

	// One filter line: a condition string, an object for sort/limit, '' to skip it, or null when unknown.
	function tasksLine(line, query) {
		var lower = line.toLowerCase();
		var found;
		if (lower === 'done') return 'completed';
		if (lower === 'not done') return '!completed';
		found = /^(due|scheduled|starts|start|done|created|happens)\s+(before|after|on)?\s*(.+)$/i.exec(
			line,
		);
		if (found) {
			var field = TASKS_DATE_FIELD[found[1].toLowerCase()];
			var dateCondition = tasksDateExpr(field, (found[2] || 'on').toLowerCase(), found[3].trim());
			if (dateCondition) return dateCondition;
		}
		found = /^(has|no)\s+(due|scheduled|start|done|created)\s+date$/.exec(lower);
		if (found) return (found[1] === 'no' ? '!' : '') + TASKS_DATE_FIELD[found[2]];
		found = /^description\s+(does not include|includes?)\s+(.+)$/i.exec(line);
		if (found) return containsCondition('text', found[1], found[2].trim().replace(/"/g, ''));
		found = /^path\s+(does not include|includes?)\s+(.+)$/i.exec(line);
		if (found) return containsCondition('file.path', found[1], found[2].trim().replace(/"/g, ''));
		found = /^tags?\s+(do(?:es)? not include|includes?)\s+(.+)$/i.exec(line);
		if (found) {
			var tag = found[2].trim().replace(/"/g, '');
			return containsCondition('tags', found[1], tag[0] === '#' ? tag : '#' + tag);
		}
		found = /^priority\s+is\s+(above|below)?\s*(highest|high|medium|none|low|lowest)$/.exec(lower);
		if (found) {
			var rank = TASKS_PRIORITY[found[2]];
			if (found[1] === 'above') return 'priority < ' + rank;
			if (found[1] === 'below') return 'priority > ' + rank;
			return 'priority = ' + rank;
		}
		found = /^sort by\s+(\S+)(\s+reverse)?$/.exec(lower);
		if (found && TASKS_SORT_FIELD[found[1]]) {
			query.sort = { expr: TASKS_SORT_FIELD[found[1]], desc: !!found[2] };
			return '';
		}
		found = /^limit(?:\s+to)?\s+(\d+)(?:\s+tasks?)?$/.exec(lower);
		if (found) {
			query.limit = parseInt(found[1], 10) || 0;
			return '';
		}
		if (TASKS_IGNORED.test(lower)) return '';
		return null;
	}

	function parseTasksQuery(src) {
		var query = blankQuery('TASK');
		var conditions = [];
		var lines = String(src == null ? '' : src)
			.replace(/\r/g, '')
			.split('\n');
		lines.forEach((raw) => {
			var line = raw.trim();
			if (!line || line[0] === '#') return;
			var condition = tasksLine(line, query);
			if (condition === null) query.warn.push(tw('dview.warn.skip_line') + ' "' + line + '"');
			else if (condition) conditions.push(condition);
		});
		if (conditions.length) query.where = conditions.map((c) => '(' + c + ')').join(' AND ');
		return query;
	}

	function parseSort(value) {
		var first = (splitTop(value, ',')[0] || '').trim();
		var parsed = /^([\s\S]+?)(?:\s+(ASC|DESC))?$/i.exec(first);
		if (!parsed) return null;
		return { expr: parsed[1].trim(), desc: /desc/i.test(parsed[2] || '') };
	}

	function atomHits(atom, file) {
		if (atom.kind === 'folder') {
			var path = file.path.toLowerCase();
			var folder = atom.v.toLowerCase();
			if (!folder || path === folder || path === folder + '.md') return true;
			return path.indexOf(folder + '/') === 0;
		}
		var tag = atom.v.toLowerCase();
		return (file.tags || []).some((t) => String(t).toLowerCase() === tag);
	}

	function matchFrom(from, file) {
		if (!from) return true;
		return from.or.some((branch) =>
			branch.every((atom) => (atom.neg ? !atomHits(atom, file) : atomHits(atom, file))),
		);
	}

	// ---------- expressions (WHERE, SORT and TABLE columns) ----------

	var TOKEN_PATTERN = new RegExp(
		[
			'"(?:\\\\.|[^"])*"', // "double quoted"
			"'(?:\\\\.|[^'])*'", // 'single quoted'
			'!=|>=|<=|=>', // two-character operators
			'[()!,=<>]', // one-character operators
			'-?\\d+(?:\\.\\d+)?', // numbers
			'#[A-Za-z0-9_\\-\\/\\u00C0-\\u1EF9]+', // #tags
			'[A-Za-z_\\u00C0-\\u1EF9][\\w.\\-\\u00C0-\\u1EF9]*', // names and dotted fields
		].join('|'),
		'g',
	);

	function tokenize(text) {
		return String(text).match(TOKEN_PATTERN) || [];
	}

	var COMPARISONS = {
		'=': (x, y) => x === y,
		'!=': (x, y) => x !== y,
		'>': (x, y) => x > y,
		'<': (x, y) => x < y,
		'>=': (x, y) => x >= y,
		'<=': (x, y) => x <= y,
	};

	function comparison(left, right, op) {
		var test = COMPARISONS[op];
		return (ctx) => {
			var x = left(ctx);
			var y = right(ctx);
			// A missing side never compares, except that it differs from a present one.
			if (x == null || y == null) return op === '!=' ? x !== y : false;
			if (typeof x === 'number' || typeof y === 'number') return test(Number(x), Number(y));
			return test(String(x), String(y));
		};
	}

	function relativeDay(word) {
		if (word === 'today' || word === 'now') return todayIso(0);
		if (word === 'tomorrow') return todayIso(1);
		if (word === 'yesterday') return todayIso(-1);
		return word;
	}

	function containsValue(hay, needle) {
		if (hay == null || needle == null) return false;
		var wanted = String(needle).toLowerCase();
		if (Array.isArray(hay)) return hay.some((item) => String(item).toLowerCase() === wanted);
		return String(hay).toLowerCase().indexOf(wanted) >= 0;
	}

	function lengthOf(value) {
		if (value == null) return 0;
		return Array.isArray(value) ? value.length : String(value).length;
	}

	// a.b.c walks into the context; "this" points at the context itself.
	function fieldReader(name) {
		var steps = name.split('.').filter((step) => step && step.toLowerCase() !== 'this');
		return (ctx) => {
			var value = ctx;
			for (var step of steps) {
				if (value == null || typeof value !== 'object') return undefined;
				value = step in value ? value[step] : value[step.toLowerCase()];
			}
			return value;
		};
	}

	// compile(text) gives a function ctx -> value. A syntax error throws.
	function compile(src) {
		var tokens = tokenize(String(src || ''));
		var at = 0;
		var peek = () => tokens[at];
		var take = () => tokens[at++];
		function need(token) {
			if (take() !== token)
				throw new Error(tw('dview.err.missing_token', { tok: token, src: src }));
		}
		var isWord = (word) => peek() && peek().toLowerCase() === word;

		function orExpr() {
			var left = andExpr();
			while (isWord('or')) {
				take();
				left = either(left, andExpr());
			}
			return left;
		}
		function andExpr() {
			var left = compareExpr();
			while (isWord('and')) {
				take();
				left = both(left, compareExpr());
			}
			return left;
		}
		function compareExpr() {
			var left = notExpr();
			var op = peek();
			if (!Object.prototype.hasOwnProperty.call(COMPARISONS, op)) return left;
			take();
			return comparison(left, notExpr(), op);
		}
		function notExpr() {
			if (peek() !== '!') return primary();
			take();
			var inner = notExpr();
			return (ctx) => !truthy(inner(ctx));
		}
		function call(name, shownName) {
			if (name === 'date') {
				var arg = take();
				need(')');
				if (/^["']/.test(arg)) {
					var fixed = arg.slice(1, -1);
					return () => fixed;
				}
				var word = String(arg || '').toLowerCase();
				return () => relativeDay(word);
			}
			if (name === 'contains') {
				var hay = orExpr();
				need(',');
				var needle = orExpr();
				need(')');
				return (ctx) => containsValue(hay(ctx), needle(ctx));
			}
			if (name === 'length') {
				var inner = orExpr();
				need(')');
				return (ctx) => lengthOf(inner(ctx));
			}
			throw new Error(tw('dview.err.unknown_func', { ten: shownName }));
		}
		function primary() {
			var token = take();
			if (token == null) throw new Error(tw('dview.err.incomplete_expr', { src: src }));
			if (token === '(') {
				var grouped = orExpr();
				need(')');
				return grouped;
			}
			var constant;
			if (token[0] === '"' || token[0] === "'") constant = token.slice(1, -1);
			else if (/^-?\d/.test(token)) constant = parseFloat(token);
			else if (token[0] === '#') constant = token;
			if (constant !== undefined) return () => constant;
			if (peek() === '(') {
				take();
				return call(token.toLowerCase(), token);
			}
			return fieldReader(token);
		}

		var program = orExpr();
		if (at < tokens.length) {
			throw new Error(tw('dview.err.extra_token', { tok: tokens[at], src: src }));
		}
		return program;
	}

	function either(a, b) {
		return (ctx) => truthy(a(ctx)) || truthy(b(ctx));
	}
	function both(a, b) {
		return (ctx) => truthy(a(ctx)) && truthy(b(ctx));
	}

	function truthy(value) {
		if (value == null || value === false || value === '' || value === 0) return false;
		return Array.isArray(value) ? value.length > 0 : true;
	}

	// Missing values sort first; numbers by value; everything else as Vietnamese text.
	function cmpVals(a, b) {
		var aMissing = a == null;
		var bMissing = b == null;
		if (aMissing || bMissing) return aMissing === bMissing ? 0 : aMissing ? -1 : 1;
		if (typeof a === 'number' && typeof b === 'number') return a - b;
		return String(a).localeCompare(String(b), 'vi');
	}

	// ---------- what an expression sees ----------

	function fileCtx(file) {
		return {
			name: file.name.replace(/\.md$/i, ''),
			path: file.path,
			folder: file.folder || '',
			link: file.path,
			mtime: file.mtime || 0,
		};
	}

	// A page exposes its front matter, plus file and tags (which win over same-named keys).
	function pageCtx(file) {
		var ctx = {};
		var frontMatter = file.fm || {};
		Object.keys(frontMatter).forEach((key) => {
			ctx[key] = frontMatter[key];
		});
		ctx.file = fileCtx(file);
		ctx.tags = file.tags || [];
		return ctx;
	}

	function taskCtx(task, file) {
		var ticked = !!task.checked;
		return {
			text: task.text,
			raw: task.raw,
			line: task.line,
			checked: ticked,
			completed: ticked,
			fullyCompleted: ticked,
			status: ticked ? 'x' : ' ',
			due: task.due || null,
			done: task.done || null,
			scheduled: task.scheduled || null,
			start: task.start || null,
			created: task.created || null,
			priority: task.priority == null ? 3 : task.priority,
			tags: task.tags || [],
			file: fileCtx(file),
			page: file.fm || {},
		};
	}

	// ---------- drawing a result ----------

	function fileLinkHtml(path, label) {
		var shown = label || String(path).split('/').pop().replace(/\.md$/i, '');
		return (
			'<a class="nt-floc dv-flink" href="#open=' +
			esc(encodeURIComponent(path)) +
			'" data-vault-path="' +
			esc(path) +
			'" title="' +
			esc(path) +
			'">' +
			esc(shown) +
			'</a>'
		);
	}

	// Priority -> [icon, colour class], the same scale as the Tasks board: the more urgent the redder,
	// the lower the fainter. Normal priority (3) shows nothing.
	var PRIORITY_BADGE = {
		0: ['chevrons-up', 'ic-err'],
		1: ['chevron-up', 'ic-err'],
		2: ['chevron-up', 'ic-warn'],
		4: ['chevron-down', 'ic-dim'],
		5: ['chevrons-down', 'ic-dim'],
	};

	function badge(cls, inner) {
		return ' <span class="dv-badge' + cls + '">' + inner + '</span>';
	}

	function taskBadges(task) {
		var out = '';
		var prio = task.priority != null && task.priority !== 3 ? PRIORITY_BADGE[task.priority] : null;
		if (prio) out += badge(' dv-prio', ic(prio[0], { cls: prio[1] }));
		if (task.due) {
			var late = !task.checked && task.due < todayIso(0);
			out += badge(' dv-due' + (late ? ' dv-over' : ''), ic('calendar') + ' ' + esc(task.due));
		}
		if (task.scheduled) out += badge('', ic('hourglass') + ' ' + esc(task.scheduled));
		if (task.done) {
			out += badge(' dv-donedate', ic('circle-check', { cls: 'ic-ok' }) + ' ' + esc(task.done));
		}
		return out;
	}

	function taskItemHtml(task, file) {
		var rawLine = esc(encodeURIComponent(String(task.raw || '').trim()));
		var box =
			'<input type="checkbox" class="md-cb dv-cb" data-dv-path="' +
			esc(file.path) +
			'" data-dv-line="' +
			(task.line || 0) +
			'" data-dv-raw="' +
			rawLine +
			'"' +
			(task.checked ? ' checked' : '') +
			'>';
		var label = '<span class="dv-ttext">' + esc(task.text || '') + taskBadges(task) + '</span>';
		return '<li class="dv-task' + (task.checked ? ' task-done' : '') + '">' + box + label + '</li>';
	}

	function emptyHtml() {
		return '<div class="dv-empty">' + esc(tw('dview.rong_khong_khop')) + '</div>';
	}

	function sortRows(rows, query, sortFn) {
		var direction = query.sort.desc ? -1 : 1;
		rows.sort((a, b) => direction * cmpVals(sortFn(a.ctx), sortFn(b.ctx)));
	}

	function taskResultHtml(query, pages, whereFn, sortFn) {
		var rows = [];
		pages.forEach((file) => {
			(file.tasks || []).forEach((task) => {
				var ctx = taskCtx(task, file);
				if (!whereFn || truthy(whereFn(ctx))) rows.push({ t: task, f: file, ctx: ctx });
			});
		});
		if (sortFn) sortRows(rows, query, sortFn);
		if (query.limit > 0) rows = rows.slice(0, query.limit);
		if (rows.length === 0) return emptyHtml();
		// One group per file, in the order the files first appear.
		var groups = new Map();
		rows.forEach((row) => {
			if (!groups.has(row.f.path)) groups.set(row.f.path, { f: row.f, rows: [] });
			groups.get(row.f.path).rows.push(row);
		});
		var ticked = rows.filter((row) => row.t.checked).length;
		var html =
			'<div class="dv-count">' +
			tw('dview.count_tasks', { so: rows.length, xong: ticked }) +
			'</div>';
		groups.forEach((group) => {
			var items = group.rows.map((row) => taskItemHtml(row.t, row.f)).join('');
			html +=
				'<div class="dv-group"><div class="dv-ghead">' +
				fileLinkHtml(group.f.path) +
				'</div><ul class="dv-tasks">' +
				items +
				'</ul></div>';
		});
		return html;
	}

	function cellHtml(value) {
		if (value == null || value === '') return '<td>-</td>';
		return '<td>' + esc(Array.isArray(value) ? value.join(', ') : value) + '</td>';
	}

	function tableHtml(query, rows) {
		var columns = query.columns.map((col) => ({ name: col.name, fn: compile(col.expr) }));
		var idHead = query.withoutId ? '' : '<th>File</th>';
		var headCells = idHead + columns.map((col) => '<th>' + esc(col.name) + '</th>').join('');
		var bodyRows = rows
			.map((row) => {
				var idCell = query.withoutId ? '' : '<td>' + fileLinkHtml(row.f.path) + '</td>';
				return '<tr>' + idCell + columns.map((col) => cellHtml(col.fn(row.ctx))).join('') + '</tr>';
			})
			.join('');
		return (
			'<div class="dv-count">' +
			rows.length +
			' note</div>' +
			'<div class="dv-tablewrap md-tablewrap"><table class="md-table dv-table"><thead><tr>' +
			headCells +
			'</tr></thead><tbody>' +
			bodyRows +
			'</tbody></table></div>'
		);
	}

	function execQuery(query, files) {
		var pages = files.filter((file) => matchFrom(query.from, file));
		var whereFn = query.where ? compile(query.where) : null;
		var sortFn = query.sort ? compile(query.sort.expr) : null;
		if (query.type === 'TASK') return taskResultHtml(query, pages, whereFn, sortFn);
		// LIST and TABLE work on whole notes.
		var rows = pages.map((file) => ({ f: file, ctx: pageCtx(file) }));
		if (whereFn) rows = rows.filter((row) => truthy(whereFn(row.ctx)));
		if (sortFn) sortRows(rows, query, sortFn);
		else {
			rows.sort((a, b) => cmpVals(a.ctx.file.name.toLowerCase(), b.ctx.file.name.toLowerCase()));
		}
		if (query.limit > 0) rows = rows.slice(0, query.limit);
		if (rows.length === 0) return emptyHtml();
		if (query.type !== 'LIST') return tableHtml(query, rows);
		var items = rows.map((row) => '<li>' + fileLinkHtml(row.f.path) + '</li>').join('');
		return (
			'<div class="dv-count">' + rows.length + ' note</div><ul class="dv-list">' + items + '</ul>'
		);
	}

	// ---------- running a block ----------

	function errHtml(message, source) {
		return (
			'<div class="dv-err">' +
			ic('triangle-alert', { cls: 'ic-warn' }) +
			' ' +
			esc(message) +
			'</div><pre class="dv-src">' +
			esc(source) +
			'</pre>'
		);
	}

	// A task block gets a "+ Task" button in its head (quick add to the Task Inbox).
	function addTaskButton(block) {
		var head = block.querySelector('.nt-dv-head');
		if (!head || head.querySelector('.dv-add')) return;
		var button = document.createElement('button');
		button.type = 'button';
		button.className = 'dv-add';
		button.textContent = tw('dview.add_task_btn');
		button.title = tw('dview.add_task_title');
		head.appendChild(button);
	}

	function run(block) {
		block.setAttribute('data-dv-done', '1');
		var body = block.querySelector('.nt-dv-body') || block;
		var lang = (block.getAttribute('data-dv-lang') || 'dataview').toLowerCase();
		var source = block.getAttribute('data-dv-q') || '';
		try {
			source = decodeURIComponent(source);
		} catch (e) {}
		if (lang === 'dataviewjs') {
			body.innerHTML = errHtml(tw('dview.err.dataviewjs'), source);
			return;
		}
		var query = lang === 'tasks' ? parseTasksQuery(source) : parseQuery(source);
		if (query.error) {
			body.innerHTML = errHtml(query.error, source);
			return;
		}
		if (query.type === 'TASK') addTaskButton(block);
		loadIndex(fromScope(query.from)).then((index) => {
			if (!block.isConnected) return;
			try {
				var html = execQuery(query, (index && index.files) || []);
				if (query.warn && query.warn.length) {
					html = '<div class="dv-warn">' + esc(query.warn.join(' · ')) + '</div>' + html;
				}
				body.innerHTML = html;
			} catch (err) {
				var reason = (err && err.message) || err;
				body.innerHTML = errHtml(tw('dview.err.run', { loi: reason }), source);
			}
		});
	}

	function showAddFailed(button) {
		button.innerHTML = ic('triangle-alert', { cls: 'ic-warn' });
		setTimeout(() => {
			button.textContent = tw('proj.add');
		}, 1600);
	}

	// The "+ Task" mini form (text and due date) posts to /files/taskadd. The task lands in
	// "<Dashboard folder>/Task Inbox.md" and every block on the page is drawn again.
	function submitAdd(block) {
		if (!block) return;
		var form = block.querySelector('.dv-addform');
		if (!form) return;
		var textInput = form.querySelector('.dv-add-text');
		var dateInput = form.querySelector('.dv-add-date');
		var goButton = form.querySelector('.dv-add-go');
		var text = (textInput.value || '').trim();
		if (!text) {
			textInput.focus();
			return;
		}
		var payload = new FormData();
		payload.append('brain', brainPath());
		payload.append('text', text);
		payload.append('due', dateInput.value || '');
		goButton.disabled = true;
		goButton.textContent = '…';
		fetch('/files/taskadd', { method: 'POST', body: payload })
			.then((reply) => reply.json().catch(() => ({})))
			.then((result) => {
				goButton.disabled = false;
				goButton.textContent = tw('proj.add');
				if (!result || !result.ok) {
					showAddFailed(goButton);
					goButton.title = (result && result.error) || tw('dview.add_failed');
					return;
				}
				textInput.value = '';
				dateInput.value = '';
				form.classList.remove('open');
				dropCache();
				// The new task may match the query of another block too.
				document.querySelectorAll('.nt-dataview[data-dv-done]').forEach((done) => {
					done.removeAttribute('data-dv-done');
				});
				scheduleScan();
			})
			.catch(() => {
				goButton.disabled = false;
				showAddFailed(goButton);
			});
	}

	var scanTimer = null;
	function scheduleScan() {
		if (scanTimer) return;
		scanTimer = setTimeout(() => {
			scanTimer = null;
			document.querySelectorAll('.nt-dataview:not([data-dv-done])').forEach(run);
		}, 60);
	}

	// ---------- page wiring (only where there is a DOM) ----------

	function isResultCheckbox(target) {
		return (
			!!target &&
			target.tagName === 'INPUT' &&
			target.type === 'checkbox' &&
			!!target.classList &&
			target.classList.contains('dv-cb')
		);
	}

	// A tick in a result is written straight into the source file through /files/taskcheck.
	function onTaskTick(event) {
		var box = event.target;
		if (!isResultCheckbox(box)) return;
		var expected = box.getAttribute('data-dv-raw') || '';
		try {
			expected = decodeURIComponent(expected);
		} catch (err) {}
		var payload = new FormData();
		payload.append('brain', brainPath());
		payload.append('path', box.getAttribute('data-dv-path') || '');
		payload.append('line', box.getAttribute('data-dv-line') || '0');
		payload.append('checked', String(box.checked ? 1 : 0));
		payload.append('expect', expected);
		box.disabled = true;
		fetch('/files/taskcheck', { method: 'POST', body: payload })
			.then((reply) =>
				reply
					.json()
					.then((d) => ({ ok: reply.ok, d: d }))
					.catch(() => ({ ok: false, d: {} })),
			)
			.then((res) => {
				box.disabled = false;
				var item = box.closest('li');
				var saved = res.ok && res.d && res.d.ok;
				if (!saved) {
					box.checked = !box.checked; // undo the tick
					if (item) {
						item.classList.add('dv-failed');
						setTimeout(() => item.classList.remove('dv-failed'), 1600);
					}
					box.title = (res.d && res.d.error) || tw('dview.save_failed');
					return;
				}
				box.setAttribute('data-dv-raw', encodeURIComponent(String(res.d.raw || '').trim()));
				if (res.d.line) box.setAttribute('data-dv-line', String(res.d.line));
				if (box.checked) box.setAttribute('checked', '');
				else box.removeAttribute('checked');
				if (item) item.classList.toggle('task-done', box.checked);
				// The numbers changed, so the next draw fetches fresh ones.
				dropCache();
			})
			.catch(() => {
				box.disabled = false;
				box.checked = !box.checked;
				box.title = tw('dview.offline');
			});
	}

	function addFormHtml() {
		return (
			'<input type="text" class="dv-add-text" placeholder="' +
			esc(tw('dview.new_task_ph')) +
			'">' +
			'<input type="date" class="dv-add-date" title="' +
			esc(tw('dview.due_title')) +
			'">' +
			'<button type="button" class="dv-add-go">' +
			esc(tw('proj.add')) +
			'</button>'
		);
	}

	function closestTo(target, selector) {
		return target.closest ? target.closest(selector) : null;
	}

	// The "+ Task" button opens or closes the mini form; its Add button sends it.
	function onAddClick(event) {
		var addButton = closestTo(event.target, '.nt-dataview .dv-add');
		if (addButton) {
			var block = addButton.closest('.nt-dataview');
			var form = block.querySelector('.dv-addform');
			if (!form) {
				form = document.createElement('div');
				form.className = 'dv-addform';
				form.setAttribute('contenteditable', 'false');
				form.innerHTML = addFormHtml();
				var head = block.querySelector('.nt-dv-head');
				head.parentNode.insertBefore(form, head.nextSibling);
			}
			form.classList.toggle('open');
			if (form.classList.contains('open')) {
				try {
					form.querySelector('.dv-add-text').focus();
				} catch (err) {}
			}
			return;
		}
		var goButton = closestTo(event.target, '.nt-dataview .dv-add-go');
		if (goButton) submitAdd(goButton.closest('.nt-dataview'));
	}

	function onAddEnter(event) {
		var input = event.target;
		if (event.key !== 'Enter' || !input || !input.classList) return;
		if (!input.classList.contains('dv-add-text')) return;
		event.preventDefault();
		event.stopPropagation();
		submitAdd(input.closest('.nt-dataview'));
	}

	// File links in a result also work inside the note editor, where chat-render ignores clicks in
	// contenteditable. Registered in the capture phase so it runs before the shared handler.
	function onResultLink(event) {
		var link = closestTo(event.target, '.nt-dataview a.nt-floc');
		if (!link) return;
		if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || event.button > 0)
			return;
		event.preventDefault();
		event.stopPropagation();
		var path = link.getAttribute('data-vault-path') || '';
		if (!path) return;
		if (link.closest('#noteEditor') && typeof window.NaotaOpenNote === 'function') {
			window.NaotaOpenNote(path);
		} else if (typeof window.NaotaEditFile === 'function') {
			window.NaotaEditFile(path);
		} else if (typeof window.NaotaOpenFiles === 'function') {
			window.NaotaOpenFiles(path);
		}
	}

	if (typeof document !== 'undefined') {
		var observer = new MutationObserver(scheduleScan);
		var boot = () => {
			observer.observe(document.body, { childList: true, subtree: true });
			scheduleScan();
		};
		if (document.body) boot();
		else document.addEventListener('DOMContentLoaded', boot);
		document.addEventListener('click', onTaskTick);
		document.addEventListener('click', onAddClick);
		document.addEventListener('keydown', onAddEnter, true);
		document.addEventListener('click', onResultLink, true);
	}

	if (hasWindow) {
		window.NaotaDataview = {
			run: run,
			parseQuery: parseQuery,
			execQuery: execQuery,
			dropCache: dropCache,
		};
	}
	if (typeof module !== 'undefined' && module.exports) {
		module.exports = {
			parseQuery: parseQuery,
			execQuery: execQuery,
			compile: compile,
			matchFrom: matchFrom,
			tokenize: tokenize,
			fromScope: fromScope,
			parseTasksQuery: parseTasksQuery,
		};
	}
})();
