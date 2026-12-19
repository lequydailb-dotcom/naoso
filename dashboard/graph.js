// Text shown on screen goes through the dictionary. In the browser that is window.t, which
// i18n/index.js installs before this file runs. Under node (tests require() this file directly)
// `window` may not exist at all, so it is probed with typeof; reading it bare would throw.
// Outside the browser the Vietnamese dictionary is read straight from disk so callers still
// get real words back instead of bare keys.
function graphTw(key, vars) {
	if (typeof window !== 'undefined' && window.t) return window.t(key, vars);
	try {
		const text = String(require('./i18n/vi.json')[key] || key);
		return text.replace(/\{(\w+)\}/g, (whole, name) =>
			vars && vars[name] != null ? String(vars[name]) : whole,
		);
	} catch (e) {
		return key;
	}
}

/*
 * NAOTA brain graph: a force-directed map of the vault drawn on a canvas.
 *
 * Every note is a glowing dot coloured by its folder (the folder names match the category
 * labels drawn around the sphere). Pointing at a dot lights it and its direct links and dims
 * everything else; the dots breathe slowly at rest and pulse with the voice. Labels only appear
 * for the dot under the pointer.
 */

// Category colours. Both lists walk the hues in the SAME order, so a folder keeps its colour
// identity when the theme flips; only the strength changes to suit the background. The dark
// list is vivid to stand out on black. The light list uses deep inks of the same hues, each
// above 4.5:1 contrast on the ivory paper (the vivid list on white looks equally washed out).
// The first two entries are the brand yellow and blue, so the first (usually largest) folder
// wears NAOTA's own colour.
const GRAPH_PALETTE_DARK = [
	'#fccb1d',
	'#33b5f0',
	'#3fdc9a',
	'#f0a24a',
	'#ff7a9c',
	'#8b93ff',
	'#b98cff',
	'#5ad1c4',
	'#e07ad1',
	'#7ed957',
	'#ff9f6b',
	'#9fb0cf',
];
const GRAPH_PALETTE_LIGHT = [
	'#96760a',
	'#006b9e',
	'#0f8f63',
	'#b46a10',
	'#c93b62',
	'#4a52c9',
	'#7340c9',
	'#0e8b81',
	'#a83c95',
	'#3e8f22',
	'#c9551f',
	'#5a688a',
];

// Colours of everything that is not a category: links, labels, the glow. On the dark theme the
// glow has a white-hot centre; on paper there is no such thing, so it becomes an ink stain that
// is darkest in the middle and soaks outward in the dot's own hue.
const GRAPH_INK_DARK = {
	hoverCore: '#ffffff',
	fallback: '#fccb1d',
	glowCore: 'rgba(255,255,255,0.95)',
	glowStops: [
		[0.28, 0.9],
		[0.6, 0.32],
	],
	linkIdle: 'rgba(220,210,170,0.07)',
	linkOn: 'rgba(252,203,29,0.45)',
	linkOff: 'rgba(160,160,160,0.02)',
	labelHalo: 'rgba(4,6,12,0.85)',
	labelText: 'rgba(233,235,246,0.96)',
};
const GRAPH_INK_LIGHT = {
	hoverCore: '#0e1116',
	fallback: '#96760a',
	glowCore: null,
	glowStops: [
		[0.0, 0.55],
		[0.3, 0.3],
		[0.62, 0.11],
	],
	linkIdle: 'rgba(14,17,22,0.12)',
	linkOn: 'rgba(0,107,158,0.5)',
	linkOff: 'rgba(14,17,22,0.04)',
	labelHalo: 'rgba(251,249,247,0.92)',
	labelText: 'rgba(14,17,22,0.97)',
};

// The palette and ink in use right now. A theme change swaps them and repaints; the graph data
// is left alone, so dot positions and the current hover survive.
let graphPalette = GRAPH_PALETTE_DARK;
let graphInk = GRAPH_INK_DARK;

function graphNow() {
	return typeof performance !== 'undefined' ? performance.now() : Date.now();
}

// "07 - Business" and "business" are the same category: drop a numbered prefix, trim, lowercase.
function graphCategoryName(raw) {
	return String(raw)
		.replace(/^\d+\s*[-_.]\s*/, '')
		.trim()
		.toLowerCase();
}

// A note's category is the folder that holds it ("root" for notes at the top).
function graphCategoryOf(node) {
	const parts = (node.path || '').split('/');
	const folder = parts.length < 2 ? 'root' : parts[parts.length - 2];
	return graphCategoryName(folder) || 'root';
}

function graphHashId(value) {
	const text = String(value || '');
	let hash = 0;
	for (let pos = 0; pos < text.length; pos++) hash = (hash * 31 + text.charCodeAt(pos)) >>> 0;
	return hash;
}

// A small, stable offset (-20..20 on each axis) derived from a note id, so a note placed next to
// another one does not land exactly on top of it, and lands in the same spot every time.
function graphJitter(id) {
	const hash = graphHashId(id);
	return [(hash % 41) - 20, ((hash >>> 8) % 41) - 20];
}

function graphSwatch(slot) {
	return graphPalette[slot % graphPalette.length];
}

// category -> colour, from category -> palette slot.
function graphColorMap(slots) {
	const colours = {};
	for (const name of Object.keys(slots || {})) colours[name] = graphSwatch(slots[name]);
	return colours;
}

// Colour every node by category, slots handed out in order of first appearance. The SLOT is
// kept on the node (not the colour) so a theme change is just a lookup in the other palette.
window.NaotaCatColorize = function (nodes) {
	const slots = {};
	let nextSlot = 0;
	(nodes || []).forEach((node) => {
		const category = graphCategoryOf(node);
		if (!(category in slots)) slots[category] = nextSlot++;
		node.__catIdx = slots[category];
		// The backend sends a default colour; the category colour replaces it.
		node.color = graphSwatch(slots[category]);
	});
	window.__naotaCatIdx = slots;
	window.__naotaCatMap = graphColorMap(slots); // lets the category labels match their dots
	return window.__naotaCatMap;
};

// Colour of a category slot in the current theme (used by the labels in app.js).
window.NaotaCatColorAt = function (slot) {
	return graphSwatch(slot || 0);
};

// Glow sprites: one small radial gradient per colour and theme, stamped with drawImage, which is
// far cheaper than building a gradient for every dot on every frame.
const graphGlowSprites = {};

function graphRgba(hex, alpha) {
	const digits = String(hex || '#fccb1d').replace('#', '');
	const red = parseInt(digits.substring(0, 2), 16);
	const green = parseInt(digits.substring(2, 4), 16);
	const blue = parseInt(digits.substring(4, 6), 16);
	return 'rgba(' + (red || 252) + ',' + (green || 203) + ',' + (blue || 29) + ',' + alpha + ')';
}

function graphGlowSprite(colour) {
	const cacheKey = colour + (graphInk === GRAPH_INK_LIGHT ? '|L' : '|D');
	const cached = graphGlowSprites[cacheKey];
	if (cached) return cached;
	const side = 64;
	const half = side / 2;
	const canvas = document.createElement('canvas');
	canvas.width = side;
	canvas.height = side;
	const pen = canvas.getContext('2d');
	const fill = pen.createRadialGradient(half, half, 0, half, half, half);
	if (graphInk.glowCore) fill.addColorStop(0, graphInk.glowCore);
	for (const [offset, alpha] of graphInk.glowStops)
		fill.addColorStop(offset, graphRgba(colour, alpha));
	fill.addColorStop(1, graphRgba(colour, 0)); // the rim fades into the background
	pen.fillStyle = fill;
	pen.fillRect(0, 0, side, side);
	graphGlowSprites[cacheKey] = canvas;
	return canvas;
}

// Flip palettes for a theme, recolour what is on screen and repaint. Nothing is reloaded, so the
// layout, the lit category and the hovered dot all stay where they are.
function graphApplyTheme(light) {
	graphPalette = light ? GRAPH_PALETTE_LIGHT : GRAPH_PALETTE_DARK;
	graphInk = light ? GRAPH_INK_LIGHT : GRAPH_INK_DARK;
	if (window.__naotaCatIdx) window.__naotaCatMap = graphColorMap(window.__naotaCatIdx);
	const live = window.__naotaGraph;
	if (live && live._recolor) live._recolor();
	try {
		window.dispatchEvent(new Event('naota-catcolors-change'));
	} catch (e) {}
}

// The theme is an attribute on <html>. Node tests load this file with a bare-bones fake DOM
// that has no documentElement, hence the guard.
function graphThemeIsLight() {
	if (typeof document === 'undefined' || !document.documentElement) return false;
	return document.documentElement.getAttribute('data-theme') === 'light';
}

// Listen for the theme event directly instead of window.naotaTheme.on(): this file can load
// before theme.js, and registering on a helper that does not exist yet fails silently and leaves
// the graph stuck on the dark palette.
if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
	window.addEventListener('naota-theme-change', (event) => {
		graphApplyTheme(Boolean(event && event.detail && event.detail.light));
	});
}
graphApplyTheme(graphThemeIsLight());

// A custom d3 force pulling every node toward (0,0) in proportion to its distance. The whole map
// gathers into a round mass in the middle, and a dot dragged away drifts back.
function graphCenterPull(strength) {
	let pulled = [];
	function force(alpha) {
		const pull = strength * alpha;
		for (const node of pulled) {
			node.vx -= node.x * pull;
			node.vy -= node.y * pull;
		}
	}
	force.initialize = (nodes) => {
		pulled = nodes;
	};
	return force;
}

/*
 * Remembered layout.
 *
 * Opening the graph used to run 24 physics steps in one block before the first frame and then
 * five seconds of physics, every time and again after every new note. With 2,600 notes that was
 * a 255 ms freeze on a desktop and 1.1 s on a phone, followed by seconds of stutter. So where
 * each dot came to rest is saved in this browser per graph, and the next opening starts from
 * that picture: no warm-up, and only a short settle for notes that are new.
 *
 * Only numbers are stored: a hash of each note id and two coordinates. No names, no paths.
 */
const GRAPH_LAYOUT_PREFIX = 'naota.graphPos.'; // followed by the graph's query
const GRAPH_LAYOUT_INDEX = 'naota.graphPos.keys'; // saved queries, newest first
const GRAPH_LAYOUT_KEEP = 3; // graphs kept per browser
const GRAPH_LAYOUT_MAX_NODES = 15000; // a bigger copy would crowd localStorage
const GRAPH_LAYOUT_MIN_SHARE = 0.9; // share of notes that must be known to skip the warm-up
// d3-force cools down in about 300 steps. A slow machine manages far fewer in its five seconds,
// so the step count is saved with the layout and adds up over visits until it gets there.
const GRAPH_LAYOUT_SETTLED = 300;
// Below this many steps a second, animating the settle is a visible stutter on every step (a
// simulated phone with 1,900 notes did 7 a second, 140 ms each). Such a machine just keeps the
// layout it ended on, which is the picture it always came to rest on anyway.
const GRAPH_LAYOUT_SLOW_RATE = 20;

function graphLayoutStorage() {
	try {
		return (typeof localStorage !== 'undefined' && localStorage) || null;
	} catch (e) {
		return null;
	}
}

// Saved layout for a query: {map: id hash -> [x, y], ticks, slow}, or null if there is none.
function graphLayoutLoad(query) {
	const storage = graphLayoutStorage();
	if (!storage || !query) return null;
	try {
		const saved = JSON.parse(storage.getItem(GRAPH_LAYOUT_PREFIX + query) || 'null');
		const triples = saved && saved.p;
		if (!Array.isArray(triples) || triples.length < 3) return null;
		const spots = new Map();
		for (let at = 0; at + 2 < triples.length; at += 3) {
			spots.set(triples[at], [triples[at + 1], triples[at + 2]]);
		}
		return { map: spots, ticks: Number(saved.t) || 0, slow: Boolean(saved.s) };
	} catch (e) {
		return null;
	}
}

function graphLayoutSave(query, nodes, ticks, slow) {
	const storage = graphLayoutStorage();
	if (!storage || !query || !nodes || !nodes.length) return false;
	if (nodes.length > GRAPH_LAYOUT_MAX_NODES) return false;
	const triples = [];
	for (const node of nodes) {
		const { x, y } = node;
		if (typeof x !== 'number' || typeof y !== 'number' || !isFinite(x) || !isFinite(y)) continue;
		triples.push(graphHashId(node.id), Math.round(x), Math.round(y));
	}
	if (triples.length < 3) return false;
	try {
		let recent;
		try {
			recent = JSON.parse(storage.getItem(GRAPH_LAYOUT_INDEX) || '[]');
		} catch (e) {
			recent = [];
		}
		if (!Array.isArray(recent)) recent = [];
		const ordered = [query, ...recent.filter((other) => other !== query)];
		for (const dropped of ordered.slice(GRAPH_LAYOUT_KEEP)) {
			try {
				storage.removeItem(GRAPH_LAYOUT_PREFIX + dropped);
			} catch (e) {}
		}
		const record = {
			t: Math.max(0, Math.round(Number(ticks) || 0)),
			s: slow ? 1 : 0,
			p: triples,
		};
		storage.setItem(GRAPH_LAYOUT_PREFIX + query, JSON.stringify(record));
		storage.setItem(GRAPH_LAYOUT_INDEX, JSON.stringify(ordered.slice(0, GRAPH_LAYOUT_KEEP)));
		return true;
	} catch (e) {
		// Storage full or blocked: next time the graph simply lays itself out from scratch.
		return false;
	}
}

// Move nodes to their saved places. A note without one (new since last time) is put next to a
// note it links to, so it does not fly in from the middle. Returns:
//   ''        too little is known; the physics lays everything out
//   'settle'  dots are placed but need a short settle (new notes, or never fully cooled)
//   'still'   every dot stands where a settled (or slow machine's) layout left it
function graphLayoutPlace(saved, nodes, links) {
	if (!saved || !saved.map || !nodes || !nodes.length) return '';
	const nodeById = new Map();
	let known = 0;
	for (const node of nodes) {
		nodeById.set(node.id, node);
		const spot = saved.map.get(graphHashId(node.id));
		if (!spot) continue;
		[node.x, node.y] = spot;
		known++;
	}
	if (known / nodes.length < GRAPH_LAYOUT_MIN_SHARE) {
		for (const node of nodes) {
			delete node.x;
			delete node.y;
		}
		return '';
	}
	if (known === nodes.length) {
		return saved.ticks >= GRAPH_LAYOUT_SETTLED || saved.slow ? 'still' : 'settle';
	}
	const placed = (node) => typeof node.x === 'number';
	for (const link of links || []) {
		const first = nodeById.get(link.source);
		const second = nodeById.get(link.target);
		if (!first || !second) continue;
		let anchor = null;
		if (placed(first)) anchor = first;
		else if (placed(second)) anchor = second;
		if (!anchor) continue;
		const newcomer = anchor === first ? second : first;
		if (placed(newcomer)) continue;
		const [dx, dy] = graphJitter(newcomer.id);
		newcomer.x = anchor.x + dx;
		newcomer.y = anchor.y + dy;
	}
	return 'settle';
}

// A link end is an id before the library resolves it and a node object afterwards.
function graphEndId(end) {
	return (end && end.id) || end;
}

// How much every dot swells with the voice. Small and slow on purpose: the level is smoothed in
// setLevel, but the old swing (up to 0.46 while thinking, on a 1.4 s cycle) made the whole sphere
// pump in and out, which looked like the camera zooming. Thinking now tops out at 0.16 on a ~2.6 s
// cycle and speaking at 0.12: alive with the voice, never jerky.
function graphBreath(thinking, level, at) {
	if (!thinking) return 1 + 0.12 * level;
	return 1 + (0.06 + 0.1 * level) * Math.sin(at / 420);
}

class NaotaGraph {
	constructor(container) {
		this.container = container;
		this.graph = null;
		this.level = 0;
		this._thinking = false;
		this._fitted = false;
		this._t0 = 0;
		this._hoverId = null;
		this._nbrs = new Set();
		this._catFilter = null;
		this._veLienTuc = false; // drawing every frame right now (see _nhipVe)
		// Last moment something moved. It must start far in the past, not at 0: performance.now()
		// is only a few hundred ms right after page load, so 0 would read as "just moved" and
		// keep the graph drawing through the whole first grace period.
		this._lastActive = -1e12;
		this._pointerOver = false;
		this._listening = false;
		this._pressing = false; // a finger or button is down on the sphere
		this._userMoved = false; // dragged or zoomed since the last recentre
		this._recenterTimer = null;
		this._pointerKind = ''; // 'mouse' | 'touch' | 'pen' of the last press
		this._pressStart = null;
		window.__naotaGraph = this;
		try {
			window.dispatchEvent(new Event('naota-graph-created'));
		} catch (e) {}
	}

	// Category, colour, size and breathing phase for each node; the four best-linked notes are
	// flagged as hubs when a whole graph is loaded (not for a single added note).
	_prep(nodes) {
		const list = nodes || [];
		if (!this._catMap) {
			this._catMap = {};
			this._catNext = 0;
		}
		let hubs = null;
		if (list.length > 6) {
			const byLinks = [...list].sort((a, b) => (b.links || 0) - (a.links || 0));
			hubs = new Set(byLinks.slice(0, 4).map((node) => node.id));
		}
		for (const node of list) {
			const category = graphCategoryOf(node);
			// Slots are handed out in order, one per category, so two categories never share a
			// colour the way hashing could.
			if (!(category in this._catMap)) this._catMap[category] = this._catNext++;
			node.__cat = category;
			node.__catIdx = this._catMap[category];
			node.__tint = graphSwatch(node.__catIdx);
			node.__radius = 3 + Math.sqrt(Math.min(55, node.links || 0)) * 1.9;
			node.__phase = (graphHashId(node.id) % 628) / 100; // dots breathe out of step
			if (hubs) node.__hub = hubs.has(node.id);
		}
	}

	async load(query = 'source=all') {
		// orphans=1: notes without links are shown too, as in Obsidian's graph view.
		const response = await fetch(`/graph?${query}&orphans=1`);
		const data = await response.json();
		if (!response.ok) {
			throw new Error(data.error || graphTw('graph.load_failed', { status: response.status }));
		}
		const nodes = Array.isArray(data.nodes) ? data.nodes : [];
		this._catMap = null; // fresh category colours for every load
		this._prep(nodes);
		window.__naotaCatIdx = this._catMap;
		window.__naotaCatMap = graphColorMap(this._catMap);
		const links = (data.edges || []).map((edge) => ({ source: edge.source, target: edge.target }));

		const saved = graphLayoutLoad(query);
		const start = graphLayoutPlace(saved, nodes, links); // '', 'settle' or 'still'
		this._query = query;
		this._ticks = start && saved ? saved.ticks : 0;
		this._slow = Boolean(start && saved && saved.slow);

		if (!this.graph) this._build();

		this._fitted = false;
		// Fading in needs a redraw every frame for 0.7 s. A layout shown exactly as it was left is
		// drawn ONCE at full strength instead: each extra frame of a big graph stutters on a slow
		// machine, and a single frame caught mid-fade would stay dim.
		this._t0 = start === 'still' ? 0 : graphNow();
		try {
			this.graph.minZoom(0.05); // undo the last clamp so the new framing is not limited by it
		} catch (e) {}
		this._physicsFor(nodes.length, start);
		this.graph.graphData({ nodes, links });
		this.resize();
		if (start) this._fit(0); // the picture is already settled: frame it now
		if (start === 'still') this._fitted = true; // nothing will move, so that framing is final
		return data;
	}

	// Create the force-graph instance and wire its callbacks.
	_build() {
		if (!window.ForceGraph) throw new Error(graphTw('graph.lib_2d_missing'));
		const touchesHover = (link) =>
			graphEndId(link.source) === this._hoverId || graphEndId(link.target) === this._hoverId;
		const lib = ForceGraph()(this.container);
		lib.backgroundColor('rgba(0,0,0,0)');
		// Let the library skip frames when nothing changed; _nhipVe turns continuous drawing on
		// only while something actually moves. Drawing every frame forever cost a third of a CPU
		// core on an 844-note brain with nobody touching anything.
		lib.autoPauseRedraw(true);
		lib.nodeId('id');
		lib.nodeRelSize(1);
		// The hover target is wider than the dot, so dots are easy to point at.
		lib.nodeVal((node) => {
			const reach = (node.__radius || 4) + 5;
			return reach * reach;
		});
		lib.linkColor((link) => {
			if (this._hoverId == null) return graphInk.linkIdle;
			return touchesHover(link) ? graphInk.linkOn : graphInk.linkOff;
		});
		lib.linkWidth((link) => (this._hoverId != null && touchesHover(link) ? 1 : 0.4));
		lib.nodeCanvasObjectMode(() => 'replace');
		lib.nodeCanvasObject((node, paint, scale) => this._drawNode(node, paint, scale));
		lib.onNodeHover((node) => this._onHover(node));
		// A click only opens the note; the camera stays put.
		lib.onNodeClick((node) => {
			if (window.onGraphNodeClick) window.onGraphNodeClick(node);
		});
		lib.onNodeDrag(() => {
			this._engineOn = true; // dragging reheats the physics
		});
		lib.onNodeDragEnd((node) => {
			node.fx = null; // released dots drift back on their own
			node.fy = null;
			this._engineOn = true;
			this._syncLoop();
		});
		// No recentring on a background click, so dots on the rim stay clickable.
		lib.onBackgroundClick(() => {
			this._catFilter = null;
		});
		lib.minZoom(0.05);
		lib.maxZoom(3);
		lib.onEngineTick(() => {
			this._ticks = (this._ticks || 0) + 1;
			this._runTicks = (this._runTicks || 0) + 1;
		});
		lib.onEngineStop(() => this._onPhysicsStop());
		this.graph = lib;

		// Moderate repulsion, short links and a strong pull to the centre: a round, compact mass
		// like Obsidian's, with the dots still apart and stray clusters drawn in.
		try {
			lib.d3Force('charge').strength(-70);
		} catch (e) {}
		try {
			const linkForce = lib.d3Force('link');
			if (linkForce) linkForce.distance(26);
		} catch (e) {}
		try {
			lib.d3Force('gravity', graphCenterPull(0.1));
		} catch (e) {}
		this._ngheChuot();
		this.resize();
	}

	_onHover(node) {
		this._hoverId = node ? node.id : null;
		this._nhipVe(); // hovering a dot draws continuously; leaving it stops
		const neighbours = new Set();
		if (node) {
			for (const link of this.graph.graphData().links) {
				const from = graphEndId(link.source);
				const to = graphEndId(link.target);
				if (from === node.id) neighbours.add(to);
				else if (to === node.id) neighbours.add(from);
			}
		}
		this._nbrs = neighbours;
		this.container.style.cursor = node ? 'pointer' : 'grab';
	}

	_onPhysicsStop() {
		this._engineOn = false;
		this._rememberLayout();
		// Anything after this is the user's doing (a drag reheats it): back to the usual 5 s.
		try {
			this.graph.cooldownTime(NaotaGraph.cooldownFor(''));
		} catch (e) {}
		if (!this._fitted) {
			this._fitted = true;
			// If the user is already dragging or zooming the camera is theirs; leave it.
			if (!this._userMoved) this._fit(500);
		}
		this._syncLoop();
	}

	// Physics budget for a load. The warm-up runs in one block before the first frame, so its
	// length is felt as a freeze: 24 steps for small graphs (a few ms), fewer as they grow, none
	// when the layout was remembered.
	static warmupFor(count, remembered) {
		if (remembered) return 0;
		if (count > 1500) return 6;
		if (count > 600) return 12;
		return 24;
	}

	static cooldownFor(remembered) {
		if (remembered === 'still') return 0;
		return remembered ? 1500 : 5000;
	}

	_physicsFor(count, remembered) {
		if (!this.graph) return;
		// Every caller passes new data to the library right after this, which restarts its
		// physics, so the frame loop must be running.
		this._engineOn = true;
		this._syncLoop();
		const warmup = NaotaGraph.warmupFor(count, remembered);
		if (!remembered) this._ticks = warmup; // laid out from scratch: the count restarts
		// Bookkeeping for the speed check in _rememberLayout.
		this._runTicks = 0;
		this._runStart = graphNow();
		this._runBudget = NaotaGraph.cooldownFor(remembered);
		try {
			this.graph.warmupTicks(warmup);
		} catch (e) {}
		try {
			this.graph.cooldownTime(this._runBudget);
		} catch (e) {}
	}

	// Save where the dots stand, for the next opening. Called when the physics stops.
	_rememberLayout() {
		// A timelapse in progress is not a settled layout.
		if (!this.graph || !this._query || this._tlTimer) return false;
		// Only a run that used its whole budget tells us the machine's speed. One cut short (the
		// physics cooled early) or stretched (the tab was hidden and the loop paused) keeps the
		// earlier verdict.
		const allowed = this._runBudget || 0;
		const elapsed = graphNow() - (this._runStart || 0);
		const fullRun = allowed >= 1000 && elapsed >= allowed && elapsed <= allowed + 1500;
		if (fullRun) this._slow = NaotaGraph.slowRun(this._runTicks || 0, elapsed);
		try {
			return graphLayoutSave(
				this._query,
				this.graph.graphData().nodes,
				this._ticks || 0,
				this._slow,
			);
		} catch (e) {
			return false;
		}
	}

	// Was a run of `ticks` steps in `ms` too slow to be worth animating again?
	static slowRun(ticks, ms) {
		if (!(ms > 0)) return false;
		return (ticks * 1000) / ms < GRAPH_LAYOUT_SLOW_RATE;
	}

	_drawNode(node, paint, scale) {
		if (node.x == null || node.y == null) return;
		const at = graphNow();
		const fadeIn = this._t0 ? Math.min(1, (at - this._t0) / 700) : 1;
		const anyHover = this._hoverId != null;
		const isTarget = node.id === this._hoverId;
		const lit = isTarget || (anyHover && this._nbrs.has(node.id));
		const outsideCategory = this._catFilter && node.__cat !== this._catFilter && !lit;
		const faded = (anyHover && !lit) || outsideCategory;

		// A freshly added note grows in over half a second.
		let growth = 1;
		if (node.__born) {
			const age = (at - node.__born) / 500;
			if (age >= 1) node.__born = 0;
			else growth = age;
		}
		const spawn = 0.4 + 0.6 * growth;
		const idleBreath = 1 + 0.05 * Math.sin(at / 650 + (node.__phase || 0));
		const radius =
			(node.__radius || 5) *
			(isTarget ? 1.35 : 1) *
			idleBreath *
			graphBreath(this._thinking, this.level, at) *
			spawn;
		const alpha = (faded ? 0.14 : 1) * fadeIn * spawn;
		const tint = node.__tint || graphInk.fallback;

		// Glow (on the light theme an ink stain around the dot).
		const glowSize = radius * 2.4;
		paint.globalAlpha = alpha;
		paint.drawImage(
			graphGlowSprite(tint),
			node.x - glowSize / 2,
			node.y - glowSize / 2,
			glowSize,
			glowSize,
		);
		// Solid core.
		paint.globalAlpha = Math.min(1, alpha + 0.15);
		paint.beginPath();
		paint.arc(node.x, node.y, radius * 0.5, 0, Math.PI * 2);
		paint.fillStyle = isTarget ? graphInk.hoverCore : tint;
		paint.fill();
		paint.globalAlpha = 1;

		// Only the dot under the pointer gets a label. Labelling everything when zoomed in was
		// cluttered and made zooming stutter from drawing hundreds of strings a frame.
		if (!isTarget || !node.label) return;
		const labelY = node.y + radius + 2;
		paint.font = Math.max(9, 11 / scale) + 'px -apple-system, Segoe UI, sans-serif';
		paint.textAlign = 'center';
		paint.textBaseline = 'top';
		paint.globalAlpha = fadeIn;
		paint.lineWidth = 3 / scale;
		paint.strokeStyle = graphInk.labelHalo;
		paint.strokeText(node.label, node.x, labelY);
		paint.fillStyle = graphInk.labelText;
		paint.fillText(node.label, node.x, labelY);
		paint.globalAlpha = 1;
	}

	// Recolour nodes from the current palette and repaint. graphData is not replaced, so d3-force
	// does not restart: the map stays still and only its colours change.
	_recolor() {
		if (!this.graph) return;
		for (const node of this.graph.graphData().nodes || []) {
			if (node.__catIdx != null) node.__tint = graphSwatch(node.__catIdx);
			if (node.color) node.color = node.__tint || node.color;
		}
		// linkColor is a function, so handing it back is enough to wake the drawing loop.
		try {
			this.graph.linkColor(this.graph.linkColor());
		} catch (e) {}
		this._poke(300);
	}

	// Margin around the graph when framing it, as a share of the box rather than a fixed number.
	// A fixed 70 px per side suits a desktop (~900x700) but on a phone the brain box is about
	// 228 px tall, and 140 px of margin left 88 px for the whole graph. A tenth of the short side
	// gives desktops the same 70 px and phones about 23 px.
	_fitPad() {
		const box = this.container;
		const width = (box && box.clientWidth) || 800;
		const height = (box && box.clientHeight) || 600;
		return Math.min(70, Math.max(10, Math.round(Math.min(width, height) / 10)));
	}

	_fit(ms = 400) {
		if (!this.graph) return;
		this._poke(ms + 400); // the camera glides inside the library's loop
		try {
			this.graph.zoomToFit(ms, this._fitPad());
			// Afterwards, forbid zooming out past "everything fits". Read the zoom only once the
			// glide is over, or it would be a value from halfway through.
			setTimeout(() => {
				try {
					const fitted = this.graph.zoom();
					this.graph.minZoom(Math.min(fitted * 0.95, 1.2));
				} catch (e) {}
			}, ms + 100);
		} catch (e) {}
	}

	// Frame again on request (the brain box grew or shrank on a phone). The zoom floor from the
	// last framing belongs to the OLD box size and would stop a bigger box from zooming out
	// enough, so it is lifted first.
	refit(ms = 400) {
		if (!this.graph) return;
		this.resize();
		try {
			this.graph.minZoom(0.05);
		} catch (e) {}
		this._fit(ms);
	}

	resize() {
		if (!this.graph || !this.container) return;
		const holder = this.container.parentElement;
		const width = this.container.clientWidth || (holder ? holder.clientWidth : 800);
		const height = this.container.clientHeight || (holder ? holder.clientHeight : 600);
		if (width && height) this.graph.width(width).height(height);
		this._poke(300); // a new size clears the canvas
	}

	/*
	 * Drawing rhythm: draw every frame only while something really moves.
	 *
	 * Three things move the sphere: the voice (dots breathe with the level), the thinking pulse,
	 * and the pointer over the graph. Otherwise each frame is identical to the last one.
	 *
	 * A grace period follows the last movement: the level falls slowly (see setLevel), and
	 * freezing the instant the voice stops would catch the sphere mid-breath and look hung. By
	 * the end of the grace the swing is under 5%, too small to notice when it freezes.
	 */
	static get AN_HAN_MS() {
		return 1200;
	}

	// Watch the pointer on the container itself. This is a safety catch, not an optimisation:
	// the library detects which dot is under the pointer inside its own drawing loop, so if the
	// loop stops and only onNodeHover could restart it, hovering would never be detected again.
	// Listening on the container means touching the graph always restarts drawing.
	_ngheChuot() {
		const box = this.container;
		if (!box || this._listening) return;
		this._listening = true;
		const markOver = () => {
			if (this._synthetic) return;
			this._pointerOver = true;
			this._nhipVe();
		};
		box.addEventListener('pointerenter', markOver);
		box.addEventListener('pointermove', (event) => {
			markOver();
			// A press only counts as a drag past a few pixels: tapping a dot to open it should not
			// send the camera anywhere later.
			const from = this._pressStart;
			if (!this._pressing || !from) return;
			const travelled = Math.abs(event.clientX - from[0]) + Math.abs(event.clientY - from[1]);
			if (travelled > 8) this._userMoved = true;
		});
		box.addEventListener('pointerdown', (event) => {
			markOver();
			this._pressing = true;
			this._pointerKind = event.pointerType;
			this._cancelRecenter();
			this._pressStart = [event.clientX, event.clientY];
		});
		box.addEventListener('pointerleave', (event) => {
			this._pointerOver = false;
			this._dropHover();
			this._nhipVe();
			// A mouse leaving the sphere means it is done looking: start the recentre countdown.
			if (event && event.pointerType === 'mouse') this._scheduleRecenter();
		});
		// Releasing after a drag starts the countdown too. pointerup is heard on window because a
		// finger can lift outside the graph.
		const release = () => {
			if (!this._pressing) return;
			this._pressing = false;
			this._scheduleRecenter();
		};
		if (typeof window.addEventListener === 'function') {
			window.addEventListener('pointerup', release);
			window.addEventListener('pointercancel', release);
		}
		box.addEventListener(
			'wheel',
			() => {
				this._userMoved = true;
				this._pointerKind = 'mouse';
				this._scheduleRecenter();
			},
			{ passive: true },
		);
	}

	// The library has no "pointer left" event of its own and remembers the last position it saw,
	// so the dot under that spot stayed hovered after the pointer left: its links stayed lit and,
	// since a hovered dot keeps drawing on, the graph drew every frame until the pointer came
	// back (88% of a phone's main thread, idle). A fake move far off the canvas makes the next
	// frame report "nothing hovered".
	_dropHover() {
		const box = this.container;
		if (this._hoverId == null || !box) return;
		if (typeof box.querySelector !== 'function' || typeof PointerEvent !== 'function') return;
		const canvas = box.querySelector('canvas');
		if (!canvas) return;
		this._synthetic = true; // our own move listener must not take this for the pointer returning
		try {
			const farAway = { bubbles: true, clientX: -100000, clientY: -100000, pointerType: 'mouse' };
			canvas.dispatchEvent(new PointerEvent('pointermove', farAway));
		} catch (e) {
			// No synthetic events here; the next real move clears the hover.
		}
		this._synthetic = false;
	}

	/*
	 * Drag freely, and a few seconds after letting go the whole graph glides back to the middle,
	 * framed as when it opened, so nobody has to hunt for it again on a small phone screen. With
	 * a mouse still resting on the sphere the user is studying an area, so the countdown waits
	 * for the mouse to leave. It only ever follows a drag or zoom by the user: the camera never
	 * moves when nobody touched it.
	 */
	static get VE_GIUA_MS() {
		return 3000;
	}

	_cancelRecenter() {
		if (!this._recenterTimer) return;
		clearTimeout(this._recenterTimer);
		this._recenterTimer = null;
	}

	_scheduleRecenter() {
		this._cancelRecenter();
		if (!this._userMoved) return;
		this._recenterTimer = setTimeout(() => {
			this._recenterTimer = null;
			if (this._pressing) return; // still held: the next release schedules again
			if (this._pointerOver && this._pointerKind === 'mouse') return; // wait for the mouse to leave
			this._userMoved = false;
			this.refit(700);
		}, NaotaGraph.VE_GIUA_MS);
	}

	_nhipVe() {
		const moving =
			this.level > 0.02 || this._thinking || this._hoverId != null || this._pointerOver;
		const clock = graphNow();
		if (moving) this._lastActive = clock;
		const graceLeft = NaotaGraph.AN_HAN_MS - (clock - (this._lastActive || 0));
		const wanted = moving || graceLeft > 0;
		// While only the grace period keeps drawing on, check again when it runs out. Nothing
		// else would: this runs on events, and the voice no longer calls setLevel on silent
		// frames, so the last event used to leave the graph drawing every frame for good.
		if (this._graceTimer) {
			clearTimeout(this._graceTimer);
			this._graceTimer = null;
		}
		if (wanted && !moving) {
			this._graceTimer = setTimeout(() => {
				this._graceTimer = null;
				this._nhipVe();
			}, graceLeft + 20);
			// Under node (tests) the timer must not keep the process alive.
			if (this._graceTimer && typeof this._graceTimer.unref === 'function')
				this._graceTimer.unref();
		}
		if (wanted === this._veLienTuc) return; // unchanged: leave the library alone
		this._veLienTuc = wanted;
		if (this.graph) {
			try {
				this.graph.autoPauseRedraw(!wanted);
			} catch (e) {}
		}
		this._syncLoop();
	}

	/*
	 * Let the library's own frame loop sleep too.
	 *
	 * autoPauseRedraw only skips the drawing; the library still requests every frame to check
	 * whether to draw, and every such frame also ticks all CSS animations on the page (21% of a
	 * phone's main thread on an untouched home screen). So when nothing moves, the physics is
	 * idle and no camera glide is pending, the loop is paused. Anything that can change the
	 * picture wakes it: _nhipVe (voice, thinking, pointer), new data and drags (_engineOn), and
	 * _poke for one-off redraws (camera glide, new size, colours, a lit category). If the
	 * library never confirms a stop, the loop simply keeps running as it always did.
	 */
	_loopNeeded(clock) {
		if (this._veLienTuc || this._engineOn || this._tlTimer) return true;
		return clock < (this._pokeUntil || 0);
	}

	_syncLoop() {
		// Parked: another page is in front and console.js paused the graph.
		if (!this.graph || this._parked) return;
		const clock = graphNow();
		if (this._pokeTimer) {
			clearTimeout(this._pokeTimer);
			this._pokeTimer = null;
		}
		if (!this._loopNeeded(clock)) {
			if (this._loopOff) return;
			this._loopOff = true;
			try {
				this.graph.pauseAnimation();
			} catch (e) {}
			return;
		}
		if (this._loopOff) {
			this._loopOff = false;
			try {
				this.graph.resumeAnimation();
			} catch (e) {}
		}
		if (this._veLienTuc || this._engineOn || this._tlTimer) return;
		// Awake only for a one-off redraw: look again once that is over.
		this._pokeTimer = setTimeout(
			() => {
				this._pokeTimer = null;
				this._syncLoop();
			},
			(this._pokeUntil || 0) - clock + 20,
		);
		if (this._pokeTimer && typeof this._pokeTimer.unref === 'function') this._pokeTimer.unref();
	}

	// Keep the loop awake for `ms`: something is about to be drawn that no event announces.
	_poke(ms) {
		const until = graphNow() + (ms || 300);
		this._pokeUntil = Math.max(this._pokeUntil || 0, until);
		this._syncLoop();
	}

	pause() {
		this._parked = true;
		if (!this.graph) return;
		try {
			this.graph.pauseAnimation();
		} catch (e) {}
	}

	wake() {
		this._parked = false;
		this._loopOff = true; // pause() stopped it, whatever the state was before
		this._poke(300); // one redraw on return (the size may have changed), then sleep if idle
	}

	resume() {
		this.wake();
	}

	setThinking(active) {
		this._thinking = Boolean(active);
		this._nhipVe();
	}

	// Voice level for the breathing, smoothed first. The raw level is a coarse spectrum average
	// read 60 times a second and jumps around every frame; multiplied straight into each radius
	// it made the sphere shake. Like a VU meter it rises fast (catches the start of speech) and
	// falls slowly (does not drop to nothing in the gap between two words).
	setLevel(input) {
		const target = Math.min(1, Math.max(0, input || 0));
		const current = this.level || 0;
		const rate = target > current ? 0.3 : 0.06;
		this.level = current + rate * (target - current);
		this._nhipVe();
	}

	// Light up one category (clicking a label such as PERSONAL or SALES). null clears it.
	spotlightCategory(cat) {
		this._catFilter = cat ? graphCategoryName(cat) : null;
		// The clicked label sits outside the canvas, so no pointer event woke the graph: repaint.
		try {
			if (this.graph) this.graph.linkColor(this.graph.linkColor());
		} catch (e) {}
		this._poke(300);
		return this._catFilter;
	}

	nodeStats() {
		if (!this.graph) return { nodes: 0, links: 0 };
		const { nodes, links } = this.graph.graphData();
		return { nodes: nodes.length, links: links.length };
	}

	/*
	 * "Life of the brain" timelapse: the map is rebuilt from empty, notes appearing in the order
	 * they were created. Their coordinates are wiped so d3 lays them out from nothing and the map
	 * grows organically. A link appears once both of its ends exist. Runs only when the user asks.
	 *
	 * The pace is FIXED per note rather than a fixed total, so a fuller brain makes a longer film,
	 * calm like leafing through an album. The owner asked for exactly this; 160 ms per note was
	 * chosen after 320 ms felt sluggish. Do not change it back to a total duration.
	 */
	startTimelapse(perNoteMs = 160) {
		if (!this.graph || this._tlTimer) return false;
		const full = this.graph.graphData();
		if (!full.nodes.length) return false;
		this._tlFull = { nodes: full.nodes, links: full.links }; // restored on stop or at the end
		const byBirth = [...full.nodes].sort((a, b) => (a.t || 0) - (b.t || 0));
		for (const node of byBirth) {
			delete node.x;
			delete node.y;
			delete node.vx;
			delete node.vy;
			node.fx = null;
			node.fy = null;
		}
		const shown = new Set();
		let count = 0;
		// A 24-step warm-up on each of hundreds of data swaps would stutter: none while it plays.
		try {
			this.graph.warmupTicks(0);
		} catch (e) {}
		this.graph.graphData({ nodes: [], links: [] }); // an empty brain wakes up
		this._engineOn = true;
		this._tlTimer = setInterval(() => {
			const newborn = byBirth[count];
			shown.add(newborn.id);
			newborn.__born = graphNow();
			count += 1;
			const visibleLinks = this._tlFull.links.filter(
				(link) => shown.has(graphEndId(link.source)) && shown.has(graphEndId(link.target)),
			);
			this.graph.graphData({ nodes: byBirth.slice(0, count), links: visibleLinks });
			if (count >= byBirth.length) this.stopTimelapse(); // the film is over
		}, perNoteMs);
		this._syncLoop();
		return true;
	}

	stopTimelapse() {
		if (this._tlTimer) {
			clearInterval(this._tlTimer);
			this._tlTimer = null;
		}
		if (this._tlFull) {
			// The dots stand where the film left them: a short settle, no warm-up.
			this._physicsFor(this._tlFull.nodes.length, 'settle');
			this.graph.graphData(this._tlFull);
			this._tlFull = null;
		}
		try {
			window.dispatchEvent(new Event('naota-timelapse-end'));
		} catch (e) {}
	}

	get timelapseRunning() {
		return Boolean(this._tlTimer);
	}

	addOrUpdate(node, linkTargets, isNew) {
		if (!this.graph || !node || !node.id) return { created: false };
		const data = this.graph.graphData();
		const targets = linkTargets || [];
		const findNode = (id) => data.nodes.find((other) => other.id === id);
		let entry = findNode(node.id);
		if (entry) {
			entry.label = node.label;
			entry.path = node.path;
			entry.links = node.links;
			entry.color = node.color;
			this._prep([entry]);
		} else {
			entry = { ...node };
			this._prep([entry]);
			entry.__born = graphNow(); // grows in
			// Appear next to a note it links to, not in the middle of the map.
			const neighbour = targets.map(findNode).find((other) => other && typeof other.x === 'number');
			if (neighbour && typeof entry.x !== 'number') {
				const [dx, dy] = graphJitter(entry.id);
				entry.x = neighbour.x + dx;
				entry.y = neighbour.y + dy;
			}
			data.nodes.push(entry);
		}
		// Only link to nodes that really exist. force-graph throws "node not found" and its whole
		// drawing loop dies on a link to nowhere, and that happens in real life: a note left out
		// for having no links, a note just deleted, a bash `[[ ... ]]` read as a wikilink. The
		// server no longer sends those, but one bad link end must never be able to kill the graph.
		const existing = new Set(data.nodes.map((other) => other.id));
		for (const targetId of targets) {
			if (!existing.has(targetId)) continue;
			const alreadyLinked = data.links.some((link) => {
				const from = graphEndId(link.source);
				const to = graphEndId(link.target);
				return (from === node.id && to === targetId) || (from === targetId && to === node.id);
			});
			if (!alreadyLinked) data.links.push({ source: node.id, target: targetId });
		}
		// One note joining a laid-out map gets a short settle, not a warm-up over every dot (that
		// froze a large brain each time Naota wrote a note).
		this._physicsFor(data.nodes.length, 'settle');
		this.graph.graphData({ nodes: data.nodes, links: data.links });
		return { created: Boolean(isNew) };
	}
}

window.NaotaGraph = NaotaGraph;
// Exposed for tests: the remembered-layout helpers.
NaotaGraph._layoutMemory = {
	load: graphLayoutLoad,
	save: graphLayoutSave,
	apply: graphLayoutPlace,
	KEY: GRAPH_LAYOUT_PREFIX,
	INDEX: GRAPH_LAYOUT_INDEX,
	KEEP: GRAPH_LAYOUT_KEEP,
	HIT: GRAPH_LAYOUT_MIN_SHARE,
	SETTLED_TICKS: GRAPH_LAYOUT_SETTLED,
	SLOW_RATE: GRAPH_LAYOUT_SLOW_RATE,
};
