/* task-suggest.js: a small obsidian-tasks style helper for the Naota editor. It works inside the
   editable rendered view (.ne-wys), both in the tree editor and in the edit frame opened from chat.

   1) Typing "- [ ]" at the start of a plain line and pressing Space turns it into a real
      checkbox task.
   2) Pressing Space at the END of a task line opens a SHORT menu (six entries, far fewer than
      Obsidian): due date, scheduled date, start date, and high / medium / low priority.
   3) A date entry opens a second list: Today / Tomorrow / Weekend / Next week / Pick a date...,
      and the marker plus the date (for example "📅 2026-07-28 ") is typed at the caret.
      Esc closes the menu; typing anything else closes it too.

   The markers follow the obsidian-tasks syntax, so dataview/tasks blocks and the server read
   them. No em dash anywhere in this file. */
(function () {
	'use strict';

	// Two environments: the browser, and node when a test requires this file. Node has no
	// window, hence no ic(); an empty string keeps the pure logic testable without the icon layer.
	var ic =
		typeof window !== 'undefined' && window.ic
			? window.ic
			: function () {
					return '';
				};

	// Labels come from the dictionary: window.t in the browser (i18n/index.js loads first), the
	// vi.json file under node, so the node build still shows real words instead of bare keys.
	function tw(key) {
		if (typeof window !== 'undefined' && window.t) return window.t(key);
		try {
			return require('./i18n/vi.json')[key] || key;
		} catch (err) {
			return key;
		}
	}

	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function esc(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return HTML_ENTITIES[ch];
		});
	}

	// contenteditable hands out non-breaking spaces; the checks below want ordinary ones.
	var NBSP = /\u00a0/g;

	function plainSpaces(text) {
		return text.replace(NBSP, ' ');
	}

	function twoDigits(n) {
		return n < 10 ? '0' + n : String(n);
	}

	function isoDay(day) {
		return [day.getFullYear(), twoDigits(day.getMonth() + 1), twoDigits(day.getDate())].join('-');
	}

	function shiftDays(day, count) {
		var moved = new Date(day.getTime());
		moved.setDate(moved.getDate() + count);
		return moved;
	}

	// Days from `today` to the next `weekday` (0 = Sunday): 1 to 7, never 0, so standing on that
	// weekday points at the following week.
	function daysUntil(weekday, today) {
		var gap = (weekday - today.getDay() + 7) % 7;
		return gap === 0 ? 7 : gap;
	}

	// Date choices (pure, tested): the NEXT Saturday and the NEXT Monday ahead.
	function tsDateOptions(now) {
		var today = now || new Date();
		return [
			{ label: tw('cs.uz_today'), date: isoDay(today) },
			{ label: tw('tsug.ngay_mai'), date: isoDay(shiftDays(today, 1)) },
			{ label: tw('tsug.cuoi_tuan'), date: isoDay(shiftDays(today, daysUntil(6, today))) },
			{ label: tw('tsug.tuan_sau'), date: isoDay(shiftDays(today, daysUntil(1, today))) },
			{ label: tw('tsug.chon_ngay'), pick: true },
		];
	}

	var BARE_TASK_LINE = /^\s*[-*+]\s+\[(?: |x|X)?\]\s*$/;

	// Is the line just typed an empty "- [ ]" / "- [x]" task frame and nothing else?
	function tsTaskStart(text) {
		var line = text == null ? '' : String(text);
		return BARE_TASK_LINE.test(plainSpaces(line));
	}

	// Each entry carries two different things that must not be mixed up:
	//   menuIcon      a Lucide icon name, only DRAWN in the menu;
	//   token / text  the real characters written into the .md file. They are Obsidian Tasks
	//                 syntax and must stay these emoji, or Obsidian stops reading them and
	//                 test_dataview_tasks.py fails.
	// A function, not a constant: the labels are looked up each time the menu opens, because the
	// person may switch language without reloading the page.
	function menuEntries() {
		return [
			{ menuIcon: 'calendar', label: tw('tsug.han_chot'), kind: 'date', token: '📅' },
			{ menuIcon: 'hourglass', label: tw('tsug.ngay_du_kien'), kind: 'date', token: '⏳' },
			{ menuIcon: 'plane-takeoff', label: tw('tsug.ngay_bat_dau'), kind: 'date', token: '🛫' },
			{ menuIcon: 'chevrons-up', label: tw('tsug.uu_tien_cao'), kind: 'insert', text: '⏫ ' },
			{ menuIcon: 'chevron-up', label: tw('tsug.uu_tien_vua'), kind: 'insert', text: '🔼 ' },
			{ menuIcon: 'chevron-down', label: tw('tsug.uu_tien_thap'), kind: 'insert', text: '🔽 ' },
		];
	}

	// Everything below needs a page.
	if (typeof document !== 'undefined') {
		var popup = null;
		var entries = [];
		var active = 0;
		var stage = 'main';
		var marker = '';
		var keptRange = null;
		var CHECKBOX = '<input type="checkbox" class="md-cb" contenteditable="false"> ';
		var CHECKBOX_DONE = CHECKBOX.replace('> ', ' checked> ');

		function hideMenu() {
			if (popup) {
				popup.remove();
				popup = null;
			}
			stage = 'main';
			marker = '';
			keptRange = null;
		}

		function entryHtml(entry, index) {
			var classes = index === active ? 'ts-item sel' : 'ts-item';
			var icon = entry.menuIcon ? '<span class="ts-ic">' + ic(entry.menuIcon) + '</span>' : '';
			var when = entry.date ? ' <span class="ts-date">' + esc(entry.date) + '</span>' : '';
			return (
				'<div class="' +
				classes +
				'" data-i="' +
				index +
				'">' +
				icon +
				esc(entry.label) +
				when +
				'</div>'
			);
		}

		function drawMenu() {
			popup.innerHTML = entries.map(entryHtml).join('');
		}

		function buildPopup() {
			var box = document.createElement('div');
			box.className = 'ts-pop';
			document.body.appendChild(box);
			box.addEventListener('mousedown', function (e) {
				// Keep the caret in the editor, except when the date input is being used.
				if (!e.target.closest('.ts-datein')) e.preventDefault();
			});
			box.addEventListener('click', function (e) {
				var row = e.target.closest('.ts-item');
				if (row) choose(Number(row.dataset.i));
			});
			return box;
		}

		// Where the caret is on screen. A caret in an empty node reports a zero box, so the
		// enclosing element's box is used instead.
		function caretPoint(selection) {
			var box = selection.getRangeAt(0).getBoundingClientRect();
			var point = { left: box.left || 0, top: box.bottom || 0 };
			if (point.left || point.top || !selection.anchorNode) return point;
			var anchor = selection.anchorNode;
			var holder = anchor.nodeType === 1 ? anchor : anchor.parentElement;
			if (holder && holder.getBoundingClientRect) {
				var outer = holder.getBoundingClientRect();
				point.left = outer.left;
				point.top = outer.bottom;
			}
			return point;
		}

		function showMenu(list) {
			entries = list;
			active = 0;
			if (!popup) popup = buildPopup();
			drawMenu();
			var selection = window.getSelection();
			if (!selection || !selection.rangeCount) return;
			var point = caretPoint(selection);
			var left = Math.min(point.left, window.innerWidth - 270);
			popup.style.left = Math.max(8, left) + 'px';
			popup.style.top = Math.min(point.top + 4, window.innerHeight - 250) + 'px';
		}

		function insertText(text) {
			try {
				document.execCommand('insertText', false, text);
			} catch (err) {
				// Nothing to do: the browser refused the edit.
			}
		}

		function putCaretBack() {
			if (!keptRange) return;
			try {
				var selection = window.getSelection();
				selection.removeAllRanges();
				selection.addRange(keptRange);
			} catch (err) {
				// The saved range no longer fits the document; leave the caret alone.
			}
		}

		function writeDated(day) {
			insertText(marker + ' ' + day + ' ');
		}

		function choose(index) {
			var entry = entries[index];
			if (!entry) return;
			if (stage !== 'main') {
				if (entry.pick) {
					askForDate();
					return;
				}
				writeDated(entry.date);
				hideMenu();
				return;
			}
			if (entry.kind === 'insert') {
				insertText(entry.text);
				hideMenu();
				return;
			}
			marker = entry.token;
			stage = 'date';
			showMenu(tsDateOptions());
		}

		function askForDate() {
			try {
				keptRange = window.getSelection().getRangeAt(0).cloneRange();
			} catch (err) {
				keptRange = null;
			}
			popup.innerHTML = '<input type="date" class="ts-datein">';
			var field = popup.querySelector('input');
			field.addEventListener('change', function () {
				var picked = field.value;
				putCaretBack();
				if (picked) writeDated(picked);
				hideMenu();
			});
			field.addEventListener('keydown', function (e) {
				if (e.key !== 'Escape') return;
				e.stopPropagation();
				putCaretBack();
				hideMenu();
			});
			setTimeout(function () {
				try {
					field.focus();
					if (field.showPicker) field.showPicker();
				} catch (err) {
					// showPicker needs a user gesture in some browsers; focus alone is fine.
				}
			}, 0);
		}

		function caretToEnd(el) {
			var range = document.createRange();
			range.selectNodeContents(el);
			range.collapse(false);
			var selection = window.getSelection();
			selection.removeAllRanges();
			selection.addRange(range);
		}

		// True when only whitespace follows the caret inside this list item.
		function caretAtEnd(item, selection) {
			try {
				var rest = document.createRange();
				rest.selectNodeContents(item);
				rest.setStart(selection.anchorNode, selection.anchorOffset);
				return plainSpaces(rest.toString()).trim() === '';
			} catch (err) {
				return false;
			}
		}

		function fillAsTask(item, checked) {
			item.innerHTML = checked ? CHECKBOX_DONE : CHECKBOX;
			caretToEnd(item);
		}

		function blockToTask(block, checked) {
			var list = document.createElement('ul');
			var item = document.createElement('li');
			item.className = checked ? 'task-item task-done' : 'task-item';
			list.appendChild(item);
			block.replaceWith(list);
			fillAsTask(item, checked);
		}

		function itemToTask(item, checked) {
			item.classList.add('task-item');
			fillAsTask(item, checked);
		}

		function elementOf(node) {
			if (!node) return null;
			return node.nodeType === 1 ? node : node.parentElement;
		}

		// Space in the editor: (a) a bare "- [ ]" becomes a real task; (b) at the end of a task
		// line the suggestion menu opens.
		document.addEventListener('keyup', function (e) {
			if (e.key !== ' ') return;
			var target = e.target;
			var editor = target && target.closest ? target.closest('.ne-wys') : null;
			if (!editor) return;
			var selection = window.getSelection();
			if (!selection || !selection.rangeCount || !selection.isCollapsed) return;
			var here = elementOf(selection.anchorNode);
			if (!here || !editor.contains(here)) return;
			var item = here.closest ? here.closest('li') : null;
			if (item && item.classList.contains('task-item')) {
				if (caretAtEnd(item, selection)) {
					stage = 'main';
					showMenu(menuEntries());
				}
				return;
			}
			var block = item;
			if (!block && here.closest) block = here.closest('p,div,h1,h2,h3,h4,h5,h6');
			if (!block || block === editor || block.classList.contains('ne-wys')) return;
			var line = plainSpaces(block.textContent || '');
			if (!item) {
				if (tsTaskStart(line)) blockToTask(block, /\[[xX]\]/.test(line));
				return;
			}
			// A plain bullet: typing "[ ]" then Space turns that item into a task.
			if (/^\s*\[(?: |x|X)?\]\s*$/.test(line)) itemToTask(item, /[xX]/.test(line));
		});

		function swallow(e) {
			e.preventDefault();
			e.stopImmediatePropagation();
		}

		function moveSelection(step) {
			active = (active + step + entries.length) % entries.length;
			drawMenu();
		}

		// Menu keys, in the capture phase and stopped there, so the editor never also acts on
		// Esc or Enter.
		document.addEventListener(
			'keydown',
			function (e) {
				if (!popup) return;
				// While the date input is open it handles its own keys.
				if (popup.querySelector('.ts-datein')) return;
				switch (e.key) {
					case 'ArrowDown':
						moveSelection(1);
						swallow(e);
						break;
					case 'ArrowUp':
						moveSelection(-1);
						swallow(e);
						break;
					case 'Enter':
						swallow(e);
						choose(active);
						break;
					case 'Escape':
						swallow(e);
						hideMenu();
						break;
					default:
						// Any other printable key (Space included) means the person kept typing.
						if (e.key.length === 1) hideMenu();
				}
			},
			true,
		);
		document.addEventListener('mousedown', function (e) {
			if (popup && !popup.contains(e.target)) hideMenu();
		});
		window.addEventListener(
			'scroll',
			function () {
				hideMenu();
			},
			true,
		);
	}

	if (typeof module !== 'undefined' && module.exports) {
		module.exports = { tsDateOptions: tsDateOptions, tsTaskStart: tsTaskStart };
	}
})();
