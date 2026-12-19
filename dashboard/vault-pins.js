/* vault-pins.js - folders pinned in the Vault tree, and folders the tree opens by itself (asked for on 2026-11-11).
 *
 * The request: pin a folder, and choose folders that start unfolded, so the wiki folder is pinned and stays open.
 * Each brain keeps two lists on the server (GET/POST /files/tree-prefs, server/vault_tree_prefs.py), which is why
 * the phone and the laptop draw the same tree:
 *   - pinned: listed first, above the rest of the tree, wherever they live inside the brain;
 *   - open:   already unfolded when the tree loads.
 * Both lists hold paths relative to the BRAIN ROOT. The tree uses paths relative to the browse ceiling instead
 * (`home` is where the brain root sits in those terms, "" when the ceiling is the brain itself), so toTree and
 * toBrain translate at the boundary.
 * console.js draws the rows and the menu. This file keeps the lists and the pure rules, exported for node tests.
 */
(function () {
	'use strict';

	var EMPTY = { pinned: [], open: [] };

	function normalPath(entry) {
		var text = entry == null ? '' : String(entry);
		return text.replace(/\\/g, '/').replace(/^\/+|\/+$/g, '');
	}

	function cleanList(list) {
		var kept = [];
		var known = {};
		if (!Array.isArray(list)) return kept;
		list.forEach(function (entry) {
			var folder = normalPath(entry);
			if (folder && !known[folder]) {
				known[folder] = true;
				kept.push(folder);
			}
		});
		return kept;
	}

	function clean(prefs) {
		var source = prefs || EMPTY;
		return { pinned: cleanList(source.pinned), open: cleanList(source.open) };
	}

	// A tree path (relative to the browse ceiling) turned into a brain path; null for the brain root itself or for
	// anything outside the brain.
	function toBrain(rel, home) {
		var treePath = String(rel || '');
		if (!home) return treePath || null;
		var prefix = home + '/';
		return treePath.indexOf(prefix) === 0 ? treePath.slice(prefix.length) : null;
	}

	function toTree(path, home) {
		if (!home) return path;
		return home + '/' + path;
	}

	function has(list, path) {
		if (!path) return false;
		return (list || []).indexOf(path) !== -1;
	}

	// A copy of the prefs where `path` is added to, or removed from, one list ("pinned" or "open").
	function toggled(prefs, field, path) {
		var copy = clean(prefs);
		var bucket = copy[field];
		var index = bucket.indexOf(path);
		if (index === -1) bucket.push(path);
		else bucket.splice(index, 1);
		return copy;
	}

	// The root listing in two parts. First the pinned folders, in pin order, each as a row `_vtRowEl` can draw under
	// `parent`; then the root entries that are not already shown as a pin.
	function splitRoot(items, prefs, home) {
		var topLevelPins = {};
		var pinned = cleanList(prefs && prefs.pinned).map(function (folder) {
			var slash = folder.lastIndexOf('/');
			var atRoot = slash === -1;
			if (atRoot) topLevelPins[folder] = true;
			return {
				path: folder,
				parent: atRoot ? home || '' : toTree(folder.slice(0, slash), home),
				item: { name: folder.slice(slash + 1), type: 'dir', ext: '' },
			};
		});
		var rest = (items || []).filter(function (entry) {
			var shownAsPin = entry && entry.type === 'dir' && topLevelPins[entry.name];
			return !shownAsPin;
		});
		return { pinned: pinned, rest: rest };
	}

	// The tree paths to click open, shallow first, so that `path` (a brain path) becomes visible. The walk restarts at
	// the deepest pinned folder along the way: a pin is its own row at the top, so nothing above it needs unfolding.
	function chain(path, prefs, home) {
		var steps = [];
		var walked = '';
		String(path || '')
			.split('/')
			.filter(Boolean)
			.forEach(function (part) {
				walked = walked ? walked + '/' + part : part;
				if (has(prefs && prefs.pinned, walked)) steps = [];
				steps.push(toTree(walked, home));
			});
		return steps;
	}

	function depth(treePath) {
		return treePath.split('/').length;
	}

	// Every folder the tree unfolds on load, once each, parents ahead of their children.
	function openPlan(prefs, home) {
		var plan = [];
		var queued = {};
		cleanList(prefs && prefs.open).forEach(function (folder) {
			chain(folder, prefs, home).forEach(function (treePath) {
				if (queued[treePath]) return;
				queued[treePath] = true;
				plan.push(treePath);
			});
		});
		return plan.sort(function (a, b) {
			return depth(a) - depth(b);
		});
	}

	var pure = {
		clean: clean,
		toBrain: toBrain,
		toTree: toTree,
		has: has,
		toggled: toggled,
		splitRoot: splitRoot,
		chain: chain,
		openPlan: openPlan,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = pure;
	if (typeof window === 'undefined') return;

	var known = {}; // brain -> prefs as last read from, or saved to, the server
	var inFlight = {}; // brain -> the read under way, so two renders of one tree share a request

	function okJson(response) {
		return response.ok ? response.json() : null;
	}

	function current(brain) {
		return known[brain] || clean(EMPTY);
	}

	// The saved lists of this brain, fetched once per page load; `force` fetches again (Refresh, after a rename).
	// A failed read returns what is already known, or empty lists, because the tree must still draw.
	function load(brain, force) {
		if (known[brain] && !force) return Promise.resolve(known[brain]);
		if (inFlight[brain]) return inFlight[brain];
		var request = fetch('/files/tree-prefs?brain=' + encodeURIComponent(brain))
			.then(okJson)
			.then(function (body) {
				if (body && body.ok) known[brain] = clean(body);
			})
			.catch(function () {
				/* offline, or a server too old for this route: keep what is known */
			})
			.then(function () {
				delete inFlight[brain];
				return current(brain);
			});
		inFlight[brain] = request;
		return request;
	}

	// Store both lists. Resolves true once the server accepts them; if it refuses, the lists return to their old value.
	function save(brain, prefs) {
		var previous = current(brain);
		var wanted = clean(prefs);
		known[brain] = wanted;
		var form = new FormData();
		form.append('brain', brain);
		form.append('pinned', JSON.stringify(wanted.pinned));
		form.append('open', JSON.stringify(wanted.open));
		var undo = function () {
			known[brain] = previous;
			return false;
		};
		return fetch('/files/tree-prefs', { method: 'POST', body: form })
			.then(okJson)
			.then(function (body) {
				if (!(body && body.ok)) return undo();
				known[brain] = clean(body);
				return true;
			})
			.catch(undo);
	}

	window.NaotaVaultPins = Object.assign({}, pure, { load: load, current: current, save: save });
})();
