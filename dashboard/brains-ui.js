// brains-ui.js: several second brains in one folder (BRAINS_DIR), listed BY THE SERVER.
//
// It adds to app.js without editing it (that file is UTF-16 and breaks easily), and only works
// on the DOM:
//   - fills the #graphSource dropdown from GET /brains (instead of localStorage);
//   - window.NaotaBrains.create / rename / remove / forget / adopt / setDefault: what the brain
//     picker panel (brain-picker.js) calls from each brain's row (POST /brains/new,
//     /brains/label, /brains/delete, /brains/default; deleting needs the folder name typed).
// Picking any outside folder still works (the data-custom options app.js adds).
(() => {
	const sel = document.getElementById('graphSource');
	if (!sel) return;

	const CHOICE_KEY = 'naota.graphSource';
	const OUTSIDE_KEY = 'naota.brains';
	const DEFAULT = 'brain';
	const UNKNOWN = { exists: null, is_dir: null };

	// The dropdown text of a brain. With notes_capped the server stopped counting at its ceiling,
	// so the number is a floor rather than the real total; a "+" keeps it honest (an ordinary brain
	// never reaches that ceiling). No icon: an <option> takes text only, and app.js already puts
	// outside folders in an <optgroup> of their own. The shown name (label) is separate from the
	// folder; the server always sends a label, and an older server falls back to the folder name.
	const capMark = (brain) => (brain.notes_capped ? '+' : '');
	const optionText = (brain) => {
		const shown = brain.label || brain.name;
		return brain.notes ? `${shown} · ${brain.notes}${capMark(brain)}` : shown;
	};

	// A path made comparable: no trailing separator, forward slashes, lower case (Windows ignores
	// case).
	const comparable = (p) =>
		(p || '')
			.replace(/[\\/]+$/, '')
			.replace(/\\/g, '/')
			.toLowerCase();

	// Ask the server whether a path is still a folder. Fail safe: whenever the answer is not
	// CERTAIN (network error, endpoint missing or 404 because the server has not restarted, odd
	// JSON) the result is {is_dir: null}, "unknown", and the entry is KEPT. Only a clear
	// is_dir=false removes it, so a valid outside folder is never dropped by mistake.
	const pathExists = (p) =>
		Promise.resolve()
			.then(() => fetch('/path/exists?path=' + encodeURIComponent(p)))
			.then((res) => (res.ok ? res.json() : null))
			.then((info) => (info && typeof info.is_dir !== 'undefined' ? info : UNKNOWN))
			.catch(() => UNKNOWN);

	// Run `job`, or give `fallback` when it throws.
	const attempt = (job, fallback) => {
		try {
			return job();
		} catch (err) {
			return fallback;
		}
	};

	const savedOutside = () => {
		const list = attempt(() => JSON.parse(localStorage.getItem(OUTSIDE_KEY) || '[]'), []);
		return Array.isArray(list) ? list : [];
	};

	// Switch the dropdown to Brain Default and remember that choice.
	const toDefault = () => {
		sel.value = DEFAULT;
		localStorage.setItem(CHOICE_KEY, DEFAULT);
	};
	const announce = () => sel.dispatchEvent(new Event('change'));
	const goHome = () => {
		toDefault();
		announce();
	};

	// Whether an outside folder stays in the list: a real brain at the same path replaces it, and
	// a folder gone from the disk is dropped. A folder whose state is unknown stays.
	const stillOutside = async (entry, realPaths) => {
		if (!entry || !entry.path || realPaths.has(comparable(entry.path))) return false;
		const state = await pathExists(entry.path);
		return !!state && (state.is_dir === true || state.exists === null);
	};

	// Clean the outside-folder list (localStorage) of broken entries: one at the same path as a
	// real brain, or one whose path is no longer a folder. Valid outside folders and entries that
	// cannot be checked (the server may be hiccuping) stay. localStorage is the source of truth, so
	// it is cleaned too: the next app.js render stays right and nothing comes back after an update.
	// Returns true when it moved the selection off a removed folder (it fired `change` itself).
	const pruneCustomBrains = async (realBrains) => {
		const saved = savedOutside();
		const realPaths = new Set((realBrains || []).map((brain) => comparable(brain.path)));
		const survivors = [];
		for (const entry of saved) if (await stillOutside(entry, realPaths)) survivors.push(entry);
		if (survivors.length !== saved.length) {
			localStorage.setItem(OUTSIDE_KEY, JSON.stringify(survivors));
		}
		// Remove the outside-folder options (drawn by app.js) that did not survive. When the
		// selected one goes, the dropdown falls back to Brain Default.
		const values = new Set(survivors.map((entry) => 'path:' + entry.path));
		const leaving = [...sel.querySelectorAll('option[data-custom]')].filter(
			(opt) => !values.has(opt.value),
		);
		const switched = leaving.some((opt) => opt.value === sel.value);
		leaving.forEach((opt) => {
			if (opt.value === sel.value) goHome();
			opt.remove();
		});
		// A group left empty goes too, or the menu would keep an "Outside folders" heading with
		// nothing under it.
		sel.querySelectorAll('optgroup').forEach((group) => {
			if (!group.querySelector || !group.querySelector('option')) group.remove();
		});
		return switched;
	};

	// The first load of the list is retried until it arrives. Until then the picker holds only
	// Brain Default, the outside folders and the provisional option app.js made for the saved
	// brain, so the owner could not switch brains. A failed first load (the page opened while the
	// server restarted after an update) used to stay failed, and the saved brain never came back
	// for the whole visit.
	const RETRY_MS = [2000, 3000, 5000, 8000, 13000, 20000, 30000];
	let retries = 0;
	let retryTimer = null;

	const fetchBrains = () =>
		Promise.resolve()
			.then(() => fetch('/brains'))
			.then((res) => (!res || res.ok === false ? null : res.json()))
			.then((listing) => (listing && Array.isArray(listing.brains) ? listing : null))
			.catch(() => null);

	const hasOption = (value) => [...sel.options].some((opt) => opt.value === value);

	// One option per brain, in the SERVER's order (the owner's own order, then by label; see
	// server/brain_order.py), Brain Default included: it is no longer forced to the top. Outside
	// folders (the app.js optgroup) stay after all of these.
	const drawBrains = (brains) => {
		sel.querySelectorAll('option[data-brain]').forEach((opt) => opt.remove());
		const defaultOption = sel.querySelector('option[value="brain"]');
		const batch = document.createDocumentFragment();
		brains.forEach((brain) => {
			const reuse = brain.is_default && defaultOption;
			const opt = reuse ? defaultOption : document.createElement('option');
			if (!brain.is_default) {
				opt.value = 'path:' + brain.path;
				opt.dataset.brain = '1';
			}
			opt.textContent = optionText(brain);
			// The folder name: deletes go by it, and it is the key of the saved order.
			opt.dataset.brainName = brain.name;
			opt.dataset.brainPath = brain.path || '';
			opt.dataset.brainLabel = brain.label || brain.name;
			opt.dataset.notes = String(brain.notes || 0) + capMark(brain);
			batch.appendChild(opt);
		});
		const firstGroup = sel.querySelector('optgroup');
		if (firstGroup) sel.insertBefore(batch, firstGroup);
		else sel.appendChild(batch);
	};

	// Put back the brain that was in use before the redraw, quietly: redrawing is not a switch. If
	// it left the list (deleted here or on another device, or the saved choice app.js picked at
	// startup no longer exists), go to Brain Default and say so, so every page follows.
	const keepSelection = (before) => {
		if (before && !hasOption(before)) goHome();
		else if (before && sel.value !== before) sel.value = before;
	};

	const pick = (value, remember) => {
		sel.value = value;
		if (remember) localStorage.setItem(CHOICE_KEY, value);
		announce();
	};

	const scheduleRetry = (target, boot) => {
		const delay = RETRY_MS[Math.min(retries, RETRY_MS.length - 1)];
		retries += 1;
		const again = () => {
			retryTimer = null;
			loadBrains(target, boot);
		};
		retryTimer = setTimeout(again, delay);
	};

	async function loadBrains(target, boot) {
		const listing = await fetchBrains();
		// The server is not ready, so the dropdown stays as it is. The boot load tries again; a
		// reload asked for later keeps the list it has.
		if (!listing) {
			if (boot && !retryTimer) scheduleRetry(target, boot);
			return;
		}
		retries = 0;
		let restore = boot;
		// Another load got the list while the boot load waited to try again: it finishes the boot's
		// job (restoring the saved brain) instead of a second fetch later.
		if (retryTimer) {
			clearTimeout(retryTimer);
			retryTimer = null;
			restore = true;
		}
		const previous = sel.value;
		drawBrains(listing.brains);
		// Clean broken or duplicate outside folders BEFORE restoring the choice, so it never lands
		// on a dead path.
		const switched = await pruneCustomBrains(listing.brains);
		if (!switched) keepSelection(previous);

		const wanted = target ? 'path:' + target : '';
		if (wanted) {
			if (hasOption(wanted)) pick(wanted, true);
		} else if (restore) {
			const saved = localStorage.getItem(CHOICE_KEY);
			if (saved && saved !== sel.value && hasOption(saved)) pick(saved, false);
		}
	}

	// What the brain picker (brain-picker.js) asks for. The four buttons that sat beside the
	// picker are gone: create, rename, delete and "outside folder" now live in the picker panel,
	// on each brain's row. These functions do the work and RETURN {ok, error}; the panel reports
	// the result in its own words (no alert, no prompt).
	const post = (url, fields) => {
		const form = new FormData();
		Object.entries(fields).forEach(([name, value]) => form.append(name, value));
		return Promise.resolve()
			.then(() => fetch(url, { method: 'POST', body: form }))
			.then((res) => res.json().catch(() => ({})))
			.then((reply) => (reply && typeof reply === 'object' ? reply : {}))
			.catch(() => ({ ok: false, error: window.t('bpick.net_err'), net: true }));
	};
	const reloadList = () => loadBrains(null, false);
	const optionOf = (value) => [...sel.options].find((opt) => opt.value === value) || null;
	const failed = (reply, key) => ({ ok: false, error: reply.error || window.t(key) });
	const notListed = () => ({ ok: false, error: window.t('brains.only_listed') });
	const trimmed = (text) => (text || '').trim();

	const create = async (name) => {
		const reply = await post('/brains/new', { name: trimmed(name) });
		if (!reply.ok) return failed(reply, 'brains.create_failed');
		// Selects the new brain and tells every page.
		await loadBrains(reply.path, false);
		return reply;
	};

	// Renaming changes only the SHOWN name, kept inside the brain (Naota/brain.json). The folder
	// stays, so saved choices, bots, reminders, background work and /brains/<folder>/... links
	// keep pointing right. Brain Default can be renamed too.
	const rename = async (value, label) => {
		const reply = await post('/brains/label', { brain: value, label: trimmed(label) });
		if (!reply.ok) return failed(reply, 'brains.rename_failed');
		await reloadList();
		// Without CustomEvent (an old browser or a test) the rename is still done.
		const detail = { brain: value, label: reply.label };
		attempt(() => window.dispatchEvent(new CustomEvent('naota:brain-renamed', { detail })));
		return reply;
	};

	// Deleting moves the brain to the local trash for 30 days, and the delete spreads to every
	// synced machine. The panel asks for the folder name typed exactly; the server checks it again.
	const remove = async (value, typed) => {
		const target = optionOf(value);
		if (value === DEFAULT) return { ok: false, error: window.t('brains.cannot_delete_default') };
		if (!target || !target.dataset.brain) return notListed();
		const fields = { name: target.dataset.brainName, confirm: trimmed(typed) };
		const reply = await post('/brains/delete', fields);
		if (!reply.ok) return failed(reply, 'brains.delete_failed');
		const inUse = sel.value === value;
		if (inUse) toDefault();
		await reloadList();
		if (inUse) announce();
		return reply;
	};

	// Make another brain the default; the old default becomes an ordinary brain that can be
	// deleted. The picker's "brain" entry now names the new default, so someone looking at the old
	// default is moved to that same folder by its path: the screen keeps showing the same brain.
	const setDefault = async (value) => {
		const chosen = optionOf(value);
		if (!chosen || !chosen.dataset.brain) return notListed();
		const current = optionOf(DEFAULT);
		const onOld = sel.value === DEFAULT && current && current.dataset.brainPath;
		const stayOn = onOld ? 'path:' + current.dataset.brainPath : '';
		const reply = await post('/brains/default', { brain: value });
		if (!reply.ok) return failed(reply, 'brains.default_failed');
		await reloadList();
		if (stayOn && optionOf(stayOn)) pick(stayOn, true);
		return reply;
	};

	// An outside folder only leaves the list (and this browser's memory); nothing on the disk is
	// touched.
	const forget = (value) => {
		const folder = optionOf(value);
		if (!folder || !folder.dataset.custom) return notListed();
		const rest = savedOutside().filter((entry) => entry && 'path:' + entry.path !== value);
		localStorage.setItem(OUTSIDE_KEY, JSON.stringify(rest));
		const inUse = sel.value === value;
		if (inUse) toDefault();
		const group = folder.parentNode;
		folder.remove();
		const emptyGroup = group && group.tagName === 'OPTGROUP' && !group.children.length;
		if (emptyGroup) group.remove();
		if (inUse) announce();
		return { ok: true };
	};

	// An uploaded brain (POST /brains/import, done by the panel with upload progress): list it
	// and switch to it.
	const adopt = (folderPath) => loadBrains(folderPath, false).then(() => undefined);

	loadBrains(null, true);

	window.NaotaBrains = {
		reload: reloadList,
		create,
		rename,
		remove,
		forget,
		adopt,
		setDefault,
	};
})();
