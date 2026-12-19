// model-list.js - the shared MODEL PICKER list.
//
// Two places need exactly this list: the model bar under the chat box (model-picker.js) and the
// Model field in an assistant's settings (studio.js). The assistant field used to be a plain
// <select>: no search box, and providers without a key were FILTERED OUT instead of shown with a
// lock, so people never learned the provider existed but was not unlocked yet.
//
// Copying the markup across would have been enough, but two copies drift apart on the next edit.
// So the body (search box + groups per provider + model rows + locked rows) lives here and each
// caller adds its own extras: the chat bar adds the Effort row and session pinning, the assistant
// adds a "Default" row and a "saved model" row.
//
// The styling is still the .mb-* classes in style.css; there is no second set.
(() => {
	"use strict";

	const CACHE = {}; // provider id -> {models, ts, why}
	const CACHE_MS = 5 * 60 * 1000; // do not keep an old catalog for the life of the tab
	// 2026-11-13: an EMPTY answer is not a list worth keeping. It once stayed cached for five
	// minutes and was handed out again during the refresh, so one slow gateway (or a card fixed a
	// moment ago on the Models page) left the picker saying "no model list" long after a list
	// existed. An empty entry is asked again on the next open and carries the server's reason, so
	// the picker can say WHY (`why`).
	const EMPTY_MS = 4000; // only spares the server a burst of repeats while one popup redraws
	const IN_FLIGHT = {}; // provider id -> the request under way (repeat calls share it)
	let GEN = 0; // bumped by clearCache: an answer requested before that is not kept

	const ENTITIES = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
	const esc = (value) =>
		String(value == null ? "" : value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const T = (key) => (window.t ? window.t(key) : key);
	const IC = (name, opts) => (window.ic ? window.ic(name, opts) : "");

	// The model list of one provider. A failure gives an empty array instead of throwing: one dead
	// provider must not take the whole picker down with it.
	//
	// An EXPIRED cache answers at once with the old list and refreshes in the background
	// (stale-while-revalidate). Before, the first click after 5 minutes waited for a full live load,
	// which for Codex (forced refresh=1) meant seconds of an empty popup.
	const load = (pid) => {
		if (IN_FLIGHT[pid]) return IN_FLIGHT[pid];
		// Codex: its static catalog is empty, so the live list is forced.
		const force = pid === "openai-oauth" ? "&refresh=1" : "";
		const gen = GEN;
		const request = fetch("/provider/models?provider=" + encodeURIComponent(pid) + force)
			.then((response) => response.json())
			.then((data) => {
				const ids = (data && data.models) || [];
				const reason = ids.length ? "" : String((data && data.error) || "");
				return { models: ids, ts: Date.now(), why: reason };
			})
			.catch(() => {
				// Network failure: a list already in hand beats an empty one, and is tried again at the
				// usual pace instead of on every open.
				const c = gen === GEN ? CACHE[pid] : null;
				// prettier-ignore
				return c && c.models.length ? { models: c.models, ts: Date.now(), why: "" } : { models: [], ts: Date.now(), why: "" };
			})
			.then((entry) => {
				if (IN_FLIGHT[pid] === request) delete IN_FLIGHT[pid];
				// A key changed on the Models page meanwhile: this answer belongs to the old setup.
				if (gen === GEN) CACHE[pid] = entry;
				return entry.models;
			});
		IN_FLIGHT[pid] = request;
		return request;
	};

	const emptyAndDue = (entry) => !entry.models.length && Date.now() - entry.ts >= EMPTY_MS;

	const models = async (pid) => {
		const entry = CACHE[pid];
		if (!entry) return load(pid);
		if (!entry.models.length) return emptyAndDue(entry) ? load(pid) : entry.models;
		if (Date.now() - entry.ts >= CACHE_MS) load(pid);
		return entry.models;
	};

	/** Ask the server again NOW, whatever is cached, and resolve with the fresh list.
	 *  The Models page picker used to open on `peek` and only asked when nothing was cached, so a
	 *  list from earlier (3 models of an account switched off since) stayed on screen for good. A
	 *  picker that must show the truth draws what `peek` has, then redraws with this. A request
	 *  already under way is shared, not sent twice. */
	const refresh = (pid) => load(pid);

	/** The list in hand (even if stale), or null when never loaded, so the caller knows whether to
	 *  wait for the network or draw the frame first. An empty answer due for another try counts as
	 *  "not loaded": the caller draws "loading" and asks again instead of repeating the empty list. */
	const peek = (pid) => {
		const entry = CACHE[pid];
		if (!entry || emptyAndDue(entry)) return null;
		return entry.models;
	};

	/** Why the last answer for this provider was empty (the server's own sentence), or "". */
	const why = (pid) => (CACHE[pid] && CACHE[pid].why) || "";

	const clearCache = () => {
		GEN += 1;
		for (const key of Object.keys(CACHE)) delete CACHE[key];
		for (const key of Object.keys(IN_FLIGHT)) delete IN_FLIGHT[key];
	};

	// Connected providers first, locked ones after, original order kept inside each group. Locked
	// providers used to sit in between, so usable ones were only reached by scrolling past them.
	const connectedFirst = (list) => [
		...list.filter((p) => p.configured),
		...list.filter((p) => !p.configured),
	];

	// Builds the picker body as an HTML string; the caller puts it in its own frame and handles the
	// events (both callers already have a click loop, a second one here would fire twice).
	//
	// o = {
	//   providers     : [{id, label, configured, ...}] - the WHOLE list, locked providers included
	//                   (shown with a lock, which is exactly what people need to see)
	//   connectedOnly : list connected providers only (the chat composer)
	//   expanded      : id of the provider currently opened
	//   filter        : the search text
	//   selected      : {provider, model} currently chosen, or null
	//   searchId      : id of the search box (one per frame, or two open frames would clash)
	//   short         : (id) => display label of a model; unchanged by default
	//   mark          : (p)  => HTML after the provider name (the chat bar marks the main model)
	//   limit         : most models listed per provider, 60 by default
	//   extraTop      : HTML right under the search box ("Default" row, "saved model" row...)
	//   noWait        : with no list yet for the opened provider, draw "loading" instead of waiting
	// }
	//
	// Afterwards o.cho holds the Promises of providers still loading (while searching, or with
	// noWait). The caller awaits them and redraws; the picker NEVER blocks on the network.
	//
	// Rules: an empty `expanded` means nothing is open (clicking the open provider again closes it,
	// so OpenRouter's 300+ models do not block the way to the others). Search text searches EVERY
	// connected provider, not only the open one; text matching a provider's name shows its whole list.
	const render = async (o) => {
		o = o || {};
		o.cho = [];
		// Callers that want the locked rows with their "add a key" way out (the assistant's model list)
		// leave connectedOnly off.
		const all = o.providers || [];
		const providers = connectedFirst(o.connectedOnly ? all.filter((p) => p.configured) : all);
		const chosen = o.selected || {};
		const label = o.short || ((id) => id);
		const mark = o.mark || (() => "");
		const limit = o.limit || 60;
		const query = (o.filter || "").trim().toLowerCase();

		// A locked provider has NO data-prov (clicking cannot open it), a lock, and a line pointing
		// at where it gets unlocked: the part the old <select> lost.
		const header = (p, open) => {
			const usable = !!p.configured;
			const icon = usable
				? IC(open ? "chevron-down" : "chevron-right")
				: IC("lock", { cls: "ic-dim" });
			const unlock = usable
				? ""
				: `<div class="mb-link" data-goto="models">+ ${esc(T("mpick.add_key"))}</div>`;
			return (
				`<div class="mb-prov ${usable ? "" : "off"}" data-prov="${usable ? esc(p.id) : ""}">` +
				`<span>${p.label}${mark(p)}</span><span>${icon}</span></div>${unlock}`
			);
		};
		const rows = (p, ids) => {
			const lines = ids.slice(0, limit).map((id) => {
				const current = p.id === chosen.provider && id === chosen.model;
				const tick = current ? IC("check", { cls: "ic-ok" }) : "";
				return (
					`<div class="mb-item ${current ? "cur" : ""}" data-prov="${esc(p.id)}" data-model="${esc(id)}">` +
					`<span class="tick">${tick}</span><span>${esc(label(id))}</span></div>`
				);
			});
			if (ids.length > limit) {
				const more = T("mpick.more").replace("{n}", String(ids.length - limit));
				lines.push(`<div class="mb-empty">${esc(more)}</div>`);
			}
			return lines.join("");
		};
		const loadingRow = `<div class="mb-empty pg-loading">${esc(T("mpick.loading"))}</div>`;
		// No list: say why (the server's sentence: wrong address, refused key, a seller listing nothing)
		// and point at the Models page, where the address is fixed or a model name typed. Both callers
		// already route a click on [data-goto] there.
		const noList = (p) => {
			const reason = why(p.id);
			const said = reason ? " " + esc(reason) : "";
			return (
				`<div class="mb-empty">${esc(T("mpick.no_list"))}${said}</div>` +
				`<div class="mb-link" data-goto="models">${esc(T("mpick.fix_on_models"))}</div>`
			);
		};

		const parts = [
			`<input class="mb-search" id="${esc(o.searchId || "mlSearch")}" ` +
				`placeholder="${esc(T("mpick.search_ph"))}" value="${esc(o.filter || "")}">`,
			o.extraTop || "",
		];

		if (query) {
			let shown = 0;
			for (const p of providers) {
				const nameHit =
					(p.label || "").toLowerCase().includes(query) ||
					(p.id || "").toLowerCase().includes(query);
				if (!p.configured) {
					if (nameHit) {
						parts.push(header(p, false));
						shown += 1;
					}
					continue;
				}
				// Search reads what is cached, an empty answer included: asking a dead gateway on every
				// keystroke would flash "loading" under the search box. Opening the provider asks again.
				const entry = CACHE[p.id];
				if (!entry) {
					o.cho.push(models(p.id));
					parts.push(header(p, true) + loadingRow);
					shown += 1;
					continue;
				}
				if (Date.now() - (entry.ts || 0) >= CACHE_MS) models(p.id); // background refresh
				const hits = nameHit
					? entry.models
					: entry.models.filter((id) => id.toLowerCase().includes(query));
				if (!hits.length) continue;
				parts.push(header(p, true) + rows(p, hits));
				shown += 1;
			}
			if (!shown) parts.push(`<div class="mb-empty">${esc(T("mpick.no_match"))}</div>`);
			return parts.join("");
		}

		for (const p of providers) {
			const open = !!o.expanded && p.id === o.expanded;
			parts.push(header(p, open));
			if (!p.configured || !open) continue;
			// noWait: with no list yet, draw "loading" rather than make the whole picker wait.
			if (o.noWait && !peek(p.id)) {
				o.cho.push(models(p.id));
				parts.push(loadingRow);
				continue;
			}
			const ids = await models(p.id);
			if (!ids.length) parts.push(noList(p));
			parts.push(rows(p, ids));
		}
		return parts.join("");
	};

	window.NaotaModelList = { models, peek, refresh, why, render, clearCache };
})();
