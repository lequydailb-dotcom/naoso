/* editor-cmds.js - the one command table of the .md editor (file tree editor and chat edit panel).

   CMDS drives the toolbar buttons (console.js _neBuildToolbar), the keyboard shortcuts and the "/"
   menu of the render pane .ne-wys. Each command has an action per mode: wys (contenteditable,
   document.execCommand) and src (the raw markdown textarea); ctx.mode() says which runs.
   DOM code sits inside `if (typeof document !== 'undefined')`; the pure logic runs under node. */
(function () {
	'use strict';

	var ic =
		typeof window !== 'undefined' && window.ic
			? window.ic
			: function () {
					return '';
				};

	// Command labels hold i18n KEYS and are translated when drawn, not when the table is built:
	// this file loads before the dictionary arrives, and under node there is no window at all.
	function translateKey(key) {
		try {
			if (typeof window !== 'undefined' && window.t) return window.t(key);
			var bundled = require('./i18n/vi.json');
			return bundled[key] || key;
		} catch {}
		return key;
	}
	function labelOf(command) {
		return translateKey(command && command.label);
	}

	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function escapeHtml(s) {
		var text = s == null ? '' : String(s);
		return text.replace(/[&<>"']/g, function (ch) {
			return HTML_ENTITIES[ch];
		});
	}

	// Shortcut labels say "Cmd" on Apple devices and "Ctrl" elsewhere, in words (no glyphs).
	// Node has no navigator, so tests always see the non-Mac labels.
	var IS_MAC =
		typeof navigator !== 'undefined' &&
		/Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent || '');

	// Edits in the two modes

	function exec(editCtx, command, value) {
		try {
			editCtx.wys.focus();
			document.execCommand(command, false, value == null ? null : value);
		} catch {}
	}

	// Put `before` and `after` around the selection (or the placeholder when nothing is selected).
	function wrapTa(editCtx, before, after, placeholder) {
		var area = editCtx.ta;
		var from = area.selectionStart;
		var to = area.selectionEnd;
		var picked = area.value.slice(from, to) || placeholder || '';
		area.value = area.value.slice(0, from) + before + picked + after + area.value.slice(to);
		area.selectionStart = from + before.length;
		area.selectionEnd = from + before.length + picked.length;
		area.focus();
	}

	// Prefix every selected line ("# ", "- ", "- [ ] "...). "{n}" in the prefix becomes the line number.
	function lineTa(editCtx, prefix) {
		var area = editCtx.ta;
		var text = area.value;
		var to = area.selectionEnd;
		var firstLineStart = text.lastIndexOf('\n', area.selectionStart - 1) + 1;
		var lines = text.slice(firstLineStart, to).split('\n');
		var prefixed = [];
		for (var n = 0; n < lines.length; n++) prefixed.push(prefix.replace('{n}', n + 1) + lines[n]);
		area.value = text.slice(0, firstLineStart) + prefixed.join('\n') + text.slice(to);
		area.focus();
	}

	function insTa(editCtx, inserted) {
		var area = editCtx.ta;
		var at = area.selectionStart;
		area.value = area.value.slice(0, at) + inserted + area.value.slice(at);
		area.selectionStart = area.selectionEnd = at + inserted.length;
		area.focus();
	}

	// A checkbox in the render pane. It has the exact shape task-suggest.js produces ("- [ ]" and a
	// space), so both ways in give the same markup and saving back to markdown matches.
	var CB_HTML = '<input type="checkbox" class="md-cb" contenteditable="false"> ';

	function placeCaret(range) {
		var selection = window.getSelection();
		selection.removeAllRanges();
		selection.addRange(range);
	}

	function caretEnd(elem) {
		try {
			var range = document.createRange();
			range.selectNodeContents(elem);
			range.collapse(false);
			placeCaret(range);
		} catch {}
	}

	// The li that holds the caret in the render pane. The checkbox button, Enter and Tab all use
	// this one lookup; separate copies would drift apart.
	function liAtCaret(richPane) {
		var selection = window.getSelection();
		var node = selection && selection.anchorNode;
		var elem = node && (node.nodeType === 1 ? node : node.parentElement);
		if (!elem || !elem.closest || !richPane || !richPane.contains(elem)) return null;
		return elem.closest('li');
	}

	function wysTask(editCtx) {
		var richPane = editCtx.wys;
		try {
			richPane.focus();
		} catch {}
		var listItem = liAtCaret(richPane);
		// Outside a list, make the list first and then add the checkbox. The other way round,
		// execCommand swallows the checkbox that was just inserted.
		if (!listItem) {
			try {
				document.execCommand('insertUnorderedList');
			} catch {}
			listItem = liAtCaret(richPane);
		}
		if (!listItem) {
			try {
				document.execCommand('insertHTML', false, CB_HTML);
			} catch {}
			return;
		}
		// Already a task: a second press must not add a second box.
		if (listItem.classList.contains('task-item')) return;
		listItem.classList.add('task-item');
		listItem.insertAdjacentHTML('afterbegin', CB_HTML);
		caretEnd(listItem);
	}

	// Lists in the raw source: pure helpers that node can run. The key listeners are further down,
	// in the DOM part.

	// Four spaces, the indent Turndown writes for a nested item.
	var INDENT = '    ';

	var TASK_LINE = /^(\s*)([-*+]) \[([ xX])\](?: (.*))?$/;
	// The space after the bullet is required, which keeps "---" (a rule) and "-5" out.
	var BULLET_LINE = /^(\s*)([-*+]) (.*)$/;
	var NUMBERED_LINE = /^(\s*)(\d{1,9})([.)]) (.*)$/;

	// The list marker of a markdown line, or null: kind (task, ul, ol), marker (as written, indent
	// included) and next (marker for the following line). Tasks are tried before bullets.
	function parseListLine(line) {
		var text = String(line == null ? '' : line).replace(/\u00a0/g, ' ');
		var found = TASK_LINE.exec(text);
		if (found) {
			var indent = found[1];
			var bullet = found[2];
			return {
				kind: 'task',
				indent: indent,
				content: found[4] || '',
				marker: indent + bullet + ' [' + found[3] + '] ',
				next: indent + bullet + ' [ ] ',
			};
		}
		found = BULLET_LINE.exec(text);
		if (found) {
			var same = found[1] + found[2] + ' ';
			return { kind: 'ul', indent: found[1], content: found[3], marker: same, next: same };
		}
		found = NUMBERED_LINE.exec(text);
		if (!found) return null;
		var number = parseInt(found[2], 10);
		return {
			kind: 'ol',
			indent: found[1],
			content: found[4],
			marker: found[1] + found[2] + found[3] + ' ',
			next: found[1] + (number + 1) + found[3] + ' ',
		};
	}

	// Whether the line starting at `lineStart` is inside a ``` or ~~~ fence, meaning an odd number
	// of fence lines precede it.
	function insideCodeFence(text, lineStart) {
		var fenceCount = 0;
		var earlier = text.slice(0, lineStart).split('\n');
		for (var i = 0; i < earlier.length; i++) {
			if (/^ {0,3}(```|~~~)/.test(earlier[i])) fenceCount++;
		}
		return fenceCount % 2 === 1;
	}

	function isCaretIndex(pos, length) {
		return typeof pos === 'number' && pos === Math.floor(pos) && pos >= 0 && pos <= length;
	}

	// Enter in the source textarea. Gives an edit {s, e, text}: replace [s, e) with text and leave
	// the caret after it. null means the browser should just insert its own newline.
	function continueList(value, pos) {
		var text = String(value == null ? '' : value);
		if (!isCaretIndex(pos, text.length)) return null;
		var lineStart = text.lastIndexOf('\n', pos - 1) + 1;
		var lineEnd = text.indexOf('\n', pos);
		if (lineEnd < 0) lineEnd = text.length;
		// Inside a code block "- a" is code, not a list item.
		if (insideCodeFence(text, lineStart)) return null;
		var item = parseListLine(text.slice(lineStart, lineEnd));
		// No list here, or the caret still sits inside the marker.
		if (!item || pos - lineStart < item.marker.length) return null;
		// A line holding only a marker: Enter clears the marker, which is how one leaves the list.
		if (!item.content.trim()) return { s: lineStart, e: lineEnd, text: '' };
		return { s: pos, e: pos, text: '\n' + item.next };
	}

	// Shift whole lines by one indent (or back by up to one). Gives the new block and the change
	// in length of its first line and of the whole block.
	function shiftBlock(block, outdent) {
		var firstChange = 0;
		var totalChange = 0;
		var shifted = block.split('\n').map(function (line, index) {
			var change;
			if (outdent) {
				var lead = /^( {1,4}|\t)/.exec(line);
				change = lead ? -lead[1].length : 0;
				if (lead) line = line.slice(lead[1].length);
			} else {
				change = INDENT.length;
				line = INDENT + line;
			}
			if (index === 0) firstChange = change;
			totalChange += change;
			return line;
		});
		return { text: shifted.join('\n'), first: firstChange, total: totalChange };
	}

	// Tab / Shift+Tab in the source textarea: {s, e, text, selS, selE}, or null. List lines and
	// multi-line selections move by 4 spaces; a plain caret gets 4 spaces typed.
	function indentLines(value, selFrom, selTo, outdent) {
		var text = String(value == null ? '' : value);
		if (typeof selFrom !== 'number' || typeof selTo !== 'number') return null;
		if (selFrom < 0 || selTo > text.length || selFrom > selTo) return null;
		var lineStart = text.lastIndexOf('\n', selFrom - 1) + 1;
		// A selection that ends right at the start of a line does not take that line along.
		var lastChar = selTo > selFrom && text.charAt(selTo - 1) === '\n' ? selTo - 1 : selTo;
		var lineEnd = text.indexOf('\n', lastChar);
		if (lineEnd < 0) lineEnd = text.length;
		var block = text.slice(lineStart, lineEnd);
		if (!outdent && selFrom === selTo && !parseListLine(block)) {
			var after = selFrom + INDENT.length;
			return { s: selFrom, e: selFrom, text: INDENT, selS: after, selE: after };
		}
		var moved = shiftBlock(block, outdent);
		if (!moved.total) return null;
		// When the selection began at the line start, the new indent stays inside it.
		var keepsLineStart = selFrom === lineStart && selFrom !== selTo;
		return {
			s: lineStart,
			e: lineEnd,
			text: moved.text,
			selS: keepsLineStart ? lineStart : Math.max(lineStart, selFrom + moved.first),
			selE: Math.max(lineStart, selTo + moved.total),
		};
	}

	// A marker typed at the start of a paragraph in the render pane turns it into a list:
	// "-", "*" or "+" gives bullets, "1." or "3)" a numbered list starting at that number.
	// null when the text is not such a marker.
	function typedListMarker(text) {
		var typed = String(text == null ? '' : text).replace(/\u00a0/g, ' ');
		if (/^[-*+] $/.test(typed)) return { kind: 'ul' };
		var numbered = /^(\d{1,9})[.)] $/.exec(typed);
		if (!numbered) return null;
		return { kind: 'ol', start: parseInt(numbered[1], 10) };
	}

	// The command table. `key` is the shortcut; the platform modifier (Ctrl / Cmd) is implied.
	//   code    matched against e.code (digits, punctuation: e.key shifts with Alt or layout)
	//   letter  matched against e.key, for letters
	//   show    the character in the shortcut label
	// slash: false keeps bold and italic out of the "/" menu: they act on a selection, and after
	// typing "/" nothing is selected.
	var CMDS = [
		{
			id: 'bold',
			label: 'ecmd.bold',
			slash: false,
			btn: { text: 'B', style: 'font-weight:700' },
			key: { letter: 'b', show: 'B' },
			wys: function (editCtx) {
				exec(editCtx, 'bold');
			},
			src: function (editCtx) {
				wrapTa(editCtx, '**', '**', translateKey('ecmd.ph_bold'));
			},
		},
		{
			id: 'italic',
			label: 'ecmd.italic',
			slash: false,
			btn: { text: 'I', style: 'font-style:italic' },
			key: { letter: 'i', show: 'I' },
			wys: function (editCtx) {
				exec(editCtx, 'italic');
			},
			src: function (editCtx) {
				wrapTa(editCtx, '*', '*', translateKey('ecmd.ph_italic'));
			},
		},
		heading(1, 'heading tieu de lon'),
		heading(2, 'heading tieu de'),
		heading(3, 'heading tieu de nho'),
		{
			id: 'ul',
			label: 'ecmd.ul',
			kw: 'bullet danh sach list',
			btn: { text: '•' },
			key: { shift: true, code: 'Digit8', show: '8' },
			wys: function (editCtx) {
				exec(editCtx, 'insertUnorderedList');
			},
			src: function (editCtx) {
				lineTa(editCtx, '- ');
			},
		},
		{
			id: 'ol',
			label: 'ecmd.ol',
			kw: 'so thu tu numbered list',
			btn: { text: '1.' },
			key: { shift: true, code: 'Digit7', show: '7' },
			wys: function (editCtx) {
				exec(editCtx, 'insertOrderedList');
			},
			src: function (editCtx) {
				lineTa(editCtx, '{n}. ');
			},
		},
		// Placed right after the two list kinds because a task list is one of the family.
		{
			id: 'task',
			label: 'ecmd.task',
			kw: 'task viec can lam todo o vuong tick',
			btn: { icon: 'list-todo' },
			key: { shift: true, code: 'Digit9', show: '9' },
			wys: wysTask,
			src: function (editCtx) {
				lineTa(editCtx, '- [ ] ');
			},
		},
		{
			id: 'quote',
			label: 'ecmd.quote',
			kw: 'blockquote trich',
			btn: { icon: 'quote' },
			// Ctrl+Shift+. is easy to remember: Shift+. types ">", the markdown quote mark.
			key: { shift: true, code: 'Period', show: '.' },
			wys: function (editCtx) {
				exec(editCtx, 'formatBlock', 'BLOCKQUOTE');
			},
			src: function (editCtx) {
				lineTa(editCtx, '> ');
			},
		},
		{
			id: 'code',
			label: 'ecmd.code',
			kw: 'ma nguon inline',
			btn: { text: '</>' },
			key: { letter: 'e', show: 'E' },
			wys: function (editCtx) {
				exec(editCtx, 'insertHTML', '<code>code</code>');
			},
			src: function (editCtx) {
				wrapTa(editCtx, '`', '`', 'code');
			},
		},
		{
			id: 'link',
			label: 'ecmd.link',
			kw: 'lien ket url',
			btn: { icon: 'link' },
			key: { letter: 'k', show: 'K' },
			run: function (editCtx) {
				var url = prompt('URL:', 'https://');
				if (!url) return;
				if (editCtx.mode() === 'wys') exec(editCtx, 'createLink', url);
				else wrapTa(editCtx, '[', '](' + url + ')', translateKey('ecmd.ph_text'));
			},
		},
		// Image insert (note-images.js uploads to images/ and embeds ![[..]]). No shortcut: Ctrl+Shift+I
		// opens the developer tools.
		{
			id: 'image',
			label: 'ecmd.image',
			kw: 'chen anh hinh image picture photo',
			btn: { icon: 'image' },
			run: function (editCtx) {
				var images = typeof window !== 'undefined' && window.NaotaNoteImages;
				if (images && images.pickFiles) images.pickFiles(editCtx);
			},
		},
		{
			id: 'hr',
			label: 'ecmd.hr',
			kw: 'duong ke ngan cach',
			btn: { text: '―' },
			wys: function (editCtx) {
				exec(editCtx, 'insertHorizontalRule');
			},
			src: function (editCtx) {
				insTa(editCtx, '\n---\n');
			},
		},
	];

	// The three headings differ only in their level.
	function heading(level, keywords) {
		var name = 'H' + level;
		var hashes = '#'.repeat(level) + ' ';
		return {
			id: 'h' + level,
			label: 'ecmd.h' + level,
			kw: keywords,
			btn: { text: name },
			key: { alt: true, code: 'Digit' + level, show: String(level) },
			wys: function (editCtx) {
				exec(editCtx, 'formatBlock', name);
			},
			src: function (editCtx) {
				lineTa(editCtx, hashes);
			},
		};
	}

	// Pure helpers (tested under node)

	function keyLabel(cmd) {
		if (!cmd || !cmd.key) return '';
		var parts = [IS_MAC ? 'Cmd' : 'Ctrl'];
		if (cmd.key.shift) parts.push('Shift');
		if (cmd.key.alt) parts.push(IS_MAC ? 'Opt' : 'Alt');
		parts.push(cmd.key.show);
		return parts.join('+');
	}

	function keyFits(shortcut, ev) {
		if (Boolean(shortcut.shift) !== Boolean(ev.shiftKey)) return false;
		if (Boolean(shortcut.alt) !== Boolean(ev.altKey)) return false;
		if (shortcut.code) return ev.code === shortcut.code;
		if (shortcut.letter) return String(ev.key || '').toLowerCase() === shortcut.letter;
		return false;
	}

	// The command a key press stands for, or null.
	function matchCmd(ev) {
		if (!ev || !(ev.ctrlKey || ev.metaKey)) return null;
		var hit = CMDS.find(function (cmd) {
			return cmd.key && keyFits(cmd.key, ev);
		});
		return hit || null;
	}

	function foldAccents(s) {
		return String(s == null ? '' : s)
			.normalize('NFD')
			.replace(/[\u0300-\u036f]/g, '')
			.replace(/\u0111/g, 'd')
			.replace(/\u0110/g, 'D')
			.toLowerCase();
	}

	// The commands listed in the "/" menu. Filtering on slash !== false means taking a command out
	// of the menu is a change in exactly one place, the CMDS table.
	function menuCmds() {
		return CMDS.filter(function (cmd) {
			return cmd.slash !== false;
		});
	}

	// Narrow the "/" menu to what was typed, accents optional ("tieu de" finds "Tiêu đề 1"). It
	// searches the translated label, since c.label is an i18n key ("ecmd.bold") that would match all.
	function filterCmds(q) {
		var listed = menuCmds();
		var wanted = foldAccents(q).trim();
		if (!wanted) return listed;
		return listed.filter(function (cmd) {
			var haystack = foldAccents(labelOf(cmd)) + ' ' + cmd.id + ' ' + (cmd.kw || '');
			return haystack.indexOf(wanted) !== -1;
		});
	}

	// "/" opens the menu only at the start of a word (line start or after whitespace), so dates
	// like "12/2026", "và/hoặc" and paths like "a/b" type normally.
	function slashTrigger(textBefore) {
		var text = String(textBefore == null ? '' : textBefore).replace(/\u00a0/g, ' ');
		return /(^|\s)$/.test(text);
	}

	function findCmd(id) {
		var found = CMDS.find(function (cmd) {
			return cmd.id === id;
		});
		return found || null;
	}

	function run(id, editCtx) {
		var command = findCmd(id);
		if (!command || !editCtx) return false;
		if (command.run) {
			command.run(editCtx);
		} else if (editCtx.mode() === 'wys') {
			if (command.wys) command.wys(editCtx);
		} else if (command.src) {
			command.src(editCtx);
		}
		return true;
	}

	var api = {
		CMDS: CMDS,
		run: run,
		keyLabel: keyLabel,
		matchCmd: matchCmd,
		menuCmds: menuCmds,
		filterCmds: filterCmds,
		slashTrigger: slashTrigger,
		esc: escapeHtml,
		parseListLine: parseListLine,
		continueList: continueList,
		indentLines: indentLines,
		typedListMarker: typedListMarker,
		// What a toolbar button shows: the SVG when it has an icon, else its escaped text.
		btnHtml: function (cmd) {
			return cmd.btn.icon ? ic(cmd.btn.icon) : escapeHtml(cmd.btn.text);
		},
		btnTitle: function (cmd) {
			var shortcut = keyLabel(cmd);
			return labelOf(cmd) + (shortcut ? ' (' + shortcut + ')' : '');
		},
	};

	// The DOM part
	if (typeof document !== 'undefined') {
		// Work out which editor an event happened in. Listening on document (as task-suggest.js
		// does) means no editor needs its own setup: anything using the .ne-wys / .ne-src classes works.
		function editorContext(target) {
			if (!target || !target.closest) return null;
			var richPane = target.closest('.ne-wys');
			if (richPane) {
				var host = richPane.parentElement;
				return {
					mode: function () {
						return 'wys';
					},
					wys: richPane,
					ta: host ? host.querySelector('.ne-src textarea') : null,
				};
			}
			if (!target.closest('.ne-src') || target.tagName !== 'TEXTAREA') return null;
			var panes = target.closest('.ne-panes');
			return {
				mode: function () {
					return 'source';
				},
				ta: target,
				wys: panes ? panes.querySelector('.ne-wys') : null,
			};
		}
		// note-images.js uses this same lookup rather than keeping a copy of its own.
		api.contextFor = editorContext;

		// Keyboard shortcuts
		document.addEventListener(
			'keydown',
			function (ev) {
				var command = matchCmd(ev);
				if (!command) return;
				var editCtx = editorContext(ev.target);
				if (!editCtx) return;
				ev.preventDefault();
				ev.stopPropagation();
				run(command.id, editCtx);
			},
			true,
		);

		// The "/" menu, only in the editable render pane.
		// menu.node and menu.at locate the "/" that opened it; menu.typed is the filter text so far.
		var popup = null;
		var menu = { items: [], picked: 0, node: null, at: -1, ctx: null, typed: '' };

		function closeMenu() {
			if (popup) {
				popup.remove();
				popup = null;
			}
			menu = { items: [], picked: 0, node: null, at: -1, ctx: null, typed: '' };
		}

		function menuRow(cmd, index) {
			var cls = index === menu.picked ? 'ec-item sel' : 'ec-item';
			return (
				'<div class="' +
				cls +
				'" data-i="' +
				index +
				'">' +
				'<span class="ec-ic">' +
				api.btnHtml(cmd) +
				'</span>' +
				'<span class="ec-lb">' +
				escapeHtml(labelOf(cmd)) +
				'</span>' +
				'<span class="ec-key">' +
				escapeHtml(keyLabel(cmd)) +
				'</span></div>'
			);
		}

		function drawMenu() {
			popup.innerHTML = menu.items.map(menuRow).join('');
			// The menu can be taller than its box: keep the highlighted row in view, otherwise
			// arrowing down past the edge leaves the user unable to see where they are.
			try {
				var current = popup.querySelector('.ec-item.sel');
				if (current && current.scrollIntoView) current.scrollIntoView({ block: 'nearest' });
			} catch {}
		}

		function createPopup() {
			popup = document.createElement('div');
			popup.className = 'ec-pop';
			document.body.appendChild(popup);
			// Keep the caret in the editor while clicking the menu.
			popup.addEventListener('mousedown', function (ev) {
				ev.preventDefault();
			});
			popup.addEventListener('click', function (ev) {
				var row = ev.target.closest('.ec-item');
				if (row) pickItem(+row.dataset.i);
			});
		}

		// Where the caret is on screen; an empty line reports a zero box, so its element is used then.
		function caretPoint(selection) {
			var box = selection.getRangeAt(0).getBoundingClientRect();
			var point = { left: box.left || 0, top: box.bottom || 0 };
			if (point.left || point.top || !selection.anchorNode) return point;
			var anchor = selection.anchorNode;
			var elem = anchor.nodeType === 1 ? anchor : anchor.parentElement;
			if (elem && elem.getBoundingClientRect) {
				var elBox = elem.getBoundingClientRect();
				point = { left: elBox.left, top: elBox.bottom };
			}
			return point;
		}

		function openMenu() {
			if (!popup) createPopup();
			drawMenu();
			try {
				var point = caretPoint(window.getSelection());
				popup.style.left = Math.max(8, Math.min(point.left, window.innerWidth - 280)) + 'px';
				popup.style.top = Math.min(point.top + 4, window.innerHeight - 300) + 'px';
			} catch {}
		}

		// Delete the typed "/word" first. On an empty line Chromium drops the emptied text node and
		// the range with it, so formatBlock would silently do nothing; the caret goes back onto a node
		// that still exists (the text node, or the block around it).
		function deleteSlashText() {
			try {
				var selection = window.getSelection();
				var slashNode = menu.node;
				var slashAt = menu.at;
				var onSlashNode = selection && selection.rangeCount && selection.anchorNode === slashNode;
				var end = onSlashNode ? selection.anchorOffset : slashNode.length;
				// Take the parent block BEFORE deleting anything.
				var parentBlock = slashNode.parentNode;
				var doomed = document.createRange();
				doomed.setStart(slashNode, slashAt);
				doomed.setEnd(slashNode, Math.max(slashAt, end));
				doomed.deleteContents();
				var caret = document.createRange();
				if (slashNode.isConnected && slashNode.parentNode) {
					caret.setStart(slashNode, Math.min(slashAt, slashNode.length));
				} else if (parentBlock && parentBlock.isConnected) {
					caret.selectNodeContents(parentBlock);
				} else {
					return;
				}
				caret.collapse(true);
				selection.removeAllRanges();
				selection.addRange(caret);
			} catch {}
		}

		function pickItem(index) {
			var command = menu.items[index];
			var editCtx = menu.ctx;
			if (!command || !editCtx) {
				closeMenu();
				return;
			}
			deleteSlashText();
			closeMenu();
			run(command.id, editCtx);
		}

		// keydown owns these keys while the menu is open; keyup must not reset the highlight.
		var MENU_KEYS = { ArrowDown: 1, ArrowUp: 1, Enter: 1, Tab: 1, Escape: 1 };

		// Whether the caret is still right after the "/" that opened the menu.
		function stillAfterSlash(node, selection) {
			return (
				node === menu.node &&
				menu.node.textContent.charAt(menu.at) === '/' &&
				selection.anchorOffset > menu.at
			);
		}

		// A "/" just typed at the start of a word opens the menu.
		function maybeOpenMenu(ev, node, selection, editCtx) {
			if (ev.key !== '/') return;
			// The "/" has to be inside a text node.
			if (!node || node.nodeType !== 3) return;
			var slashAt = selection.anchorOffset - 1;
			if (slashAt < 0 || node.textContent.charAt(slashAt) !== '/') return;
			if (!slashTrigger(node.textContent.slice(0, slashAt))) return;
			menu = { items: filterCmds(''), picked: 0, node: node, at: slashAt, ctx: editCtx, typed: '' };
			openMenu();
		}

		document.addEventListener('keyup', function (ev) {
			if (popup && MENU_KEYS[ev.key]) return;
			var editCtx = editorContext(ev.target);
			var selection = editCtx && editCtx.mode() === 'wys' ? window.getSelection() : null;
			if (!selection || !selection.rangeCount || !selection.isCollapsed) {
				if (popup) closeMenu();
				return;
			}
			var node = selection.anchorNode;
			// The caret left the "/": close, but still look at the key, which may open a new menu.
			if (popup && !stillAfterSlash(node, selection)) closeMenu();
			if (!popup) {
				maybeOpenMenu(ev, node, selection, editCtx);
				return;
			}
			var typed = menu.node.textContent.slice(menu.at + 1, selection.anchorOffset);
			// Whitespace ends the search.
			if (/\s/.test(typed)) {
				closeMenu();
				return;
			}
			// Filter again (and jump to the top) only when the text really changed. Keys that do not
			// change it (Shift, Ctrl, left and right arrows...) keep the row the user is aiming at.
			if (typed === menu.typed) return;
			menu.typed = typed;
			menu.items = filterCmds(typed);
			menu.picked = 0;
			if (!menu.items.length) {
				closeMenu();
				return;
			}
			drawMenu();
		});

		// Moving through the menu. Capture phase and stopImmediatePropagation keep Enter and Esc
		// away from the editor.
		document.addEventListener(
			'keydown',
			function (ev) {
				if (!popup) return;
				var count = menu.items.length;
				if (ev.key === 'ArrowDown' || ev.key === 'ArrowUp') {
					var step = ev.key === 'ArrowDown' ? 1 : count - 1;
					menu.picked = (menu.picked + step) % count;
					drawMenu();
					ev.preventDefault();
					ev.stopImmediatePropagation();
				} else if (ev.key === 'Enter' || ev.key === 'Tab') {
					ev.preventDefault();
					ev.stopImmediatePropagation();
					pickItem(menu.picked);
				} else if (ev.key === 'Escape') {
					ev.preventDefault();
					ev.stopImmediatePropagation();
					closeMenu();
				}
			},
			true,
		);

		document.addEventListener('mousedown', function (ev) {
			if (popup && !ev.target.closest('.ec-pop')) closeMenu();
		});

		// Enter continues list / task lines, Tab indents, typing "- " makes a list. The render pane
		// already continues bullets and numbers, so only tasks need help there.

		// Edit the textarea through execCommand so Ctrl+Z works; otherwise write the value and fire
		// "input" so the unsaved mark and autosave notice.
		function editTextarea(sourceArea, edit) {
			try {
				sourceArea.focus();
			} catch {}
			sourceArea.selectionStart = edit.s;
			sourceArea.selectionEnd = edit.e;
			var undoable = false;
			try {
				undoable = document.execCommand('insertText', false, edit.text);
			} catch {}
			if (!undoable) {
				sourceArea.value =
					sourceArea.value.slice(0, edit.s) + edit.text + sourceArea.value.slice(edit.e);
				sourceArea.dispatchEvent(new Event('input', { bubbles: true }));
			}
			var selStart = edit.selS != null ? edit.selS : edit.s + edit.text.length;
			sourceArea.selectionStart = selStart;
			sourceArea.selectionEnd = edit.selE != null ? edit.selE : selStart;
		}

		function markEdited(richPane) {
			try {
				richPane.dispatchEvent(new Event('input', { bubbles: true }));
			} catch {}
		}

		// Moving a node pulls the selection back onto its parent. The caret is remembered by its text
		// node, which survives the move, and put back afterwards.
		function rememberCaret() {
			var selection = window.getSelection();
			if (!selection || !selection.rangeCount) return null;
			return { node: selection.anchorNode, offset: selection.anchorOffset };
		}

		function restoreCaret(saved) {
			if (!saved || !saved.node || !saved.node.isConnected) return;
			try {
				var range = document.createRange();
				range.setStart(saved.node, saved.offset);
				range.collapse(true);
				placeCaret(range);
			} catch {}
		}

		function isList(elem) {
			return !!elem && (elem.tagName === 'UL' || elem.tagName === 'OL');
		}

		function checkboxOf(listItem) {
			for (var child = listItem.firstElementChild; child; child = child.nextElementSibling) {
				if (child.tagName === 'INPUT' && child.classList.contains('md-cb')) return child;
			}
			return null;
		}

		// An li with no text of its own; its checkbox and nested lists do not count.
		function liIsEmpty(listItem) {
			var ownText = '';
			for (var child = listItem.firstChild; child; child = child.nextSibling) {
				var counts =
					child.nodeType === 3 ||
					(child.nodeType === 1 &&
						!isList(child) &&
						child.tagName !== 'INPUT' &&
						child.tagName !== 'BR');
				if (counts) ownText += child.textContent;
			}
			return !ownText.replace(/[\s\u00a0\u200b]/g, '');
		}

		function caretAfterCheckbox(listItem) {
			var box = checkboxOf(listItem);
			var following = box && box.nextSibling;
			try {
				var range = document.createRange();
				if (following && following.nodeType === 3) {
					range.setStart(following, Math.min(1, following.length));
				} else if (box) {
					range.setStartAfter(box);
				} else {
					range.setStart(listItem, 0);
				}
				range.collapse(true);
				placeCaret(range);
			} catch {}
		}

		function caretAtStart(node) {
			try {
				var range = document.createRange();
				range.setStart(node, 0);
				range.collapse(true);
				placeCaret(range);
			} catch {}
		}

		// Make an li an unchecked task. An li that already has a checkbox is left as it is.
		function addCheckbox(listItem) {
			if (!listItem || listItem.tagName !== 'LI' || checkboxOf(listItem)) return false;
			listItem.classList.add('task-item');
			// Chromium copies the old li's classes onto the new one, so continuing from a finished task
			// would hand the new task its strike-through.
			listItem.classList.remove('task-done');
			// Pressing Enter mid-line moves the rest of the text down with its leading space (as nbsp
			// in Chromium); left there it would save as "- [ ]  text" with an extra space.
			var leading = listItem.firstChild;
			if (leading && leading.nodeType === 3) {
				leading.textContent = leading.textContent.replace(/^[ \u00a0]+/, '');
			}
			listItem.insertAdjacentHTML('afterbegin', CB_HTML);
			return true;
		}

		// Runs AFTER Chromium has split the li. `previous` is the li that sat above the old one when
		// Enter was pressed.
		function fillNewTask(richPane, previous) {
			var listItem = liAtCaret(richPane);
			if (!listItem) return;
			if (addCheckbox(listItem)) caretAfterCheckbox(listItem);
			// Enter at the START of a line puts the new line ABOVE and leaves the caret on the old
			// one, so the new line is whatever sits between `previous` and the caret's li.
			var lineAbove = listItem.previousElementSibling;
			if (lineAbove && lineAbove !== previous && lineAbove.tagName === 'LI') addCheckbox(lineAbove);
			markEdited(richPane);
		}

		function removeCheckbox(listItem) {
			var box = checkboxOf(listItem);
			if (!box) return;
			var following = box.nextSibling;
			box.remove();
			var loneSpace =
				following && following.nodeType === 3 && /^[ \u00a0]$/.test(following.textContent);
			if (loneSpace) following.remove();
		}

		// Enter on an empty task: the checkbox goes, then a nested item moves out a level and a
		// top-level item turns into a normal paragraph. True means handled (browser Enter blocked).
		function exitList(listItem) {
			removeCheckbox(listItem);
			listItem.classList.remove('task-item', 'task-done');
			if (!listItem.firstChild) listItem.appendChild(document.createElement('br'));
			caretAtStart(listItem);
			if (outdentLi(listItem)) return true;
			var parentList = listItem.parentNode;
			var numbered = parentList && parentList.tagName === 'OL';
			try {
				document.execCommand(numbered ? 'insertOrderedList' : 'insertUnorderedList');
			} catch {}
			return true;
		}

		// The last child of `owner` when it is a list of the given tag, otherwise a new one appended.
		function nestedListIn(owner, tagName) {
			var nested = owner.lastElementChild;
			if (isList(nested) && nested.tagName === tagName) return nested;
			nested = document.createElement(tagName);
			owner.appendChild(nested);
			return nested;
		}

		// Tab in an li nests it inside the li above by hand: execCommand indent puts the <ul> beside
		// the <li>, which Turndown does not read as nesting.
		function indentLi(listItem) {
			var prevItem = listItem.previousElementSibling;
			var parentList = listItem.parentNode;
			if (!prevItem || prevItem.tagName !== 'LI' || !isList(parentList)) return false;
			var saved = rememberCaret();
			nestedListIn(prevItem, parentList.tagName).appendChild(listItem);
			restoreCaret(saved);
			return true;
		}

		// Shift+Tab: move the li out a level, right after its parent li. The items after it in the
		// same nested list come along as its own children, so the order from top to bottom holds.
		function outdentLi(listItem) {
			var parentList = listItem.parentNode;
			var outerItem = parentList && parentList.parentNode;
			if (!isList(parentList) || !outerItem || outerItem.tagName !== 'LI') return false;
			var saved = rememberCaret();
			if (listItem.nextElementSibling) {
				var adopted = nestedListIn(listItem, parentList.tagName);
				while (listItem.nextSibling) adopted.appendChild(listItem.nextSibling);
			}
			outerItem.parentNode.insertBefore(listItem, outerItem.nextSibling);
			if (!parentList.firstElementChild) parentList.remove();
			restoreCaret(saved);
			return true;
		}

		// Keys that belong to someone else right now: an IME (Vietnamese typing) still composing,
		// or the "/" menu or the task suggestion menu being open.
		function yieldKey(ev) {
			if (ev.isComposing || ev.keyCode === 229) return true;
			return Boolean(popup || document.querySelector('.ts-pop'));
		}

		function enterInSource(ev, sourceArea) {
			if (!sourceArea || sourceArea.selectionStart !== sourceArea.selectionEnd) return;
			var edit = continueList(sourceArea.value, sourceArea.selectionStart);
			if (!edit) return;
			ev.preventDefault();
			editTextarea(sourceArea, edit);
		}

		document.addEventListener(
			'keydown',
			function (ev) {
				if (ev.key !== 'Enter' || ev.defaultPrevented) return;
				var withModifier = ev.shiftKey || ev.ctrlKey || ev.metaKey || ev.altKey;
				if (ev.isComposing || ev.keyCode === 229 || withModifier) return;
				if (popup || document.querySelector('.ts-pop')) return;
				var editCtx = editorContext(ev.target);
				if (!editCtx) return;
				if (editCtx.mode() === 'source') {
					enterInSource(ev, editCtx.ta);
					return;
				}
				var selection = window.getSelection();
				if (!selection || !selection.isCollapsed) return;
				var listItem = liAtCaret(editCtx.wys);
				// Bullets and numbers are continued by Chromium itself.
				if (!listItem || !listItem.classList.contains('task-item')) return;
				if (liIsEmpty(listItem)) {
					if (exitList(listItem)) {
						ev.preventDefault();
						markEdited(editCtx.wys);
					}
					return;
				}
				var previous = listItem.previousElementSibling;
				var richPane = editCtx.wys;
				setTimeout(function () {
					fillNewTask(richPane, previous);
				}, 0);
			},
			true,
		);

		document.addEventListener(
			'keydown',
			function (ev) {
				if (ev.key !== 'Tab' || ev.defaultPrevented) return;
				if (ev.ctrlKey || ev.metaKey || ev.altKey || yieldKey(ev)) return;
				var editCtx = editorContext(ev.target);
				if (!editCtx) return;
				if (editCtx.mode() === 'source') {
					var sourceArea = editCtx.ta;
					if (!sourceArea) return;
					// Swallow Tab even with nothing to outdent; otherwise focus leaves the editor.
					ev.preventDefault();
					var edit = indentLines(
						sourceArea.value,
						sourceArea.selectionStart,
						sourceArea.selectionEnd,
						ev.shiftKey,
					);
					if (edit) editTextarea(sourceArea, edit);
					return;
				}
				var listItem = liAtCaret(editCtx.wys);
				if (listItem) {
					ev.preventDefault();
					var moved = ev.shiftKey ? outdentLi(listItem) : indentLi(listItem);
					if (moved) markEdited(editCtx.wys);
					return;
				}
				if (ev.shiftKey) return;
				// Outside a list Tab inserts nothing (non-breaking spaces would land in the saved
				// markdown as invisible characters); swallowing it keeps focus in the editor.
				ev.preventDefault();
			},
			true,
		);

		// The paragraph the caret is in, when it may become a list: a plain P, or a DIV without a
		// class (DIVs with a class are special blocks such as frontmatter or code).
		function plainParagraphAtCaret(richPane, selection) {
			var node = selection.anchorNode;
			var elem = node && (node.nodeType === 1 ? node : node.parentElement);
			if (!elem || !richPane.contains(elem) || elem.closest('li,pre,code,blockquote')) return null;
			var block = elem.closest('p,div,h1,h2,h3,h4,h5,h6');
			if (!block || block === richPane || !/^(P|DIV)$/.test(block.tagName)) return null;
			if (block.tagName === 'DIV' && block.className) return null;
			return block;
		}

		// "- ", "* " or "1. " typed at the start of a render-pane paragraph becomes a real list.
		// Otherwise the paragraph keeps the literal "- ", Turndown saves it as "\- " and Enter cannot
		// continue it.
		document.addEventListener('keyup', function (ev) {
			if (ev.key !== ' ' || ev.isComposing) return;
			var editCtx = editorContext(ev.target);
			if (!editCtx || editCtx.mode() !== 'wys') return;
			var selection = window.getSelection();
			if (!selection || !selection.rangeCount || !selection.isCollapsed) return;
			var block = plainParagraphAtCaret(editCtx.wys, selection);
			if (!block) return;
			var marker = typedListMarker(block.textContent);
			if (!marker) return;
			block.innerHTML = '<br>';
			try {
				var range = document.createRange();
				range.setStart(block, 0);
				range.collapse(true);
				selection.removeAllRanges();
				selection.addRange(range);
			} catch {}
			try {
				document.execCommand(marker.kind === 'ol' ? 'insertOrderedList' : 'insertUnorderedList');
			} catch {}
			if (marker.kind === 'ol' && marker.start !== 1) {
				var listItem = liAtCaret(editCtx.wys);
				var ol = listItem && listItem.parentNode;
				if (ol && ol.tagName === 'OL') ol.setAttribute('start', String(marker.start));
			}
			markEdited(editCtx.wys);
		});

		window.NaotaEditorCmds = api;
	}

	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
