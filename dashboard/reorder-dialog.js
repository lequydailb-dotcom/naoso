/* reorder-dialog.js - the shared "Reorder" box for every list the owner sorts by hand.

   It copies the brain picker's Reorder mode (brain-picker.js: drag the handle or use the up and
   down arrows, then Done) so these lists all behave alike:
     - chat panel projects (sessions-ui.js, POST /projects/order),
     - pinned chats (sessions-ui.js, POST /sessions/pin-order),
     - Partners and Teams tags (workspace.js, teams.js, POST /ui/order).
   NaotaReorder.open({title, hint, items: [{id, label, icon}], save(ids) -> Promise<"" | error text>}).
   NaotaReorder.rank(scope, key) and sortTags(list, scope, keyOf, nameOf) read the saved tag orders
   (GET /ui/order, loaded once and refreshed after each save). Pure helpers are exported for node. */
(function (root) {
	'use strict';

	var hasOwn = Object.prototype.hasOwnProperty;

	// ---- pure helpers (run under node) ----

	// Copy of `list` with the item at `from` moved to `to` (clamped). A bad `from` changes nothing.
	function moveItem(list, from, to) {
		var copy = list.slice();
		if (from < 0 || from >= copy.length) return copy;
		var target = Math.min(copy.length - 1, Math.max(0, to));
		var picked = copy.splice(from, 1)[0];
		copy.splice(target, 0, picked);
		return copy;
	}

	// `list` ordered by the saved `order` (keys): known keys first in saved order, the rest after,
	// sorted by `nameOf` in Vietnamese collation.
	function sortBy(list, order, keyOf, nameOf) {
		var slot = {};
		(order || []).forEach(function (key, index) {
			if (!hasOwn.call(slot, key)) slot[key] = index;
		});
		function compare(a, b) {
			var keyA = keyOf(a);
			var keyB = keyOf(b);
			var savedA = hasOwn.call(slot, keyA);
			var savedB = hasOwn.call(slot, keyB);
			if (savedA && savedB) return slot[keyA] - slot[keyB];
			if (savedA !== savedB) return savedA ? -1 : 1;
			return String(nameOf(a)).localeCompare(String(nameOf(b)), 'vi');
		}
		return (list || []).slice().sort(compare);
	}

	function sameOrder(a, b) {
		var left = a || [];
		var right = b || [];
		if (left.length !== right.length) return false;
		return left.every(function (value, index) {
			return value === b[index];
		});
	}

	var savedOrders = {};

	function rank(scope, key) {
		var position = (savedOrders[scope] || []).indexOf(key);
		return position === -1 ? null : position;
	}

	function sortTags(list, scope, keyOf, nameOf) {
		return sortBy(list, savedOrders[scope] || [], keyOf, nameOf);
	}

	var api = {
		moveItem: moveItem,
		sortBy: sortBy,
		sameOrder: sameOrder,
		rank: rank,
		sortTags: sortTags,
		_setOrders: function (value) {
			savedOrders = value || {};
		},
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (!root || typeof document === 'undefined') return;
	root.NaotaReorder = api;

	function t(key, vars) {
		try {
			return root.t ? root.t(key, vars) : key;
		} catch (err) {
			return key;
		}
	}

	function icon(name) {
		try {
			return root.ic ? root.ic(name) : '';
		} catch (err) {
			return '';
		}
	}

	var HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' };

	function esc(value) {
		var text = value == null ? '' : String(value);
		return text.replace(/[&<>"]/g, function (ch) {
			return HTML_ESCAPES[ch];
		});
	}

	function announce() {
		try {
			root.dispatchEvent(
				new CustomEvent('naota:order-changed', { detail: { orders: savedOrders } }),
			);
		} catch (err) {
			/* no CustomEvent: pages simply keep their current order */
		}
	}

	// Saved tag orders, fetched once at start; pages that sort tags redraw when they change.
	function loadOrders() {
		return fetch('/ui/order', { credentials: 'same-origin' })
			.then(function (resp) {
				return resp.json().catch(function () {
					return {};
				});
			})
			.then(function (data) {
				if (!data || !data.orders) return;
				savedOrders = data.orders;
				announce();
			})
			.catch(function () {});
	}

	function saveFailed() {
		return { ok: false, d: { error: t('reorder.save_err') } };
	}

	// POST a form; resolves {ok, d} where ok needs both an HTTP success and `d.ok`.
	function post(url, body) {
		var form = new FormData();
		Object.keys(body).forEach(function (name) {
			form.append(name, body[name]);
		});
		return fetch(url, { method: 'POST', body: form, credentials: 'same-origin' })
			.then(function (resp) {
				var parsed = resp.json().catch(function () {
					return {};
				});
				return parsed.then(function (data) {
					return { ok: resp.ok && data && data.ok, d: data };
				});
			})
			.catch(saveFailed);
	}

	// Save one tag list's order: (scope, keys) -> Promise<"" | error text>.
	function saveTags(scope, keys) {
		return post('/ui/order', { scope: scope, order: JSON.stringify(keys) }).then(function (res) {
			if (!res.ok) return (res.d && res.d.error) || t('reorder.save_err');
			savedOrders[scope] = (res.d && res.d.order) || keys;
			announce();
			return '';
		});
	}

	api.load = loadOrders;
	api.saveTags = saveTags;
	api.post = post;

	// Where the dragged row lands: past the midpoint of a row above or below it.
	function dropIndex(mids, from, y) {
		var landing = from;
		for (var up = 0; up < from; up += 1) {
			if (y < mids[up]) {
				landing = up;
				break;
			}
		}
		for (var down = mids.length - 1; down > from; down -= 1) {
			if (y > mids[down]) {
				landing = down;
				break;
			}
		}
		return landing;
	}

	// Drag one ".bp-row" of `list` by its ".bp-grip": the row follows the pointer and the others
	// slide aside past their midpoint. `onDrop(from, to)` runs when it lands elsewhere, then
	// `after()` (redraw). pet-menu.js uses it too, so every hand-sorted list moves the same way.
	function dragRow(e, list, onDrop, after) {
		var grip = e.target.closest && e.target.closest('.bp-grip');
		if (!grip || !list.contains(grip)) return false;
		var dragged = grip.closest('.bp-row');
		e.preventDefault();
		var rows = Array.prototype.slice.call(list.querySelectorAll('.bp-row'));
		var from = rows.indexOf(dragged);
		var to = from;
		var startY = e.clientY;
		var mids = rows.map(function (row) {
			var rect = row.getBoundingClientRect();
			return rect.top + rect.height / 2;
		});
		var rowHeight = dragged.getBoundingClientRect().height;
		dragged.classList.add('dragging');
		try {
			grip.setPointerCapture(e.pointerId);
		} catch (err) {
			/* capture is optional */
		}

		function offsetFor(index) {
			if (from < to && index > from && index <= to) return -rowHeight;
			if (from > to && index < from && index >= to) return rowHeight;
			return 0;
		}

		function onMove(ev) {
			var dy = ev.clientY - startY;
			dragged.style.transform = 'translateY(' + dy + 'px)';
			to = dropIndex(mids, from, mids[from] + dy);
			rows.forEach(function (row, index) {
				if (row === dragged) return;
				var shift = offsetFor(index);
				row.style.transform = shift ? 'translateY(' + shift + 'px)' : '';
			});
		}

		function onEnd() {
			grip.removeEventListener('pointermove', onMove);
			grip.removeEventListener('pointerup', onEnd);
			grip.removeEventListener('pointercancel', onEnd);
			rows.forEach(function (row) {
				row.style.transform = '';
			});
			dragged.classList.remove('dragging');
			if (to !== from && onDrop) onDrop(from, to);
			if (after) after();
		}

		grip.addEventListener('pointermove', onMove);
		grip.addEventListener('pointerup', onEnd);
		grip.addEventListener('pointercancel', onEnd);
		return true;
	}
	api.dragRow = dragRow;

	// ---- the dialog ----

	function shellHtml(opts) {
		var title = esc(opts.title);
		var cancel = esc(t('reorder.cancel'));
		return (
			'<div class="mp-box ro-box" role="dialog" aria-modal="true" aria-label="' +
			title +
			'"><div class="mp-head"><div class="mp-title">' +
			title +
			'</div><button class="mp-x" type="button" data-ro-x="1" aria-label="' +
			cancel +
			'">×</button></div><div class="ro-hint">' +
			esc(opts.hint || t('reorder.hint')) +
			'</div><div class="bp-list ro-list"></div><div class="ro-err" role="status" hidden></div>' +
			'<div class="ro-foot"><button type="button" class="ws-btn" data-ro-x="1">' +
			cancel +
			'</button><button type="button" class="ws-btn primary" data-ro-done="1">' +
			esc(t('reorder.done')) +
			'</button></div></div>'
		);
	}

	function arrowHtml(step, labelKey, iconName, disabled) {
		return (
			'<button type="button" class="bp-arrow" data-move="' +
			step +
			'" aria-label="' +
			esc(t(labelKey)) +
			'"' +
			(disabled ? ' disabled' : '') +
			'>' +
			icon(iconName) +
			'</button>'
		);
	}

	function rowHtml(item, index, count) {
		var itemIcon = item.icon ? '<span class="ro-ic">' + icon(item.icon) + '</span>' : '';
		return (
			'<div class="bp-row bp-move" data-i="' +
			index +
			'"><span class="bp-grip" title="' +
			esc(t('reorder.drag')) +
			'">' +
			icon('arrow-up-down') +
			'</span>' +
			itemIcon +
			'<span class="bp-name"><span class="bp-label">' +
			esc(item.label) +
			'</span></span>' +
			arrowHtml(-1, 'reorder.up', 'arrow-up', index === 0) +
			arrowHtml(1, 'reorder.down', 'arrow-down', index === count - 1) +
			'</div>'
		);
	}

	function idsOf(items) {
		return items.map(function (item) {
			return item.id;
		});
	}

	function open(opts) {
		close();
		var items = (opts.items || []).slice();
		var initial = idsOf(items);
		var busy = false;
		var overlay = document.createElement('div');
		overlay.id = 'reorderBox';
		overlay.className = 'mp-overlay open';
		overlay.innerHTML = shellHtml(opts);
		document.body.appendChild(overlay);
		var list = overlay.querySelector('.ro-list');
		var errorBox = overlay.querySelector('.ro-err');
		var doneButton = overlay.querySelector('[data-ro-done]');

		function render() {
			list.innerHTML = items
				.map(function (item, index) {
					return rowHtml(item, index, items.length);
				})
				.join('');
		}

		function showError(text) {
			errorBox.textContent = text;
			errorBox.hidden = false;
		}

		function setBusy(flag) {
			busy = flag;
			doneButton.disabled = flag;
		}

		function finish() {
			if (busy) return;
			var ids = idsOf(items);
			if (sameOrder(ids, initial)) {
				close();
				return;
			}
			setBusy(true);
			errorBox.hidden = true;
			Promise.resolve(opts.save(ids)).then(
				function (message) {
					setBusy(false);
					if (message) showError(message);
					else close();
				},
				function () {
					setBusy(false);
					showError(t('reorder.save_err'));
				},
			);
		}

		function nudge(arrow) {
			var index = +arrow.closest('.bp-row').dataset.i;
			var step = +arrow.dataset.move;
			items = moveItem(items, index, index + step);
			render();
			// Keep focus on the same arrow of the moved row so repeated presses keep moving it.
			var selector = '.bp-row[data-i="' + (index + step) + '"] .bp-arrow[data-move="' + step + '"]';
			var sameArrow = list.querySelector(selector);
			if (sameArrow && !sameArrow.disabled) sameArrow.focus();
		}

		function closest(target, selector) {
			return target.closest ? target.closest(selector) : null;
		}

		overlay.addEventListener('click', function (e) {
			if (e.target === overlay || closest(e.target, '[data-ro-x]')) {
				close();
				return;
			}
			var arrow = closest(e.target, '.bp-arrow');
			if (arrow) {
				nudge(arrow);
				return;
			}
			if (closest(e.target, '[data-ro-done]')) finish();
		});
		overlay.addEventListener('keydown', function (e) {
			if (e.key !== 'Escape') return;
			e.stopPropagation();
			close();
		});
		// Drag by the handle with mouse, pen or finger, as in the brain picker.
		list.addEventListener('pointerdown', function (e) {
			dragRow(
				e,
				list,
				function (from, to) {
					items = moveItem(items, from, to);
				},
				render,
			);
		});

		render();
		var firstArrow = list.querySelector('.bp-arrow:not([disabled])');
		if (firstArrow) firstArrow.focus();
	}

	function close() {
		var overlay = document.getElementById('reorderBox');
		if (overlay) overlay.remove();
	}

	api.open = open;
	api.close = close;

	loadOrders();
})(typeof window !== 'undefined' ? window : null);
