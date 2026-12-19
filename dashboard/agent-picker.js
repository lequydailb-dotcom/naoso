/* agent-picker.js: a searchable replacement for the agent <select>.

   The agent choice used to be a plain <select> whose options read "name - long description". It opened as a wall
   of cut-off lines and offered no search. This module upgrades such a <select> in place:

   - the <select> stays in the page (hidden) and keeps being the source of truth, so anything reading `.value` or
     listening for `change` works unchanged;
   - a button shows the chosen agent's name plus a muted one-line description;
   - the button opens a popover (desktop) or a bottom sheet (phone) with a search box over name, slug and
     description, ignoring case and Vietnamese diacritics;
   - keyboard: arrows move, Enter picks, Escape closes; clicking outside closes too.

   An <option> may carry `data-name` (the full name) and `data-desc` (the full description); without them the option
   text serves as the name. Usage:

       NaotaAgentPicker.enhance(selectEl, { title: t("ap.title"), placeholder: t("ap.search_ph") });

   fold, itemsFrom, filterItems, rowsHtml and choose touch no DOM of their own, and tests/js/test_agent_picker.js
   runs them inside a vm. */
(function () {
	'use strict';

	var host = typeof window !== 'undefined' ? window : {};
	var PHONE_QUERY = '(max-width: 640px)';
	var PAGE_STEP = 6;
	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function asText(value) {
		return String(value == null ? '' : value);
	}

	// A translated string, with {name} slots filled from `vars`; unknown slots stay as written.
	function translate(key, vars) {
		var text = host.t ? host.t(key, vars) : key;
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, function (slot, name) {
			return Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : slot;
		});
	}

	function esc(value) {
		return asText(value).replace(/[&<>"']/g, function (ch) {
			return HTML_ESCAPES[ch];
		});
	}

	function icon(name) {
		return host.ic ? host.ic(name) : '';
	}

	// Lowercased, accents removed via NFD, whitespace collapsed. The Vietnamese d with stroke is a letter of its
	// own rather than a combining mark, so it is mapped to d by hand; that way "dao dien" finds the accented words.
	function fold(value) {
		var text = asText(value);
		if (text.normalize) text = text.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
		text = text.replace(/\u0111/g, 'd').replace(/\u0110/g, 'D');
		return text.toLowerCase().replace(/\s+/g, ' ').trim();
	}

	// One entry per <option>: { value, name, desc, disabled }.
	function itemsFrom(selectEl) {
		var options = (selectEl && selectEl.options) || [];
		var items = [];
		for (var n = 0; n < options.length; n++) {
			var option = options[n];
			var data = option.dataset || {};
			var shownName = data.name || option.textContent || option.text || option.value || '';
			items.push({
				value: asText(option.value),
				name: String(shownName).trim(),
				desc: String(data.desc || '').trim(),
				disabled: !!option.disabled,
			});
		}
		return items;
	}

	function containsAll(haystack, words) {
		for (var n = 0; n < words.length; n++) {
			if (haystack.indexOf(words[n]) === -1) return false;
		}
		return true;
	}

	// Each word of the query has to occur in the name, the slug (value) or the description. Entries whose NAME holds
	// all the words are listed first; everything else keeps its original order.
	function filterItems(entries, text) {
		var words = fold(text)
			.split(' ')
			.filter(function (word) {
				return word !== '';
			});
		if (words.length === 0) return entries.slice();
		var byName = [];
		var byOther = [];
		entries.forEach(function (item) {
			var folded = fold(item.name);
			var searchable = [
				folded,
				fold(item.value),
				fold(item.value.replace(/[-_]+/g, ' ')),
				fold(item.desc),
			].join(' ');
			if (!containsAll(searchable, words)) return;
			if (containsAll(folded, words)) byName.push(item);
			else byOther.push(item);
		});
		return byName.concat(byOther);
	}

	function rowHtml(item, index, selected, active, idPrefix) {
		var isChosen = item.value === selected;
		var classes = 'ap-row';
		if (isChosen) classes += ' is-sel';
		if (index === active) classes += ' is-active';
		if (item.disabled) classes += ' is-off';
		var open = [
			'<div class="' + classes + '"',
			' role="option" id="' + esc(idPrefix + '-' + index) + '"',
			' data-idx="' + index + '"',
			' aria-selected="' + String(isChosen) + '"',
			item.disabled ? ' aria-disabled="true"' : '',
			'>',
		].join('');
		var description = item.desc ? '<span class="ap-row-desc">' + esc(item.desc) + '</span>' : '';
		var text =
			'<span class="ap-row-txt"><span class="ap-row-name">' +
			esc(item.name) +
			'</span>' +
			description +
			'</span>';
		var tick = '<span class="ap-row-check">' + (isChosen ? icon('check') : '') + '</span>';
		return open + text + tick + '</div>';
	}

	function rowsHtml(entries, chosenValue, activeIndex, prefix) {
		var parts = [];
		for (var n = 0; n < entries.length; n++)
			parts.push(rowHtml(entries[n], n, chosenValue, activeIndex, prefix));
		return parts.join('');
	}

	function makeEvent(type) {
		if (typeof Event === 'function') return new Event(type, { bubbles: true });
		if (typeof document === 'undefined') return null;
		var legacy = document.createEvent('Event');
		legacy.initEvent(type, true, false);
		return legacy;
	}

	// Puts `value` into the hidden select and fires `input` then `change`, just like a real pick. True when the
	// value really changed.
	function choose(selectEl, wanted) {
		if (!selectEl) return false;
		if (String(selectEl.value) === String(wanted)) return false;
		selectEl.value = wanted;
		['input', 'change'].forEach(function (type) {
			var event = makeEvent(type);
			if (event && selectEl.dispatchEvent) selectEl.dispatchEvent(event);
		});
		return true;
	}

	/* ---- the part that needs a browser ---- */

	var popupCount = 0;
	var current = null; // the single popover that may be open

	function onPhone() {
		try {
			return host.matchMedia(PHONE_QUERY).matches;
		} catch (err) {
			return false;
		}
	}

	function quietFocus(node) {
		try {
			node.focus();
		} catch (err) {
			/* focus is best effort */
		}
	}

	function closePopup(giveFocusBack) {
		var state = current;
		if (!state) return;
		current = null;
		host.removeEventListener('resize', state.onResize);
		var parent = state.layer.parentNode;
		if (parent) parent.removeChild(state.layer);
		state.btn.setAttribute('aria-expanded', 'false');
		if (giveFocusBack) quietFocus(state.btn);
	}

	// Desktop only: puts the popover under the button, or above it when there is clearly more room up there.
	function position(state) {
		var style = state.pop.style;
		if (state.phone) {
			style.cssText = '';
			return;
		}
		var box = state.btn.getBoundingClientRect();
		var viewW = host.innerWidth;
		var viewH = host.innerHeight;
		var GAP = 6;
		var MARGIN = 8;
		var width = Math.min(Math.max(box.width, 340), viewW - MARGIN * 2);
		var spaceBelow = viewH - box.bottom - GAP - MARGIN;
		var spaceAbove = box.top - GAP - MARGIN;
		var downwards = spaceBelow >= 300 || spaceBelow >= spaceAbove;
		style.left = Math.min(Math.max(box.left, MARGIN), viewW - width - MARGIN) + 'px';
		style.width = width + 'px';
		style.maxHeight = Math.min(440, downwards ? spaceBelow : spaceAbove) + 'px';
		style.top = downwards ? box.bottom + GAP + 'px' : '';
		style.bottom = downwards ? '' : viewH - box.top + GAP + 'px';
	}

	function popupHtml(picker, id) {
		var title = esc(picker.opts.title || translate('ap.title'));
		var hint = esc(picker.opts.placeholder || translate('ap.search_ph'));
		var listId = id + '-list';
		return [
			'<div class="ap-pop" role="dialog" aria-modal="true" aria-label="' + title + '">',
			'<div class="ap-head"><span class="ap-title">' + title + '</span>',
			'<button type="button" class="ap-x" aria-label="' + esc(translate('ap.close')) + '">',
			icon('x') + '</button></div>',
			'<div class="ap-search">' + icon('search'),
			'<input type="search" class="ap-q" autocomplete="off" spellcheck="false" role="combobox"',
			' aria-expanded="true" aria-autocomplete="list" aria-controls="' + listId + '"',
			' placeholder="' + hint + '"></div>',
			'<div class="ap-list" role="listbox" id="' + listId + '"></div>',
			'<div class="ap-empty" hidden></div>',
			'</div>',
		].join('');
	}

	function rowIndex(event) {
		var row = event.target.closest && event.target.closest('.ap-row');
		return row ? +row.dataset.idx : null;
	}

	function open(picker, initial) {
		if (current) closePopup(false);
		var phone = onPhone();
		popupCount += 1;
		var id = 'ap' + popupCount;
		var layer = document.createElement('div');
		layer.className = phone ? 'ap-layer is-phone' : 'ap-layer';
		layer.innerHTML = popupHtml(picker, id);
		document.body.appendChild(layer);
		var state = {
			p: picker,
			btn: picker.btn,
			layer: layer,
			pop: layer.querySelector('.ap-pop'),
			q: layer.querySelector('.ap-q'),
			list: layer.querySelector('.ap-list'),
			empty: layer.querySelector('.ap-empty'),
			id: id,
			phone: phone,
			items: itemsFrom(picker.select),
			shown: [],
			active: -1,
		};
		var box = state.q;
		var list = state.list;
		state.onResize = function () {
			if (!state.phone) position(state);
		};
		current = state;
		picker.btn.setAttribute('aria-expanded', 'true');
		host.addEventListener('resize', state.onResize);

		// When the list first opens the chosen row is centred, so its neighbours show as well; arrow keys only
		// scroll as far as needed.
		function revealActive(centre) {
			var row = list.querySelector('.ap-row.is-active');
			if (!row) return;
			if (centre) {
				list.scrollTop = Math.max(0, row.offsetTop - (list.clientHeight - row.offsetHeight) / 2);
			} else if (row.scrollIntoView) {
				row.scrollIntoView({ block: 'nearest' });
			}
		}

		function defaultActive(chosen) {
			var found = -1;
			if (!box.value.trim()) {
				state.shown.forEach(function (item, n) {
					if (item.value === chosen) found = n;
				});
			}
			return found < 0 && state.shown.length ? 0 : found;
		}

		function redraw(keepActive) {
			state.shown = filterItems(state.items, box.value);
			var chosen = String(picker.select.value);
			if (!keepActive) state.active = defaultActive(chosen);
			var query = box.value.trim();
			var count = state.shown.length;
			list.innerHTML = rowsHtml(state.shown, chosen, state.active, id);
			state.empty.hidden = count > 0;
			state.empty.textContent = count ? '' : translate('ap.empty', { q: query });
			box.setAttribute('aria-activedescendant', state.active >= 0 ? id + '-' + state.active : '');
			revealActive(!keepActive && !query);
		}

		function moveTo(target) {
			var count = state.shown.length;
			if (!count) return;
			state.active = Math.min(count - 1, Math.max(0, target));
			var rows = list.querySelectorAll('.ap-row');
			for (var n = 0; n < rows.length; n++)
				rows[n].classList.toggle('is-active', n === state.active);
			box.setAttribute('aria-activedescendant', id + '-' + state.active);
			revealActive();
		}

		function pick(index) {
			var item = state.shown[index];
			if (!item || item.disabled) return;
			choose(picker.select, item.value);
			picker.refresh();
			closePopup(true);
		}

		var STEPS = { ArrowDown: 1, ArrowUp: -1, PageDown: PAGE_STEP, PageUp: -PAGE_STEP };

		box.addEventListener('input', function () {
			redraw(false);
		});
		box.addEventListener('keydown', function (event) {
			var key = event.key;
			if (Object.prototype.hasOwnProperty.call(STEPS, key)) {
				event.preventDefault();
				moveTo(state.active + STEPS[key]);
			} else if (key === 'Enter') {
				event.preventDefault();
				if (state.active >= 0) pick(state.active);
			} else if (key === 'Escape') {
				event.preventDefault();
				event.stopPropagation();
				closePopup(true);
			} else if (key === 'Tab') {
				closePopup(false);
			}
		});
		list.addEventListener('mousemove', function (event) {
			var index = rowIndex(event);
			if (index !== null && index !== state.active) moveTo(index);
		});
		list.addEventListener('click', function (event) {
			var index = rowIndex(event);
			if (index !== null) pick(index);
		});
		layer.querySelector('.ap-x').addEventListener('click', function () {
			closePopup(true);
		});
		// Pressing the layer itself (outside the panel) closes. It listens to mousedown, so a drag that merely ends
		// outside does not count.
		layer.addEventListener('mousedown', function (event) {
			if (event.target !== layer) return;
			event.preventDefault();
			closePopup(true);
		});
		layer.addEventListener('keydown', function (event) {
			if (event.key !== 'Escape') return;
			event.preventDefault();
			event.stopPropagation();
			closePopup(true);
		});

		if (initial) box.value = initial;
		position(state);
		redraw(false);
		// Focus the search box on desktop only. On a phone it would raise the keyboard over half the list before
		// the owner had even looked at it; the sheet still handles Escape and the close button.
		if (phone && !initial) {
			try {
				state.pop.setAttribute('tabindex', '-1');
				state.pop.focus();
			} catch (err) {
				/* focus is best effort */
			}
		} else {
			quietFocus(box);
		}
	}

	function buttonHtml(entry, name, showDesc) {
		var withDesc = entry && entry.desc && showDesc !== false;
		var desc = withDesc ? '<span class="ap-btn-desc">' + esc(entry.desc) + '</span>' : '';
		var label =
			'<span class="ap-btn-txt"><span class="ap-btn-name">' +
			esc(name) +
			'</span>' +
			desc +
			'</span>';
		return label + '<span class="ap-btn-chev">' + icon('chevron-down') + '</span>';
	}

	// Typing a printable letter on the closed button starts a search with that letter.
	function startsSearch(event) {
		var key = event.key;
		var modified = event.ctrlKey || event.metaKey || event.altKey;
		return !!key && key.length === 1 && key !== ' ' && !modified;
	}

	function enhance(selectEl, options) {
		if (!selectEl || typeof document === 'undefined') return null;
		var existing = selectEl._agentPicker;
		if (existing) {
			existing.refresh();
			return existing;
		}
		var settings = options || {};
		var wrap = document.createElement('div');
		wrap.className = settings.className ? 'agent-picker ' + settings.className : 'agent-picker';
		var btn = document.createElement('button');
		btn.type = 'button';
		btn.className = 'ap-btn';
		btn.setAttribute('aria-haspopup', 'dialog');
		btn.setAttribute('aria-expanded', 'false');
		if (selectEl.id) btn.id = selectEl.id + 'Btn';
		var ariaLabel = selectEl.getAttribute('aria-label');
		selectEl.parentNode.insertBefore(wrap, selectEl);
		wrap.appendChild(btn);
		// Still in the page, so lookups by #id or .class keep finding it.
		wrap.appendChild(selectEl);
		selectEl.hidden = true;
		selectEl.classList.add('ap-native');
		selectEl.setAttribute('tabindex', '-1');
		selectEl.setAttribute('aria-hidden', 'true');
		// A <label for="select"> would now point at a hidden control, so it is moved onto the button.
		var forLabel = selectEl.id ? document.querySelector('label[for="' + selectEl.id + '"]') : null;
		if (forLabel) forLabel.setAttribute('for', btn.id);

		var picker = { select: selectEl, btn: btn, wrap: wrap, opts: settings };
		picker.refresh = function () {
			var wanted = String(selectEl.value);
			var entry = null;
			itemsFrom(selectEl).some(function (item) {
				if (item.value !== wanted) return false;
				entry = item;
				return true;
			});
			var name = entry ? entry.name : translate('ap.none');
			btn.innerHTML = buttonHtml(entry, name, settings.showDesc);
			btn.title = entry && entry.desc ? entry.name + ': ' + entry.desc : name;
			if (ariaLabel) btn.setAttribute('aria-label', ariaLabel + ': ' + name);
			btn.disabled = !!selectEl.disabled;
		};
		picker.open = function (query) {
			open(picker, query);
		};
		picker.close = function () {
			closePopup(false);
		};

		btn.addEventListener('click', function () {
			if (current && current.p === picker) closePopup(true);
			else open(picker, '');
		});
		btn.addEventListener('keydown', function (event) {
			var arrow = event.key === 'ArrowDown' || event.key === 'ArrowUp';
			if (!arrow && !startsSearch(event)) return;
			event.preventDefault();
			open(picker, arrow ? '' : event.key);
		});
		selectEl.addEventListener('change', picker.refresh);
		// Code that rebuilds the options, or flips `selected`, keeps the button in step without knowing about it.
		if (typeof MutationObserver === 'function') {
			var watcher = new MutationObserver(picker.refresh);
			watcher.observe(selectEl, {
				childList: true,
				subtree: true,
				attributes: true,
				attributeFilter: ['selected', 'disabled', 'data-name', 'data-desc'],
			});
		}
		selectEl._agentPicker = picker;
		picker.refresh();
		return picker;
	}

	var exported = {
		enhance: enhance,
		close: closePopup,
		fold: fold,
		itemsFrom: itemsFrom,
		filterItems: filterItems,
		rowsHtml: rowsHtml,
		choose: choose,
	};
	host.NaotaAgentPicker = exported;
	if (typeof module !== 'undefined' && module.exports) module.exports = exported;
})();
