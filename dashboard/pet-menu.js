/* pet-menu.js - the MASCOT MENU the owner sets up: which Naota features the pet opens, and in what order.

   The owner asked for it in these words: "Chỉ cần thêm và sắp xếp vị trí thôi là ok rồi. Và cho phần này vào
   trong phần cài đặt linh vật." The card therefore only ADDS a feature and REORDERS the list: a name, an icon or
   an action is never edited here, and there is no "back to defaults" (it would throw away what was added).
   server/pet_menu.py holds the same line and refuses a save that loses an item already saved.
   Later the same day: "kéo lên kéo xuống được chứ ko phải mũi tên". Rows move by dragging their handle with a
   mouse or a finger; from the keyboard, focus the handle and press the up or down arrow.
   Then "phần này thêm thì có nút x để xóa chứ không phải ẩn" and in the end "tắt luôn cả các chức năng mặc
   định ... bỏ luôn cái nút mắt đi và tất cả đều là nút X, có thể tắt hết sạch được luôn". So every row, the six
   defaults too, carries one X that takes it out, and the list may become empty (the pet then opens nothing).
   There is no eye button any more: whatever was taken out comes back through Add feature, and an id that an
   older save marked hidden is read as taken out.

   What lives here:
     - CATALOG, every feature the pet can open: a stable id, its i18n label, its icon, and a check giving the
       reason it cannot run at the moment. The id is what gets saved, never the visible name (names follow the
       language, and the mic's follows its state as well).
     - the store: GET / POST /pet/menu, mirrored in localStorage so the menu is right before the server replies,
       and kept the same in every window through the `storage` event. Each change fires "naota:pet-menu"; pet.js
       closes a menu that is open and builds the new one the next time.
     - the card titled "Mascot menu" under Settings > Mascot (renderSettings), holding a draft of the list and
       the Add feature, Discard and Save buttons.

   Without a menu of their own the owner gets the six defaults, as before. Pure helpers are exported for the
   node tests. This file holds no em dash. */
(function (scope) {
	'use strict';

	var DEFAULT_ITEMS = ['chat', 'agent', 'workflow', 'mic', 'pet', 'teams'];
	var STORE_KEY = 'naota.pet.menu';
	var CHANGED_EVENT = 'naota:pet-menu';
	var ENDPOINT = '/pet/menu';

	// A feature the pet runs itself: its i18n label key, the English fallback, a Lucide icon and the
	// description key. Keys stay written out whole, because the i18n scanner only finds whole keys.
	function action(id, label, fb, icon, sub) {
		return { id: id, label: label, fb: fb, icon: icon, sub: sub };
	}
	// A page of the rail. Its icon comes from NaotaNav.iconName, so it always matches the rail.
	function page(id, label, fb, sub) {
		return { id: id, label: label, fb: fb, page: true, sub: sub };
	}
	// The ids must be the same as KNOWN_ACTIONS in server/pet_menu.py (tests/js/test_pet_menu.js checks).
	var CATALOG = [
		action('chat', 'pet.menu.chat', 'Chat', 'message-circle', 'page.chat.sub'),
		action('agent', 'pet.menu.agent', 'Partners', 'bot', 'petmenu.sub.agent'),
		action('workflow', 'pet.menu.workflow', 'Workflows', 'workflow', 'petmenu.sub.workflow'),
		action('mic', 'petmenu.mic_label', 'Mic on / off', 'mic', 'petmenu.sub.mic'),
		action('pet', 'pet.menu.settings', 'Avatar settings', 'settings', 'page.pet.sub'),
		action('teams', 'pet.menu.teams', 'Team chat', 'users', 'page.teams.sub'),
		page('home', 'page.home.label', 'Graph', 'page.home.sub'),
		page('files', 'page.files.label', 'Files', 'page.files.sub'),
		page('learn', 'page.learn.label', 'Self-learning', 'page.learn.sub'),
		page('conversations', 'page.conversations.label', 'Chatbot', 'page.conversations.sub'),
		page('skills', 'page.skills.label', 'Skills', 'page.skills.sub'),
		page('plugins', 'page.plugins.label', 'Plugins', 'page.plugins.sub'),
		page('terminal', 'page.terminal.label', 'Terminal', 'page.terminal.sub'),
		page('tasks', 'page.tasks.label', 'Tasks', 'page.tasks.sub'),
		page('webhooks', 'page.webhooks.label', 'Webhooks', 'page.webhooks.sub'),
		page('mcp', 'page.mcp.label', 'Connections', 'page.mcp.sub'),
		page('packs', 'page.packs.label', 'Naota Store', 'page.packs.sub'),
		page('channels', 'page.channels.label', 'Admin channels', 'page.channels.sub'),
		page('logins', 'page.logins.label', 'Cookies', 'page.logins.sub'),
		page('models', 'page.models.label', 'Models', 'page.models.sub'),
		page('settings', 'page.settings.label', 'Settings', ''),
		page('share', 'page.share.label', 'Share links', 'page.share.sub'),
		page('account', 'page.account.label', 'Account', 'page.account.sub'),
		page('usage', 'page.usage.label', 'Usage', 'page.usage.sub'),
		page('logs', 'page.logs.label', 'Updates', 'page.logs.sub'),
	];
	var FEATURES = CATALOG.reduce(function (byId, feature) {
		byId[feature.id] = feature;
		return byId;
	}, {});

	// ---- Pure helpers, run by the node tests ----
	function moveItem(order, origin, destination) {
		var copy = order.slice();
		if (origin < 0 || origin >= copy.length) return copy;
		var slot = Math.min(Math.max(destination, 0), copy.length - 1);
		var moved = copy.splice(origin, 1)[0];
		copy.splice(slot, 0, moved);
		return copy;
	}
	function sameOrder(first, second) {
		var left = first || [];
		if (left.length !== (second || []).length) return false;
		return left.every(function (value, k) {
			return value === second[k];
		});
	}
	// Appends at the END and never twice; always a new array (unchanged content when `id` is in it).
	function addItem(order, featureId) {
		var copy = (order || []).slice();
		if (copy.indexOf(featureId) === -1) copy.push(featureId);
		return copy;
	}
	function uniqueNames(values) {
		var kept = [];
		if (!Array.isArray(values)) return kept;
		values.forEach(function (value) {
			var fresh = typeof value === 'string' && value !== '' && kept.indexOf(value) < 0;
			if (fresh) kept.push(value);
		});
		return kept;
	}
	// The server's {state, rev, items} turned into something safe: an unknown state or a broken list means default.
	function normalize(raw) {
		var given = raw && typeof raw === 'object' ? raw : {};
		var known = given.state === 'custom' || given.state === 'invalid';
		var state = known ? given.state : 'default';
		var usableRev = typeof given.rev === 'number' && given.rev >= 0;
		var items = DEFAULT_ITEMS.slice();
		if (state === 'custom') {
			// A custom menu may be EMPTY (everything taken out). Ids an older save marked hidden count as taken out.
			var dropped = Array.isArray(given.hidden) ? given.hidden : [];
			items = uniqueNames(given.items).filter(function (id) {
				return dropped.indexOf(id) < 0;
			});
		}
		return { state: state, rev: usableRev ? Math.floor(given.rev) : 0, items: items, hidden: [] };
	}
	// Lowercased with the diacritics gone, so "tro chuyen" finds "Trò chuyện".
	function fold(text) {
		var plain = String(text == null ? '' : text).toLowerCase();
		try {
			plain = plain.normalize('NFD').replace(/[\u0300-\u036f]/g, '');
		} catch (unsupported) {}
		return plain.replace(/\u0111/g, 'd').trim();
	}
	function matches(query, text) {
		var wanted = fold(query);
		return wanted === '' || fold(text).indexOf(wanted) >= 0;
	}

	var publicApi = {
		DEFAULT_ITEMS: DEFAULT_ITEMS.slice(),
		CATALOG: CATALOG,
		moveItem: moveItem,
		sameOrder: sameOrder,
		addItem: addItem,
		normalize: normalize,
		fold: fold,
		matches: matches,
		known: function (id) {
			return Boolean(FEATURES[id]);
		},
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = publicApi;
	if (!scope || typeof document === 'undefined') return;
	scope.NaotaPetMenu = publicApi;

	// ---- Small page helpers ----
	function t(key, values, fb) {
		var fallback = fb || key;
		try {
			var said = scope.t ? scope.t(key, values) : key;
			return said && said !== key ? said : fallback;
		} catch (broken) {
			return fallback;
		}
	}
	function icon(name) {
		try {
			return scope.ic ? scope.ic(name) : '';
		} catch (broken) {
			return '';
		}
	}
	var ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	function esc(text) {
		return String(text == null ? '' : text).replace(/[&<>"']/g, function (ch) {
			return ENTITIES[ch];
		});
	}
	function nav() {
		return scope.NaotaNav;
	}

	// ---- How one item looks, and whether it can run ----
	function iconName(feature) {
		var railIcon = '';
		try {
			if (feature.page && nav() && nav().iconName) railIcon = nav().iconName(feature.id) || '';
		} catch (broken) {}
		return railIcon || feature.icon || 'circle';
	}
	function micBlocked() {
		var devices = scope.navigator && scope.navigator.mediaDevices;
		var usable = devices && typeof devices.getUserMedia === 'function';
		return !usable || !document.getElementById('voiceBtn');
	}
	function pageMissing(id) {
		try {
			return Boolean(nav() && nav().has && !nav().has(id));
		} catch (broken) {
			return false;
		}
	}
	// '' when the feature can run now, otherwise why not, in the owner's language.
	function blocker(id) {
		var feature = FEATURES[id];
		if (!feature) return t('petmenu.why_gone', null, 'This feature is no longer in Naota');
		if (id === 'mic' && micBlocked()) {
			return t('petmenu.why_mic', null, 'This browser does not allow the mic here');
		}
		if (feature.page && pageMissing(id)) {
			return t('petmenu.why_page', null, 'This Naota has no such page');
		}
		return '';
	}
	function goneEntry(id) {
		return {
			id: id,
			gone: true,
			label: t('petmenu.gone_name', null, 'Feature no longer available'),
			sub: id,
			icon: icon('circle-help'),
			why: blocker(id),
		};
	}
	function labelFor(feature, ctx) {
		var named = t(feature.label, null, feature.fb);
		if (feature.id !== 'mic' || !ctx || !ctx.forMenu) return named;
		// In the pet's own menu the mic row says what pressing it will do.
		return ctx.mic
			? t('pet.menu.mic_off', null, 'Turn mic off')
			: t('pet.menu.mic_on', null, 'Turn mic on');
	}
	// {id, gone, label, sub, icon (svg), why}. `ctx.mic` means the mic is on right now.
	function describe(id, ctx) {
		var feature = FEATURES[id];
		if (!feature) return goneEntry(id);
		var label = labelFor(feature, ctx);
		var sub = feature.sub ? t(feature.sub, null, '') : '';
		return {
			id: id,
			gone: false,
			label: label,
			sub: sub === feature.sub ? '' : sub,
			icon: icon(iconName(feature)) || icon('circle'),
			why: blocker(id),
		};
	}
	publicApi.entry = describe;
	publicApi.why = blocker;

	// ---- The store ----
	var menu = normalize(null);
	var heardFromServer = false;
	try {
		var stored = JSON.parse(scope.localStorage.getItem(STORE_KEY) || 'null');
		if (stored) menu = normalize(stored);
	} catch (unreadable) {}

	function snapshot() {
		return {
			state: menu.state,
			rev: menu.rev,
			items: menu.items.slice(),
			hidden: menu.hidden.slice(),
		};
	}
	function announce(fromElsewhere) {
		try {
			var detail = { menu: snapshot(), remote: !!fromElsewhere };
			scope.dispatchEvent(new CustomEvent(CHANGED_EVENT, { detail: detail }));
		} catch (broken) {}
	}
	function differs(a, b) {
		if (a.rev !== b.rev || a.state !== b.state) return true;
		return !sameOrder(a.items, b.items) || !sameOrder(a.hidden, b.hidden);
	}
	function adopt(raw, fromElsewhere) {
		var next = normalize(raw);
		var changed = differs(next, menu);
		menu = next;
		try {
			scope.localStorage.setItem(STORE_KEY, JSON.stringify(menu));
		} catch (full) {}
		if (changed) announce(fromElsewhere);
		return changed;
	}
	// GET /pet/menu. Resolves true once the server answered, false when it did not (the cache stays in use).
	function fetchMenu() {
		function take(body) {
			if (!body || !body.menu) return false;
			heardFromServer = true;
			adopt(body.menu, false);
			return true;
		}
		return fetch(ENDPOINT, { credentials: 'same-origin' })
			.then(function (response) {
				return response.ok ? response.json() : null;
			})
			.then(take)
			.catch(function () {
				return false;
			});
	}
	function saveFailure(body) {
		return {
			ok: false,
			code: (body && body.code) || 'net',
			error: (body && body.error) || '',
			menu: body && body.menu,
		};
	}
	// POSTs the whole list, the hidden ids and the revision the edit started from. Resolves {ok, code, error}.
	function postMenu(list, fromRev, hiddenIds) {
		var form = new FormData();
		form.append('items', JSON.stringify(list));
		form.append('hidden', JSON.stringify(hiddenIds || []));
		form.append('base_rev', String(fromRev));
		function judge(response, body) {
			if (!(response.ok && body && body.ok && body.menu)) return saveFailure(body);
			adopt(body.menu, false);
			return { ok: true };
		}
		return fetch(ENDPOINT, { method: 'POST', body: form, credentials: 'same-origin' })
			.then(function (response) {
				var parsed = response.json().catch(function () {
					return {};
				});
				return parsed.then(function (body) {
					return judge(response, body);
				});
			})
			.catch(function () {
				return { ok: false, code: 'net', error: '' };
			});
	}
	// A save in another window wrote the cache; that write arrives here as a `storage` event.
	scope.addEventListener('storage', function (event) {
		if (event.key !== STORE_KEY || !event.newValue) return;
		try {
			adopt(JSON.parse(event.newValue), true);
		} catch (unreadable) {}
	});
	publicApi.current = function () {
		return menu.items.slice();
	};
	publicApi.state = snapshot;
	publicApi.load = fetchMenu;
	publicApi.save = postMenu;
	publicApi.loaded = function () {
		return heardFromServer;
	};
	// The pet's rows, in the saved order. Hidden ids and gone ones are left out (only Settings lists them).
	publicApi.menuEntries = function (ctx) {
		var context = Object.assign({ forMenu: true }, ctx || {});
		var shown = menu.items.filter(function (id) {
			return menu.hidden.indexOf(id) < 0;
		});
		return shown
			.map(function (id) {
				return describe(id, context);
			})
			.filter(function (item) {
				return !item.gone;
			});
	};

	// ---- Markup pieces ----
	function button(classes, marker, off, inside) {
		var head = '<button type="button" class="' + classes + '" ' + marker;
		return head + (off ? ' disabled' : '') + '>' + inside + '</button>';
	}
	// The icon, then the name with one optional second line under it.
	function nameBlock(svg, label, noteClass, noteText) {
		var noteHtml = noteText ? '<span class="' + noteClass + '">' + esc(noteText) + '</span>' : '';
		return (
			'<span class="ro-ic">' +
			svg +
			'</span><span class="bp-name pm-name"><span class="bp-label">' +
			esc(label) +
			'</span>' +
			noteHtml +
			'</span>'
		);
	}
	function rowSelector(index, inner) {
		return '.bp-row[data-i="' + index + '"] ' + inner;
	}

	// ---- The "Mascot menu" card of Settings > Mascot ----
	function mountCard(mount) {
		if (!mount) return;
		var saved = snapshot();
		var draft = saved.items.slice();
		var busy = false;
		var notice = null;
		var loadFailed = false;

		function edited() {
			return !sameOrder(draft, saved.items);
		}
		function startOver() {
			draft = saved.items.slice();
		}
		function locked() {
			return saved.state === 'invalid';
		}
		function changeDraft(next) {
			draft = next;
			notice = null;
		}
		function conflictNotice(text) {
			var fallback = t('petmenu.conflict', null, 'The mascot menu was changed in another window.');
			return { kind: 'err', text: text || fallback, reload: true };
		}

		function leaveWarning() {
			if (!mount.isConnected) {
				dropLeaveWarning();
				return '';
			}
			return edited() ? t('petmenu.leave', null, 'The mascot menu has unsaved changes.') : '';
		}
		function dropLeaveWarning() {
			try {
				if (scope.NaotaLeaveGuard) scope.NaotaLeaveGuard.clear(leaveWarning);
			} catch (broken) {}
		}
		try {
			if (scope.NaotaLeaveGuard) scope.NaotaLeaveGuard.set(leaveWarning);
		} catch (broken) {}

		function rowHtml(id, index) {
			var item = describe(id);
			var frozen = locked() || busy;
			var removeText = t('petmenu.remove', null, 'Remove from the menu');
			var grip =
				'<button type="button" class="bp-grip' +
				(frozen ? ' pm-nograb' : '') +
				'" data-pm-grip title="' +
				esc(t('reorder.drag')) +
				'" aria-label="' +
				esc(t('petmenu.drag_label', { name: item.label }, item.label)) +
				'"' +
				(frozen ? ' disabled' : '') +
				'>' +
				icon('arrow-up-down') +
				'</button>';
			var remover = button(
				'pm-eye pm-x',
				'data-pm-remove title="' +
					esc(removeText) +
					'" aria-label="' +
					esc(removeText + ': ' + item.label) +
					'"',
				frozen,
				icon('x'),
			);
			var opening =
				'<div class="bp-row bp-move pm-row' +
				(item.why ? ' pm-off' : '') +
				'" data-i="' +
				index +
				'" role="listitem">';
			return (
				opening + grip + nameBlock(item.icon, item.label, 'pm-why', item.why) + remover + '</div>'
			);
		}
		// Keyboard on the handle: move one row by `step` places, focus going with it.
		function nudge(index, step) {
			var target = Math.max(0, Math.min(draft.length - 1, index + step));
			if (target === index) return;
			changeDraft(moveItem(draft, index, target));
			paint(rowSelector(target, '[data-pm-grip]'));
		}
		function noticeHtml() {
			if (!notice) return '';
			var badge = notice.kind === 'ok' ? icon('circle-check') : icon('triangle-alert');
			var again = notice.reload
				? ' ' +
					button(
						'gcard-btn ghost pm-reload',
						'data-pm-reload',
						false,
						esc(t('petmenu.reload', null, 'Reload')),
					)
				: '';
			return badge + ' ' + esc(notice.text) + again;
		}
		function alertsHtml(frozen) {
			if (frozen) {
				var damaged = esc(t('petmenu.invalid', null, 'The saved menu settings are damaged.'));
				return (
					'<p class="pm-alert" role="alert">' + icon('triangle-alert') + ' ' + damaged + '</p>'
				);
			}
			if (!loadFailed) return '';
			return (
				'<p class="pm-alert">' +
				esc(t('petmenu.load_err', null, 'Could not load the saved menu.')) +
				'</p>'
			);
		}
		function listHtml(title) {
			var empty = draft.length
				? ''
				: '<p class="pm-empty">' +
					esc(t('petmenu.empty', null, 'The menu is empty: tapping the mascot opens nothing.')) +
					'</p>';
			return (
				'<div class="bp-list pm-list" role="list" aria-label="' +
				esc(title) +
				'">' +
				draft.map(rowHtml).join('') +
				empty +
				'</div>'
			);
		}
		function actionsHtml(frozen) {
			var unchanged = !edited();
			var saveLabel = busy
				? t('petmenu.saving', null, 'Saving...')
				: t('petmenu.save', null, 'Save changes');
			var parts = [
				button(
					'gcard-btn ghost',
					'data-pm-add',
					frozen || busy,
					icon('plus') + ' ' + esc(t('petmenu.add', null, 'Add feature')),
				),
				button(
					'gcard-btn ghost',
					'data-pm-cancel',
					unchanged || busy,
					esc(t('petmenu.cancel', null, 'Discard changes')),
				),
				button('gcard-btn', 'data-pm-save', unchanged || busy || frozen, esc(saveLabel)),
			];
			if (frozen)
				parts.push(
					button(
						'gcard-btn ghost',
						'data-pm-reload',
						false,
						esc(t('petmenu.reload', null, 'Reload')),
					),
				);
			return '<div class="js-actions pm-actions">' + parts.join('') + '</div>';
		}
		function focusOn(selector) {
			var found = mount.querySelector(selector);
			if (!found || found.disabled) return;
			try {
				found.focus();
			} catch (broken) {}
		}
		function paint(focusSelector) {
			var frozen = locked();
			var title = t('petmenu.title', null, 'Mascot menu');
			var count = t('petmenu.count', { n: draft.length }, draft.length + ' items');
			var head =
				'<div class="settings-card-head"><b>' +
				esc(title) +
				'</b><span class="gcard-tag">' +
				esc(count) +
				'</span></div>';
			var intro =
				'<p class="pm-desc">' +
				esc(
					t('petmenu.desc', null, 'Add and arrange the features you want to open from the mascot.'),
				) +
				'</p>';
			var status =
				'<div class="gcard-meta pm-status" role="status" aria-live="polite">' +
				noticeHtml() +
				'</div>';
			mount.innerHTML =
				'<div class="settings-card pm-card" data-pet-menu-card>' +
				head +
				intro +
				alertsHtml(frozen) +
				listHtml(title) +
				actionsHtml(frozen) +
				status +
				'</div>';
			if (focusSelector) focusOn(focusSelector);
		}

		// Read what the server holds before editing starts; a draft already being edited is never replaced.
		function reloadFromServer(force) {
			return fetchMenu().then(function (answered) {
				if (!mount.isConnected) return;
				loadFailed = !answered;
				if (force || !edited()) {
					saved = snapshot();
					startOver();
				}
				if (force) notice = null;
				paint();
			});
		}

		function removeRow(index) {
			changeDraft(
				draft.filter(function (id, at) {
					return at !== index;
				}),
			);
			var neighbour = Math.min(index, draft.length - 1);
			paint(neighbour >= 0 ? rowSelector(neighbour, '[data-pm-remove]') : '[data-pm-add]');
		}
		mount.onclick = function (event) {
			var pressed = event.target.closest && event.target.closest('button');
			if (!pressed || !mount.contains(pressed) || pressed.disabled) return;
			var has = function (marker) {
				return pressed.hasAttribute(marker);
			};
			// The handle drags; a plain click on it does nothing.
			if (has('data-pm-grip')) return;
			if (has('data-pm-remove')) return removeRow(+pressed.closest('.bp-row').dataset.i);
			if (has('data-pm-add')) return showPicker();
			if (has('data-pm-cancel')) {
				startOver();
				notice = null;
				return paint('[data-pm-add]');
			}
			if (has('data-pm-reload')) return void reloadFromServer(true);
			if (has('data-pm-save')) commit();
		};
		mount.onpointerdown = function (event) {
			var reorder = scope.NaotaReorder;
			if (locked() || busy || !reorder || !reorder.dragRow) return;
			var list = mount.querySelector('.pm-list');
			if (!list) return;
			reorder.dragRow(
				event,
				list,
				function (from, to) {
					changeDraft(moveItem(draft, from, to));
				},
				function () {
					paint();
				},
			);
		};

		// PHONE: press and hold anywhere on a row (owner: "làm chức năng nhấn giữ ở điện thoại"), then drag. A quick
		// swipe stays a scroll of the page: only a finger held still for HOLD_MS lifts the row. The handle drags at
		// once (dragRow above, pointer events); this path covers the rest of the row.
		var HOLD_MS = 350;
		var press = null;
		function middles(rows) {
			return rows.map(function (row) {
				var box = row.getBoundingClientRect();
				return box.top + box.height / 2;
			});
		}
		// The first row above that the lifted centre passed; a row below it passed wins over that.
		function dropTarget(centres, from, at) {
			var target = from;
			for (var up = 0; up < from && up < centres.length; up++) {
				if (at < centres[up]) {
					target = up;
					break;
				}
			}
			for (var down = centres.length - 1; down > from; down--) {
				if (at > centres[down]) return down;
			}
			return target;
		}
		function liftRow(lifted, startY) {
			var rows = Array.prototype.slice.call(
				mount.querySelector('.pm-list').querySelectorAll('.bp-row'),
			);
			var from = rows.indexOf(lifted);
			var to = from;
			var centres = middles(rows);
			var height = lifted.getBoundingClientRect().height;
			lifted.classList.add('dragging');
			function shiftFor(index) {
				if (from < to && index > from && index <= to) return -height;
				if (from > to && index < from && index >= to) return height;
				return 0;
			}
			return {
				follow: function (y) {
					var offset = y - startY;
					lifted.style.transform = 'translateY(' + offset + 'px)';
					to = dropTarget(centres, from, centres[from] + offset);
					rows.forEach(function (row, index) {
						if (row === lifted) return;
						var shift = shiftFor(index);
						row.style.transform = shift ? 'translateY(' + shift + 'px)' : '';
					});
				},
				drop: function () {
					rows.forEach(function (row) {
						row.style.transform = '';
					});
					lifted.classList.remove('dragging');
					if (to !== from) changeDraft(moveItem(draft, from, to));
					paint();
				},
			};
		}
		function cancelPress() {
			clearTimeout(press.timer);
			press = null;
		}
		function releasePress() {
			if (!press) return;
			clearTimeout(press.timer);
			if (press.drag) press.drag.drop();
			press = null;
		}
		function holdStarted(row) {
			if (!press || !row.isConnected) {
				press = null;
				return;
			}
			press.drag = liftRow(row, press.y0);
			try {
				if (scope.navigator && scope.navigator.vibrate) scope.navigator.vibrate(15);
			} catch (broken) {}
		}
		mount.addEventListener(
			'touchstart',
			function (event) {
				if (press || locked() || busy || event.touches.length !== 1) return;
				var row = event.target.closest && event.target.closest('.pm-row');
				if (!row || event.target.closest('button')) return;
				var finger = event.touches[0];
				press = { x0: finger.clientX, y0: finger.clientY, drag: null };
				press.timer = setTimeout(function () {
					holdStarted(row);
				}, HOLD_MS);
			},
			{ passive: true },
		);
		mount.addEventListener(
			'touchmove',
			function (event) {
				if (!press) return;
				var finger = event.touches[0];
				if (press.drag) {
					event.preventDefault();
					press.drag.follow(finger.clientY);
					return;
				}
				// The finger moved before the hold was done: that is a scroll, so the page keeps it.
				var travelled = Math.abs(finger.clientY - press.y0) + Math.abs(finger.clientX - press.x0);
				if (travelled > 10) cancelPress();
			},
			{ passive: false },
		);
		mount.addEventListener('touchend', releasePress);
		mount.addEventListener('touchcancel', releasePress);
		// A long press must not bring up the phone's copy / look-up menu over the row being dragged.
		mount.addEventListener('contextmenu', function (event) {
			if (event.target.closest && event.target.closest('.pm-row')) event.preventDefault();
		});

		mount.onkeydown = function (event) {
			var grip = event.target && event.target.closest && event.target.closest('[data-pm-grip]');
			var arrow = event.key === 'ArrowUp' || event.key === 'ArrowDown';
			if (!grip || grip.disabled || !arrow) return;
			event.preventDefault();
			nudge(+grip.closest('.bp-row').dataset.i, event.key === 'ArrowUp' ? -1 : 1);
		};

		function settleSave(result) {
			if (result.ok) {
				saved = snapshot();
				startOver();
				notice = { kind: 'ok', text: t('petmenu.saved', null, 'Mascot menu updated') };
			} else if (result.code === 'conflict' || result.code === 'invalid_saved') {
				// The draft stays on screen and the owner chooses to reload: nothing of theirs is dropped silently.
				notice = conflictNotice(result.error);
			} else {
				var retry = t('petmenu.save_err', null, 'Not saved yet. Please try again.');
				notice = { kind: 'err', text: result.error || retry };
			}
			paint(result.ok ? '[data-pm-add]' : '[data-pm-save]');
		}
		function commit() {
			if (busy || !edited() || locked()) return;
			busy = true;
			notice = null;
			paint();
			postMenu(draft.slice(), saved.rev, []).then(function (result) {
				busy = false;
				if (mount.isConnected) settleSave(result);
			});
		}

		// A newer menu was saved in some other window while this card is showing.
		function onRemote(event) {
			if (!mount.isConnected) {
				scope.removeEventListener(CHANGED_EVENT, onRemote);
				return;
			}
			if (!event.detail || !event.detail.remote || busy) return;
			if (edited()) {
				notice = conflictNotice('');
			} else {
				saved = snapshot();
				startOver();
				notice = null;
			}
			paint();
		}
		scope.addEventListener(CHANGED_EVENT, onRemote);

		// ---- Add feature: the catalog plus a search box; what is in already says so, what cannot run says why ----
		function optionHtml(feature) {
			var item = describe(feature.id);
			var added = draft.indexOf(feature.id) >= 0;
			var off = added || !!item.why;
			var tag = added ? t('petmenu.added', null, 'Added') : item.why;
			var opening =
				'<button type="button" class="bp-row pm-opt' +
				(off ? ' pm-off' : '') +
				'" role="listitem" data-pm-pick="' +
				esc(feature.id) +
				'"' +
				(off ? ' disabled aria-disabled="true"' : '') +
				'>';
			var badge = tag ? '<span class="pm-tag">' + esc(tag) + '</span>' : '';
			return opening + nameBlock(item.icon, item.label, 'pm-sub', item.sub) + badge + '</button>';
		}
		function pickerHtml(title) {
			var search = esc(t('petmenu.search', null, 'Search by name'));
			return [
				'<div class="mp-box ro-box pm-pick" role="dialog" aria-modal="true" aria-label="' +
					esc(title) +
					'">',
				'<div class="mp-head"><div class="mp-title">' + esc(title) + '</div>',
				'<button class="mp-x" type="button" data-pm-x aria-label="' +
					esc(t('petmenu.close', null, 'Close')) +
					'">×</button></div>',
				'<div class="pm-search"><input type="search" class="js-input" data-pm-q autocomplete="off" spellcheck="false" placeholder="' +
					search +
					'" aria-label="' +
					search +
					'"></div>',
				'<div class="ro-list pm-pick-list" role="list"></div>',
				'</div>',
			].join('');
		}
		function pickable(id) {
			return Boolean(FEATURES[id]) && !blocker(id) && draft.indexOf(id) < 0;
		}
		function showPicker() {
			hidePicker();
			var overlay = document.createElement('div');
			overlay.id = 'petMenuPick';
			overlay.className = 'mp-overlay open';
			overlay.innerHTML = pickerHtml(t('petmenu.add', null, 'Add feature'));
			document.body.appendChild(overlay);
			var list = overlay.querySelector('.pm-pick-list');
			var query = overlay.querySelector('[data-pm-q]');
			function refill() {
				var found = CATALOG.filter(function (feature) {
					var item = describe(feature.id);
					return matches(query.value, item.label + ' ' + item.sub);
				});
				list.innerHTML = found.length
					? found.map(optionHtml).join('')
					: '<div class="pm-empty">' + esc(t('petmenu.none', null, 'No feature found')) + '</div>';
			}
			refill();
			query.addEventListener('input', refill);
			overlay.addEventListener('click', function (event) {
				var closer = event.target.closest && event.target.closest('[data-pm-x]');
				if (event.target === overlay || closer) return hidePicker(true);
				var choice = event.target.closest && event.target.closest('[data-pm-pick]');
				if (!choice || choice.disabled) return;
				var id = choice.getAttribute('data-pm-pick');
				if (!pickable(id)) return;
				changeDraft(addItem(draft, id));
				hidePicker();
				paint(rowSelector(draft.length - 1, '.bp-arrow[data-move="-1"]'));
			});
			overlay.addEventListener('keydown', function (event) {
				if (event.key !== 'Escape') return;
				event.stopPropagation();
				hidePicker(true);
			});
			try {
				query.focus();
			} catch (broken) {}
		}
		function hidePicker(backToAdd) {
			var open = document.getElementById('petMenuPick');
			if (open) open.remove();
			var add = backToAdd && mount.querySelector('[data-pm-add]');
			if (!add) return;
			try {
				add.focus();
			} catch (broken) {}
		}

		paint();
		reloadFromServer(false);
	}
	publicApi.renderSettings = mountCard;

	fetchMenu();
})(typeof window !== 'undefined' ? window : null);
