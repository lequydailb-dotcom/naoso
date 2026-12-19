/* pet.js: Naota's mascot, a small face tucked half out of a screen edge on every page.

   It is presence, not decoration: it follows the pointer, blinks, and its eyes tell the real
   state of the reply turn (listening, thinking, writing, speaking, error). The state is never
   invented here: app.js calls NaotaPet.setState() from setOrbState(), so the mascot and the
   orb always say the same thing.

   Shapes and colours come from the naota-avatar-v3.html sketch, trimmed for a small size: the
   orbit is ONE dashed path that scrolls its dash offset, not the sketch's 144 segments, whose
   fading trail nobody sees at 56px but every device pays for on each frame.

   Click slides it out with a quick menu, click again tucks it in; drag moves it and on release
   it snaps to the nearest edge. Look and position are kept in localStorage (no flash on load)
   and in settings.dashboard.pet on the server (so they follow the person, not the device).

   Never put the long dash character anywhere in this file. */
(function () {
	'use strict';

	const STORAGE_KEY = 'naota.pet';
	// Pointer travel (px) before a press counts as a drag instead of a click.
	const DRAG_THRESHOLD = 16;

	// ---- Catalogues: shapes, palettes, sizes, eye colours ----
	// Shape outlines live in a 320x320 box centred on 160/160.
	const outline = (key, d) => ({ key, d });
	var SHAPES = {
		circle: outline('pet.shape.circle', 'M160 82 A78 78 0 1 1 160 238 A78 78 0 1 1 160 82 Z'),
		square: outline(
			'pet.shape.square',
			'M111 85 H209 Q235 85 235 111 V209 Q235 235 209 235 H111 Q85 235 85 209 V111 Q85 85 111 85 Z',
		),
		triangle: outline(
			'pet.shape.triangle',
			'M147 85 Q160 64 173 85 L244 211 Q256 234 230 234 H90 Q64 234 76 211 Z',
		),
		cloud: outline(
			'pet.shape.cloud',
			'M105 224 C62 224 54 171 84 155 C71 119 102 92 131 106 C149 66 209 81 214 118 C255 110 273 160 246 182 C258 219 219 244 191 226 C167 249 127 246 105 224 Z',
		),
		pentagon: outline(
			'pet.shape.pentagon',
			'M150 80 Q160 73 170 80 L235 127 Q244 133 240 145 L216 222 Q213 232 201 232 H119 Q107 232 104 222 L80 145 Q76 133 85 127 Z',
		),
		// A chubby star. Its inner radius is 0.60 of the outer one (a textbook star is 0.38), so
		// the arms are short and wide, and all ten corners are rounded with Q curves. Past 0.65
		// the arms melt and it reads as a lumpy pentagon. The whole path is scaled 1.17x about
		// the centre: a star covers less area than a circle, and since the eyes are one size for
		// every shape they looked oversized on it. 1.17x brings the area close to the pentagon;
		// any larger and the picker's ring touches the frame (radius 118).
		star: outline(
			'pet.shape.star',
			'M145 81 Q160 59.4 175 81 L177.9 85.1 Q195.8 110.7 225.8 119.9 L230.6 121.3 Q255.7 128.9 239.8 149.8 L236.8 153.8 Q217.9 178.8 218.5 210.1 L218.6 215.1 Q219.1 241.4 194.3 232.8 L189.6 231.1 Q160 220.8 130.4 231.1 L125.7 232.8 Q100.9 241.4 101.4 215.1 L101.5 210.1 Q102.1 178.8 83.2 153.8 L80.2 149.8 Q64.3 128.9 89.4 121.3 L94.2 119.9 Q124.2 110.7 142.1 85.1 Z',
		),
	};

	// Each palette carries both themes as [body, orbit ring, spare]; `sun` is the light theme,
	// `moon` the dark one (picked by naotaTheme), so the mascot never glares on a dark page.
	//
	// The dark tone is DERIVED from the light one: same hue, saturation x0.88, lightness moved
	// into the 58-78% band. Hand-picked pairs drifted before (dark "amber" slid from orange to
	// yellow) and pushed every colour into the same washed pastel, which also swallowed the
	// orange mascot. Keeping the hue keeps orange orange; the lower band still avoids glare.
	// When you change a swatch, update BOTH tones so they keep following the rule.
	const tones = (key, sun, moon) => ({ key, sun: sun.split(' '), moon: moon.split(' ') });
	var PALETTES = {
		amber: tones('pet.color.amber', '#F28C28 #F7C98F #F7E3CF', '#EBA35D #EEC297 #2D251D'),
		pearl: tones('pet.color.pearl', '#E3DCCF #B8AA95 #EAE4D9', '#D4CBBA #E7E2DA #2D271D'),
		clay: tones('pet.color.clay', '#B76A4B #E5AA87 #EEDDD2', '#BF8771 #D0AC9D #2D221D'),
		rose: tones('pet.color.rose', '#CB6576 #F2ABAE #F2DCE0', '#D28C98 #E1BAC0 #2D1D20'),
		honey: tones('pet.color.honey', '#D5A32D #F3D381 #F2E7C8', '#D4B05B #DEC68F #2D281D'),
		sage: tones('pet.color.sage', '#639574 #AAD2A9 #DDE9DC', '#81A78E #A6BFAF #1E2C23'),
		jade: tones('pet.color.jade', '#379E90 #8FD6C5 #D7EBE4', '#66C1B5 #95D0C8 #1D2D2B'),
		blue: tones('pet.color.blue', '#548EC5 #A4CDEB #DCE7F0', '#7CA5CB #AAC3DA #1D252D'),
		lavender: tones('pet.color.lavender', '#9272C2 #C9B2E7 #E8DFF1', '#AC96CC #CDC0DF #231D2D'),
		pink: tones('pet.color.pink', '#C67FAB #EDB9D6 #F0DFE9', '#D1A2BF #E4CCDB #2D1D27'),
		slate: tones('pet.color.slate', '#7B8794 #B8C4CD #E0E4E8', '#969EA7 #B7BDC3 #222528'),
		cocoa: tones('pet.color.cocoa', '#79604F #BFA38A #E8DFD5', '#A89080 #C0B0A5 #2C241E'),
		// NAOTA yellow is the brand colour (since 1.60.0): the #FCCB1D of the logo's "N"
		// (dashboard/logo.svg). Its dark tone follows the shared rule.
		naota: tones('pet.color.naota', '#FCCB1D #FBDE74 #FBF2D0', '#F0CA42 #EAD27B #2D291D'),
		// Orange is the OLD star logo (body #FD6100, rim #FBBA9C), kept as a choice. Its dark
		// tone is set by hand a little brighter than the rule (which gave a pale #F59C65 that no
		// longer looked like the logo); it still passes test_pet_bang_mau: same hue, no glare.
		cam: tones('pet.color.cam', '#FD6100 #FBBA9C #F6DBD0', '#F76F1C #F2AD8D #2D221D'),
		nang: tones('pet.color.nang', '#F5D014 #F6E27E #F6EFD0', '#ECD14B #EDDC87 #2D2A1D'),
		chanh: tones('pet.color.chanh', '#93B12F #C0D775 #E9EFD7', '#B1CB5D #C6D68F #292D1D'),
		bacha: tones('pet.color.bacha', '#38B286 #81D4B6 #D8EDE6', '#63C5A2 #92D3BB #1D2D27'),
		thanhthien: tones('pet.color.thanhthien', '#1EA3C8 #6BCBE5 #D4EBF2', '#4EBBDA #85CCE0 #1D2A2D'),
		cham: tones('pet.color.cham', '#4052C9 #969FDF #D8DBEE', '#6A77CC #9BA3D9 #1D1F2D'),
		tim: tones('pet.color.tim', '#AD55C3 #D3A6DE #E9D9ED', '#BA7CCA #D0AAD9 #2A1D2D'),
		ruby: tones('pet.color.ruby', '#D83137 #E78E91 #F1D5D6', '#D76064 #E09497 #2D1D1D'),
	};
	// END OF CATALOGUE (tests slice the shapes and palettes up to this line)

	// Body size is a px number set by a slider. The named steps remain as anchors: an old
	// config that saved "vua" or "rat_lon" maps to that step's px, so nobody's mascot changes
	// size after an update, and the slider labels itself with the nearest step. The default is
	// 72 ("vua"): 56px, shrunk to 46px on phones, was far too small on an iPhone. Narrow
	// screens keep the chosen size, since a fingertip is bigger than a mouse pointer.
	const SIZE_MIN = 44;
	const SIZE_MAX = 150;
	const SIZES = {
		nho: { key: 'pet.size.nho', px: 52 },
		vua: { key: 'pet.size.vua', px: 72 },
		lon: { key: 'pet.size.lon', px: 96 },
		rat_lon: { key: 'pet.size.rat_lon', px: 124 },
	};

	// Eye colour is the owner's choice: two ready colours plus a CUSTOM one by colour code.
	// (Partner avatars do not follow it; they still derive theirs from the body.) The eyes are
	// the whole face here, there is no mouth. Each entry carries its own i18n key and the UI
	// looks the label up through it: a key built by string concatenation is invisible to the
	// i18n scanner, so a missing label would reach the user unnoticed.
	const EYE_COLORS = {
		den: { key: 'pet.eye.den', mau: '#201e1e' },
		trang: { key: 'pet.eye.trang', mau: '#ffffff' },
	};
	// Five strong colours from older versions; a config still holding one becomes "custom"
	// with that exact code, so the eyes do not change colour after the update.
	const RETIRED_EYE_COLORS = {
		nau: '#5a3a28',
		xanh: '#2a62b0',
		ngoc: '#16806f',
		tim: '#6f45a8',
		vang: '#c2870f',
	};

	// Eye size is a factor on the eye radius, for every shape. Bigger eyes change the
	// character (calm to wide-eyed). Capped at 1.5: at 1.7 the two eyes touched in the middle,
	// and fully overlapped while tucked against the edge. The named steps are anchors for old
	// configs and labels for the slider.
	const EYE_MIN = 0.8;
	const EYE_MAX = 1.5;
	const EYE_SIZES = {
		thuong: { key: 'pet.eyesize.thuong', k: 1 },
		to: { key: 'pet.eyesize.to', k: 1.25 },
		rat_to: { key: 'pet.eyesize.rat_to', k: 1.5 },
	};

	// The official mascot is the NAOTA rounded square in NAOTA yellow, same as the logo (since
	// 1.60.0; before that it was the old orange star). `color` and `eyeColor` hold the custom
	// swatches even while a ready colour is chosen, so picking "custom" again brings back the
	// last one. `look` is the generation of these defaults (see normalize). `image` is the
	// owner's own picture from /avatars ("" = drawn face); `favicon` puts it on the tab too.
	const LOOK = 2;
	const DEFAULTS = {
		enabled: true,
		shape: 'square',
		palette: 'naota',
		side: 'right',
		pos: 0.62,
		size: 72,
		eye: 'den',
		eyeSize: 1,
		color: '#fccb1d',
		eyeColor: '#2a62b0',
		image: '',
		favicon: true,
		look: LOOK,
	};
	// Same naming rule as server/avatar_upload.py: 20 hex chars of a content hash + image type.
	const PICTURE_NAME = /^[0-9a-f]{20}\.(png|jpg|webp|gif)$/;
	const isPictureName = (name) => typeof name === 'string' && PICTURE_NAME.test(name);

	// ---- The glance: the character's signature ----
	// At rest the mascot does not stare ahead, it glances up and to the side as in the static
	// logo; a straight stare looks vacant. GLANCE_* are viewBox units (320 box, body radius 78)
	// for still portraits. REACH_* is how far the eyes can travel, wide enough for the pointer
	// to pull them across. The resting pose is the glance expressed on the -1..1 reach scale,
	// so after the pointer leaves the eyes drift back to it, not to the centre.
	const GLANCE_X = 16;
	const GLANCE_Y = -12;
	const REACH_X = 24;
	const REACH_Y = 18;
	const REST_Y = GLANCE_Y / REACH_Y;
	// Random wander around the resting pose. Kept small, or the glance turns into just one more
	// random direction and the signature is lost.
	const WANDER_X = 0.17;
	const WANDER_Y = 0.13;
	// The resting glance points INTO the screen: tucked on the right edge it looks left and the
	// other way round. A fixed sign made a right-edge mascot stare out past the screen border.
	const restX = () => (cfg.side === 'left' ? GLANCE_X : -GLANCE_X) / REACH_X;

	// ---- Expressions live in the eyes only ----
	// Each entry draws ONE eye around (0,0); drawEyes() places the pair side by side, nearer
	// together while tucked. A two-item array means the left and right eye differ.
	function oval(rx, ry, cy, cx) {
		const centre = (cx ? ` cx="${cx}"` : '') + (cy ? ` cy="${cy}"` : '');
		return `<ellipse${centre} rx="${rx}" ry="${ry}"/>`;
	}
	const line = (d) => `<path class="pet-line" d="${d}"/>`;
	const EYES = {
		neutral: oval(7.2, 17.5),
		curious: oval(8.4, 21, -2),
		excited: oval(9.2, 22.5, -1),
		// Thinking: pupils up and to the side, one a little narrower, digging through memory.
		thinking: [oval(6.4, 15, -8, 2), oval(7.6, 18, -9, 2)],
		happy: line('M-9 6 Q0 -7 9 6'),
		// Half-closed while thinking: two dashes, SHORTER than a blink and slightly raised. If it
		// looked like a blink, a real blink in the middle of thinking would read as a stutter.
		nghi: line('M-7 -1 H7'),
		sleepy: line('M-9 6 H9'),
		sad: line('M-9 -2 Q0 -10 9 -2'),
		suspicious: [line('M-9 -3 H9'), line('M-9 2 H9')],
		blink: line('M-9 0 H9'),
		// The mic caught a voice: rounder and wider than "curious", so speaking visibly lands.
		hearing: oval(9.6, 23.5, -2),
		// Writing the answer (text is streaming in): eyes down, as if taking notes.
		viet: oval(7, 14.5, 7),
		wink: [line('M-9 3 Q0 -7 9 3'), oval(7.2, 17.5)],
		surprised: oval(10.5, 12.5),
		// Heart eyes after a run of petting clicks.
		love: '<path d="M0 11 C-15 0 -13 -13 -5.5 -13 C-2 -13 0 -10 0 -7.5 C0 -10 2 -13 5.5 -13 C13 -13 15 0 0 11 Z"/>',
		// Straining, "><": both eyes squeezed into points aimed at the middle, as if squeezing
		// out an answer. Comes with a small shake (data-mat in CSS).
		gang: [line('M-8 -9 L6 0 L-8 9'), line('M8 -9 L-6 0 L8 9')],
		dizzy: line('M-8 -8 L8 8 M8 -8 L-8 8'),
	};

	// While THINKING the eyes cycle through these instead of freezing on one, which after half a
	// minute looks like two stickers. "nghi" (the dashes) is the favourite; "gang" stays the
	// shortest because a long strain reads as pain. Leave one entry to stop the cycling.
	// The first entry must equal STATES.thinking.eyes.
	const THINK_EYES = ['thinking', 'nghi', 'gang'];
	const THINK_HOLD = [1500, 1200, 1000]; // ms per pose, plus a little randomness

	// Real turn state (sent by app.js) -> eyes and orbit ring. `spin` is degrees per second,
	// `dashes` the dash pattern on pathLength 360, `opacity` the ring opacity. Stroke and
	// colour are CSS's job (.pet-ring by data-state). Resting states are deliberately faint and
	// every working state fully opaque: at 0.6-0.95 with a thin pale stroke nobody could tell
	// whether the mascot was busy.
	// FEW LONG STREAKS: "44 46" is a 90 cycle, 4 streaks around the body. 16-24 small dots
	// looked like fairy lights at large sizes. Keep each cycle a divisor of 360, or the seam
	// where the loop closes shows a streak of a different length.
	const STATES = {
		idle: { eyes: 'neutral', spin: 7, dashes: '286 74', opacity: 0.45 }, // one long streak
		listening: { eyes: 'curious', spin: 26, dashes: '44 46', opacity: 1 },
		// The mic hears speech (voice turn: user_speaking): faster, denser, wide eyes, plus a
		// small nod for every new word (see react('nghe')).
		hearing: { eyes: 'hearing', spin: 64, dashes: '30 15', opacity: 1 },
		writing: { eyes: 'viet', spin: 30, dashes: '72 18', opacity: 1 },
		waiting: { eyes: 'curious', spin: 12, dashes: '30 60', opacity: 1 },
		thinking: { eyes: 'thinking', spin: 108, dashes: '100 80', opacity: 1 },
		speaking: { eyes: 'happy', spin: 18, dashes: '56 34', opacity: 1 },
		paused: { eyes: 'sleepy', spin: 4, dashes: '286 74', opacity: 0.35 },
		reconnecting: { eyes: 'suspicious', spin: 40, dashes: '24 36', opacity: 1 }, // restless
		error: { eyes: 'sad', spin: 0, dashes: '286 74', opacity: 1 },
	};

	// Short reactions: an expression held for `ms`, then back to the real state, plus a body
	// move (`motion`, see .pet[data-anim] in style.css). None of them changes the real state.
	//   click = tapped while out; xong = a turn just got its answer; choang = frantic tapping;
	//   thuc  = poked awake while dozing.
	const REACTIONS = {
		click: { eyes: ['happy', 'wink', 'surprised', 'love', 'gang'], ms: 1300, motion: 'squish' },
		xong: { eyes: ['happy'], ms: 1700, motion: 'hop' },
		choang: { eyes: ['dizzy'], ms: 1500, motion: 'shake' },
		thuc: { eyes: ['surprised'], ms: 700, motion: 'squish' },
	};
	// Idle this long (ms) and it dozes off. Only while idle: never while listening or talking.
	const DOZE_AFTER = 90000;

	// ---- Live state ----
	let root = null;
	let bodyButton = null;
	let menuBox = null;
	let ringPath = null;
	let facePath = null;
	let eyesGroup = null;
	let rigGroup = null;
	let clipShape = null;
	let photoImage = null;
	let cfg = Object.assign({}, DEFAULTS);
	let state = 'idle';
	let mood = 'neutral';
	let blinking = false;
	let frameId = 0;
	let lastFrame = 0;
	let ringAngle = 0;
	let ringSpeed = STATES.idle.spin;
	let ringTarget = STATES.idle.spin;
	let nextBlink = 0;
	let nextGlance = 0;
	let reactionEnds = 0;
	let nextThinkSwap = 0;
	let thinkPhase = 0;
	// Where the pointer pulls the eyes (aim) and where they are now (gaze), both -1..1.
	let aimX = 0;
	let aimY = 0;
	let gazeX = 0;
	let gazeY = 0;
	// The idle wander on top of the gaze: current value and where it is heading.
	let glanceX = 0;
	let glanceY = 0;
	let glanceToX = 0;
	let glanceToY = 0;
	let pointerAt = 0;
	let drag = null; // { id, x0, y0, dy, moved } while a press is in progress
	let reactionEyes = ''; // eyes of the reaction being played, '' when none
	let cheerPending = false; // answered while still being read aloud: cheer once it ends
	let activeAt = 0; // last time someone touched the page
	let dozing = false;
	let nodUntil = 0; // end of the small nod for a newly heard word
	let recentTaps = [];
	let hovered = false;
	let motionTimer = 0;
	let reducedMotion = null;

	// ---- Small helpers ----
	function tr(key, fallback) {
		let text;
		try {
			text = window.t ? window.t(key) : key;
		} catch (e) {
			return fallback || key;
		}
		return text && text !== key ? text : fallback || key;
	}
	const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
	const lerp = (from, to, amount) => from + (to - from) * amount;
	const HTML_ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (s) => String(s == null ? '' : s).replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch]);
	const clock = () => (typeof performance !== 'undefined' ? performance.now() : 0);
	const motionReduced = () => !!(reducedMotion && reducedMotion.matches);

	// A valid colour code becomes lowercase "#rrggbb", anything else "". Accepts "#abc" and a
	// missing "#", because people paste codes from everywhere.
	function hex(value) {
		let code = String(value == null ? '' : value)
			.trim()
			.replace(/^#/, '')
			.toLowerCase();
		if (/^[0-9a-f]{3}$/.test(code)) code = code.replace(/./g, '$&$&');
		return /^[0-9a-f]{6}$/.test(code) ? '#' + code : '';
	}
	// Body size from px or an old step name ("vua"...), clamped.
	function bodySize(value) {
		if (typeof value === 'string' && SIZES[value]) return SIZES[value].px;
		const px = Number(value);
		if (!isFinite(px) || px <= 0) return DEFAULTS.size;
		return Math.round(clamp(px, SIZE_MIN, SIZE_MAX));
	}
	// Eye factor from a number or an old step name ("to"...), clamped and rounded to two
	// decimals so it compares equal with what the server reads back.
	function eyeFactor(value) {
		if (typeof value === 'string' && EYE_SIZES[value]) return EYE_SIZES[value].k;
		const k = Number(value);
		if (!isFinite(k) || k <= 0) return 1;
		return Math.round(clamp(k, EYE_MIN, EYE_MAX) * 100) / 100;
	}

	// ---- Custom colour: both theme tones from ONE code ----
	// Same rule the ready palettes are locked to (test_pet_bang_mau.js): the dark tone keeps the
	// hue, saturation x0.88, lightness 58-78%. A typed colour stays calm on a dark page and an
	// orange stays orange in both themes.
	function toHsl(color) {
		const [r, g, b] = [1, 3, 5].map((at) => parseInt(color.slice(at, at + 2), 16) / 255);
		const top = Math.max(r, g, b);
		const bottom = Math.min(r, g, b);
		const light = (top + bottom) / 2;
		if (top === bottom) return [0, 0, light];
		const span = top - bottom;
		const sat = light > 0.5 ? span / (2 - top - bottom) : span / (top + bottom);
		let hue;
		if (top === r) hue = (g - b) / span + (g < b ? 6 : 0);
		else if (top === g) hue = (b - r) / span + 2;
		else hue = (r - g) / span + 4;
		return [hue * 60, sat, light];
	}
	function fromHsl(hue, sat, light) {
		const s = clamp(sat, 0, 1);
		const l = clamp(light, 0, 1);
		const chroma = (1 - Math.abs(2 * l - 1)) * s;
		const mid = chroma * (1 - Math.abs(((hue / 60) % 2) - 1));
		const floor = l - chroma / 2;
		const sector = Math.min(5, Math.max(0, Math.floor(hue / 60)));
		const rgb = [
			[chroma, mid, 0],
			[mid, chroma, 0],
			[0, chroma, mid],
			[0, mid, chroma],
			[mid, 0, chroma],
			[chroma, 0, mid],
		][sector];
		const byte = (part) =>
			Math.round((part + floor) * 255)
				.toString(16)
				.padStart(2, '0');
		return '#' + rgb.map(byte).join('');
	}
	function tonesFromColor(color) {
		const [hue, sat, light] = toHsl(color);
		const darkSat = sat * 0.88;
		const darkLight = 0.58 + 0.2 * light;
		const sun = [
			color,
			fromHsl(hue, sat * 0.85, Math.min(0.8, light + 0.22)),
			fromHsl(hue, sat * 0.5, 0.9),
		];
		const moon = [
			fromHsl(hue, darkSat, darkLight),
			fromHsl(hue, darkSat * 0.75, Math.min(0.8, darkLight + 0.08)),
			fromHsl(hue, Math.min(darkSat, 0.22), 0.15),
		];
		return { sun, moon };
	}
	function isLight() {
		try {
			return !!(window.naotaTheme && window.naotaTheme.isLight());
		} catch (e) {
			return false;
		}
	}
	// [body, ring, spare] of a palette in the current theme. `color` only matters for "custom";
	// an unknown palette falls back to amber, as every drawing path always did.
	function toneFor(palette, color) {
		const theme = isLight() ? 'sun' : 'moon';
		if (palette === 'custom' && hex(color)) return tonesFromColor(hex(color))[theme];
		return (PALETTES[palette] || PALETTES.amber)[theme];
	}
	// Eye colour from its key ("den", "trang", or "custom" with a code). "" when nothing matches,
	// so the caller decides (the mascot goes black, a partner avatar derives one).
	function eyeColorFor(eye, ownCode) {
		if (eye === 'custom') return hex(ownCode);
		return (EYE_COLORS[eye] || {}).mau || '';
	}
	// Automatic eye colour, now only for partner avatars: dark eyes on a light body, white on a
	// dark one, decided by WCAG relative luminance rather than by eye.
	function autoEyeColor(body) {
		const linear = body
			.slice(1)
			.match(/../g)
			.map((pair) => {
				const c = parseInt(pair, 16) / 255;
				return c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
			});
		const luminance = linear[0] * 0.2126 + linear[1] * 0.7152 + linear[2] * 0.0722;
		return luminance > 0.179 ? '#201e1e' : '#ffffff';
	}
	// The mascot's own eyes follow the owner's pick, never the body.
	const currentEyeColor = () => eyeColorFor(cfg.eye, cfg.eyeColor) || EYE_COLORS.den.mau;
	const eyeScale = () => eyeFactor(cfg.eyeSize);
	// Distance from the pair's centre to each eye. Big eyes move apart, but less than they grow
	// (factor 0.47): moving them the full factor pushed them out to the temples. From 1 to 1.5
	// the spacing goes 15 to 18.5.
	const eyeSpread = (base) => base * (1 + (eyeScale() - 1) * 0.47);

	// ---- Save and load ----
	function readLocal() {
		try {
			const saved = JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null');
			if (saved && typeof saved === 'object') return saved;
		} catch (e) {}
		return null;
	}
	function writeLocal() {
		try {
			localStorage.setItem(STORAGE_KEY, JSON.stringify(cfg));
		} catch (e) {}
	}
	// Send to the server so the look follows the person. A network failure is ignored: the
	// choice is already in localStorage and a failed request must not lose it.
	// POST /settings takes FormData (section + data), NOT a JSON body: JSON gets a silent 422.
	function pushToServer() {
		try {
			const form = new FormData();
			form.append('section', 'dashboard');
			form.append('data', JSON.stringify({ pet: cfg }));
			return fetch('/settings', { method: 'POST', body: form }).catch(() => {});
		} catch (e) {
			return Promise.resolve();
		}
	}
	// The Save button of the mascot page. Posting is not enough: the server filters
	// dashboard.pet key by key and DROPS a value it does not accept while still answering 200,
	// so the screen looks right (localStorage) until the next reload. That is how the "extra
	// large" size got lost. So read /settings back and compare every key.
	// Resolves to { ok, lech: [keys that did not stick] }.
	function saveAndVerify() {
		const sent = Object.assign({}, cfg);
		const drifted = (stored) =>
			Object.keys(sent).filter((key) =>
				typeof sent[key] === 'number'
					? Math.abs(Number(stored[key]) - sent[key]) > 0.001
					: stored[key] !== sent[key],
			);
		return pushToServer()
			.then(() => fetch('/settings'))
			.then((res) => res.json())
			.then((body) => {
				const off = drifted((body.dashboard || {}).pet || {});
				return { ok: off.length === 0, lech: off };
			})
			.catch(() => ({ ok: false, lech: [] }));
	}
	// A STORED look (localStorage, server, Settings page) laid over the current one. A record
	// with no `look` predates LOOK, so the current generation must not leak into it and save an
	// old default star from the migration in normalize(). setCfg() skips this on purpose: a
	// star picked right now is a choice, not an old default.
	function overlaySaved(saved) {
		const base = Object.assign({}, cfg);
		if (saved && typeof saved === 'object' && !('look' in saved)) delete base.look;
		return Object.assign(base, saved || {});
	}
	// The look fields shared by the live mascot and the editor (partner avatars too).
	function fixLook(look) {
		if (!SHAPES[look.shape]) look.shape = DEFAULTS.shape;
		if (!PALETTES[look.palette] && look.palette !== 'custom') look.palette = DEFAULTS.palette;
		look.color = hex(look.color) || DEFAULTS.color;
		look.eyeColor = hex(look.eyeColor) || DEFAULTS.eyeColor;
		if (RETIRED_EYE_COLORS[look.eye]) {
			look.eyeColor = RETIRED_EYE_COLORS[look.eye];
			look.eye = 'custom';
		}
		if (!EYE_COLORS[look.eye] && look.eye !== 'custom') look.eye = DEFAULTS.eye;
		look.eyeSize = eyeFactor(look.eyeSize);
		look.size = bodySize(look.size);
		return look;
	}
	function normalize(saved) {
		const next = Object.assign({}, DEFAULTS, saved || {});
		// Generation 2 (1.60.0): the old default star (yellow or orange) becomes the NAOTA
		// yellow square, once. Anyone who picked another shape keeps it.
		const oldDefaultStar =
			next.shape === 'star' && (next.palette === 'nang' || next.palette === 'cam');
		if (!(saved && Number(saved.look) >= LOOK) && oldDefaultStar) {
			next.shape = 'square';
			next.palette = 'naota';
		}
		next.look = LOOK;
		fixLook(next);
		if (next.side !== 'left' && next.side !== 'right') next.side = DEFAULTS.side;
		next.pos = clamp(Number(next.pos) || DEFAULTS.pos, 0.05, 0.95);
		next.enabled = next.enabled !== false;
		next.image = isPictureName(next.image) ? next.image : '';
		next.favicon = next.favicon !== false;
		return next;
	}

	// ---- DOM ----
	function build() {
		if (root) return;
		root = document.createElement('div');
		root.id = 'naotaPet';
		root.className = 'pet';
		root.dataset.out = '0';
		root.dataset.menu = '0';
		// The owner's picture is clipped to the chosen shape and hidden while there is none.
		root.innerHTML = [
			'<button type="button" class="pet-body" aria-label="Naota">',
			'<svg viewBox="0 0 320 320" aria-hidden="true">',
			'<defs><clipPath id="naotaPetClip"><path class="pet-clip"></path></clipPath></defs>',
			'<g class="pet-rig">',
			'<path class="pet-ring" pathLength="360"></path>',
			'<path class="pet-face"></path>',
			'<image class="pet-photo" x="54" y="54" width="212" height="212" preserveAspectRatio="xMidYMid slice" ',
			'clip-path="url(#naotaPetClip)" display="none"></image>',
			'<g class="pet-eyes"></g>',
			'</g></svg></button>',
			'<div class="pet-menu" hidden></div>',
		].join('');
		document.body.appendChild(root);
		const part = (selector) => root.querySelector(selector);
		bodyButton = part('.pet-body');
		menuBox = part('.pet-menu');
		rigGroup = part('.pet-rig');
		ringPath = part('.pet-ring');
		facePath = part('.pet-face');
		eyesGroup = part('.pet-eyes');
		clipShape = part('.pet-clip');
		photoImage = part('.pet-photo');
		bindInteractions();
	}

	// Is the hands-free mic on? Read the real mic button's class instead of keeping a flag:
	// hands-free ends along many paths (button, broken mic, Live session closing) and every one
	// of them removes this class, so it is the one place that never lies.
	function micIsOn() {
		const button = document.getElementById('voiceBtn');
		return !!(button && button.classList.contains('handsfree'));
	}

	// Icons come from the shared icon layer (window.ic), never emoji: emoji look different on
	// every OS and screen readers announce meaningless names. Without window.ic, no icon.
	function defaultMenu(micOn) {
		const icon = (name) => (window.ic ? window.ic(name) : '');
		// The mic row is a switch, so its label names what a tap will do.
		const micLabel = micOn
			? tr('pet.menu.mic_off', 'Turn mic off')
			: tr('pet.menu.mic_on', 'Turn mic on');
		return [
			{ id: 'chat', icon: icon('message-circle'), text: tr('pet.menu.chat', 'Chat') },
			{ id: 'agent', icon: icon('bot'), text: tr('pet.menu.agent', 'Partners') },
			{ id: 'workflow', icon: icon('workflow'), text: tr('pet.menu.workflow', 'Workflows') },
			{ id: 'mic', icon: icon('mic'), text: micLabel },
			{ id: 'pet', icon: icon('settings'), text: tr('pet.menu.settings', 'Mascot settings') },
			// "teams" is a page id, so the plain NaotaNav.go path of the click handler opens it.
			{ id: 'teams', icon: icon('users'), text: tr('pet.menu.teams', 'Team chat') },
		];
	}
	function renderMenu() {
		const micOn = micIsOn();
		let rows = defaultMenu(micOn);
		// The owner's own menu (pet-menu.js, Settings > Mascot > Mascot menu) wins: their order
		// and the features they added. The list above is the fallback for an old cached page
		// without pet-menu.js. It may be EMPTY, and then the pet opens no menu at all. A feature
		// that cannot run now stays in place, greyed out, with the reason under its name.
		const custom = window.NaotaPetMenu;
		if (custom && custom.menuEntries) {
			try {
				rows = custom
					.menuEntries({ mic: micOn })
					.map((entry) => ({ id: entry.id, icon: entry.icon, text: entry.label, why: entry.why }));
			} catch (e) {}
		}
		menuBox.innerHTML = rows
			.map((row) => {
				const off = row.why ? ' disabled aria-disabled="true"' : '';
				const reason = row.why ? '<small></small>' : '';
				return `<button type="button" data-pet-go="${esc(row.id)}"${off}><span aria-hidden="true">${row.icon}</span><b></b>${reason}</button>`;
			})
			.join('');
		// Labels go in as textContent: they come from the dictionary, and that is data.
		menuBox.querySelectorAll('button').forEach((button, i) => {
			button.querySelector('b').textContent = rows[i].text;
			const note = button.querySelector('small');
			if (!note) return;
			note.textContent = rows[i].why;
			button.title = rows[i].why;
		});
	}

	// ---- Appearance ----
	function pinToSide() {
		root.style.left = cfg.side === 'left' ? '0px' : '';
		root.style.right = cfg.side === 'right' ? '0px' : '';
	}
	function applyLook() {
		if (!root) return;
		const d = SHAPES[cfg.shape].d;
		facePath.setAttribute('d', d);
		ringPath.setAttribute('d', d);
		// With an own picture the drawn eyes step aside (painted over a photo they look like
		// stickers); the ring and the body moves still show what Naota is doing.
		const picture = cfg.image;
		if (clipShape) clipShape.setAttribute('d', d);
		if (photoImage) {
			photoImage.setAttribute('href', picture ? '/avatars/' + picture : '');
			photoImage.setAttribute('display', picture ? 'inline' : 'none');
		}
		if (eyesGroup) eyesGroup.style.display = picture ? 'none' : '';
		root.dataset.photo = picture ? '1' : '0';
		const [body, rim] = toneFor(cfg.palette, cfg.color);
		root.style.setProperty('--pet-face', body);
		root.style.setProperty('--pet-ring', rim);
		root.style.setProperty('--pet-eye', currentEyeColor());
		root.dataset.side = cfg.side;
		// Size goes through a CSS variable so the menu, focus ring and narrow-screen rules all
		// read one number.
		root.style.setProperty('--pet-size', cfg.size + 'px');
		// A side change moves the eyes to the other half, and the glance is picked again now.
		drawEyes(blinking ? 'blink' : mood);
		nextGlance = 0;
		root.style.top = (cfg.pos * 100).toFixed(2) + '%';
		pinToSide();
		root.hidden = !cfg.enabled || behindLogin();
	}

	// The sign-in screen is a gate: there is nothing to be present for yet, and a blinking face
	// next to a password field only distracts. Watched with a MutationObserver because app.js
	// adds `.open` after a network call and fires no event.
	function behindLogin() {
		const gate = document.getElementById('authOverlay');
		return !!(gate && gate.classList.contains('open'));
	}
	function watchLoginGate() {
		const gate = document.getElementById('authOverlay');
		if (!gate || !window.MutationObserver) return;
		const onChange = () => {
			if (!root) return;
			root.hidden = !cfg.enabled || behindLogin();
			if (!root.hidden) {
				startLoop();
				return;
			}
			setMenuOpen(false);
			setOut(false);
			stopLoop();
		};
		new MutationObserver(onChange).observe(gate, { attributes: true, attributeFilter: ['class'] });
	}

	// Minimum gap between the two eyes (viewBox units), and how far one eye reaches from its own
	// centre including half the stroke. Read from the EYES markup itself, so a new expression is
	// measured automatically.
	const EYE_GAP = 6;
	const halfWidths = new Map();
	function eyeHalfWidth(markup) {
		if (halfWidths.has(markup)) return halfWidths.get(markup);
		let reach = 0;
		const ellipse = /<ellipse([^>]*)>/.exec(markup);
		if (ellipse) {
			const number = (pattern) => {
				const found = pattern.exec(ellipse[1]);
				return found ? Number(found[1]) : 0;
			};
			reach = Math.abs(number(/cx="(-?[\d.]+)"/)) + number(/rx="([\d.]+)"/);
		}
		const path = /d="([^"]+)"/.exec(markup);
		if (path) {
			// H carries only x; every other command carries (x, y) pairs.
			for (const command of path[1].match(/[A-Za-z][^A-Za-z]*/g) || []) {
				const values = (command.slice(1).match(/-?[\d.]+/g) || []).map(Number);
				values.forEach((v, i) => {
					if (command[0] === 'H' || i % 2 === 0) reach = Math.max(reach, Math.abs(v));
				});
			}
			if (markup.indexOf('pet-line') >= 0) reach += 3.5; // half of .pet-line's stroke-width 7
		}
		const result = reach || 10;
		halfWidths.set(markup, result);
		return result;
	}

	// Place the two eyes. Tucked against the edge they stay side by side but shift into the
	// visible half and close up a little; left in the middle, the edge would cut one eye away
	// and leave an eye and a half showing.
	function drawEyes(name) {
		if (!eyesGroup) return;
		const shape = EYES[name] || EYES.neutral;
		const [leftEye, rightEye] = typeof shape === 'string' ? [shape, shape] : shape;
		let leftX;
		let rightX;
		if (root && root.dataset.out !== '1') {
			const centre = cfg.side === 'right' ? -34 : 34; // the pair leans to the visible side
			const spread = eyeSpread(14);
			leftX = centre - spread;
			rightX = centre + spread;
		} else {
			const spread = eyeSpread(15);
			leftX = -spread;
			rightX = spread;
		}
		// CSS reads the current expression (straining shakes a little).
		if (root) root.dataset.mat = name;
		// Eye size is a scale on each placed group rather than edits to every EYES entry. The two
		// eyes must never merge: line poses reach 9 plus half a stroke, hearts 15, and tucked
		// with big eyes two closed lines touched into one bar. Only a pose that does not fit is
		// shrunk, just enough to leave EYE_GAP; poses that fit keep their size.
		const half = (rightX - leftX) / 2;
		const widest = Math.max(eyeHalfWidth(leftEye), eyeHalfWidth(rightEye));
		const fits = Math.max(0.5, (half - EYE_GAP / 2) / widest);
		const scale = Math.min(eyeScale(), fits);
		const scaled = scale === 1 ? '' : ` scale(${Math.round(scale * 1000) / 1000})`;
		const place = (x, markup) => `<g transform="translate(${160 + x} 160)${scaled}">${markup}</g>`;
		eyesGroup.innerHTML = place(leftX, leftEye) + place(rightX, rightEye);
	}

	// ---- Animation loop ----
	// While idle the loop draws at a lower rate. Every frame writes a transform to the SVG and
	// costs a style and layout pass: on a simulated phone the pet alone kept the main thread 26%
	// busy (12% without it), meaning heat, battery and janky scrolling. Breathing, glancing and
	// a slow ring look the same at 30 fps (15 while dozing); pointer, nod or work get 60.
	function idleFrameGap(now) {
		if (dozing) return 66;
		return state === 'idle' && now - pointerAt > 1600 && nodUntil <= now ? 33 : 0;
	}
	function glanceTarget() {
		const x = clamp(restX() + (Math.random() * 2 - 1) * WANDER_X, -1, 1);
		const y = clamp(REST_Y + (Math.random() * 2 - 1) * WANDER_Y, -1, 1);
		return [x, y];
	}
	// Follow the pointer; 1.6 s after it stops moving, drift back to the GLANCE (not the centre)
	// and wander around it now and then.
	function steerGaze(now, dt) {
		const pointerGone = now - pointerAt > 1600;
		if (pointerGone) {
			aimX = 0;
			aimY = 0;
		}
		const follow = 1 - Math.exp(-dt * 7);
		gazeX = lerp(gazeX, aimX, follow);
		gazeY = lerp(gazeY, aimY, follow);
		if (pointerGone) {
			if (now > nextGlance) {
				[glanceToX, glanceToY] = glanceTarget();
				nextGlance = now + 3600 + Math.random() * 3200;
			}
			const drift = 1 - Math.exp(-dt * 1.2);
			glanceX = lerp(glanceX, glanceToX, drift);
			glanceY = lerp(glanceY, glanceToY, drift);
		} else {
			const settle = 1 - Math.exp(-dt * 4);
			glanceX = lerp(glanceX, 0, settle);
			glanceY = lerp(glanceY, 0, settle);
		}
		return [clamp(gazeX + glanceX, -1, 1), clamp(gazeY + glanceY, -1, 1)];
	}
	// Move the whole face (`lift` adds breathing and the nod) and the eyes inside it. Tucked,
	// the eye reach is cut to 45%: half the body is off screen and a full reach would push an
	// eye out of the visible part.
	function placeFace(x, y, lift, swell) {
		const reach = root.dataset.out === '1' ? 1 : 0.45;
		rigGroup.style.transform =
			'translate(' + (x * 3.4).toFixed(2) + 'px,' + (y * 2.4 + lift).toFixed(2) + 'px)' + swell;
		eyesGroup.style.transform =
			'translate(' +
			(x * REACH_X * reach).toFixed(2) +
			'px,' +
			(y * REACH_Y * reach).toFixed(2) +
			'px)';
	}
	function blinkOnce() {
		blinking = true;
		drawEyes('blink');
		setTimeout(() => {
			blinking = false;
			drawEyes(mood);
		}, 130);
	}
	// Doze: sleepy eyes, the ring almost still. `resting` also snaps the speed and restarts the
	// slow ring timer, since no frame loop is running then.
	function doze(resting) {
		dozing = true;
		mood = 'sleepy';
		if (!blinking) drawEyes(mood);
		ringTarget = 2;
		if (resting) ringSpeed = 2;
		ringPath.style.opacity = '0.3';
		root.dataset.ngu = '1';
		if (resting) spinRingRest();
	}
	function tick(now) {
		frameId = 0;
		if (!root || root.hidden) return;
		const gap = idleFrameGap(now);
		if (gap && lastFrame && now - lastFrame < gap) {
			frameId = requestAnimationFrame(tick);
			return;
		}
		const dt = Math.min((now - (lastFrame || now)) / 1000, 0.1);
		lastFrame = now;

		if (motionReduced()) {
			// prefers-reduced-motion: stand completely still, keep only the expression.
			rigGroup.style.transform = '';
			ringPath.style.strokeDashoffset = '0';
			return;
		}

		const [lookX, lookY] = steerGaze(now, dt);
		const breath = Math.sin(now * 0.00135) * 0.8;
		// The nod for a newly heard word: a quick swell over 260 ms that says "I am listening"
		// without changing the eyes all the time.
		const nod = nodUntil > now ? (nodUntil - now) / 260 : 0;
		const swell = nod > 0 ? ` scale(${(1 + Math.sin(nod * Math.PI) * 0.07).toFixed(3)})` : '';
		placeFace(lookX, lookY, breath * 0.5 - nod * 3, swell);

		// Left alone long enough, it dozes off; a pointer move or a key wakes it (see wake()).
		if (!dozing && state === 'idle' && !reactionEyes && activeAt && now - activeAt > DOZE_AFTER) {
			doze(false);
		}

		ringSpeed += (ringTarget - ringSpeed) * (1 - Math.exp(-dt * 2));
		ringAngle = (ringAngle + ringSpeed * dt) % 360;
		ringPath.style.strokeDashoffset = (-ringAngle).toFixed(2);

		if (state === 'thinking' && THINK_EYES.length > 1 && !blinking && now > nextThinkSwap) {
			thinkPhase = (thinkPhase + 1) % THINK_EYES.length;
			mood = THINK_EYES[thinkPhase];
			drawEyes(mood);
			nextThinkSwap = now + THINK_HOLD[thinkPhase % THINK_HOLD.length] + Math.random() * 500;
		}

		// Blinks are short and IRREGULAR: an even rhythm feels mechanical.
		if (now > nextBlink && !blinking && reactionEnds < now && !dozing) {
			blinkOnce();
			nextBlink = now + 2800 + Math.random() * 3200;
		}
		if (reactionEnds && now > reactionEnds) {
			reactionEnds = 0;
			showState();
		}

		if (canRest(now)) {
			enterRest(now);
			return;
		}
		frameId = requestAnimationFrame(tick);
	}
	function startLoop() {
		if (resting) leaveRest();
		if (frameId || !root || root.hidden) return;
		lastFrame = 0;
		frameId = requestAnimationFrame(tick);
	}
	function stopLoop() {
		if (resting) leaveRest();
		if (frameId) cancelAnimationFrame(frameId);
		frameId = 0;
	}

	// ---- Resting: when nothing moves, CSS and timers take over and the frame loop sleeps ----
	// Measured on a simulated phone with the app left alone, the 30 fps loop kept the main
	// thread about 26% busy (13% without the pet). A still pet only needs a slow ring, an
	// occasional glance (a CSS transition), blinks and dozing (timeouts): about 16%. Any
	// activity (pointer, touch, state, reaction, new word) calls startLoop() -> leaveRest().
	let resting = false;
	let restTimers = [];

	function canRest(now) {
		const settled =
			Math.abs(gazeX) < 0.01 &&
			Math.abs(gazeY) < 0.01 &&
			Math.abs(ringSpeed - ringTarget) < 0.5 &&
			// the glance has arrived, so stopping now does not jerk
			Math.abs(glanceX - glanceToX) < 0.02 &&
			Math.abs(glanceY - glanceToY) < 0.02;
		return (
			state === 'idle' &&
			!reactionEyes &&
			!reactionEnds &&
			!blinking &&
			!drag &&
			now - pointerAt > 1600 &&
			nodUntil <= now &&
			settled &&
			root.dataset.menu !== '1' &&
			!motionReduced()
		);
	}

	// The resting ring runs on a timer (since 2026-11-12), not a CSS animation: a running CSS
	// animation is ticked on EVERY frame whatever its steps() say, which alone cost 60 style
	// passes a second (main thread 12% vs 3.7%). The timer writes the dash offset only once the
	// ring has moved about half a pixel: 8 times a second at idle speed, 4 when dozing.
	const RING_REST_MIN_MS = 100;
	const RING_REST_MAX_MS = 250;
	let restRingTimer = 0;
	const ringRestMs = () =>
		Math.min(
			RING_REST_MAX_MS,
			Math.max(RING_REST_MIN_MS, Math.round(900 / Math.max(ringTarget, 0.5))),
		);
	const wallMs = () => (typeof performance !== 'undefined' ? performance.now() : Date.now());
	function spinRingRest() {
		clearTimeout(restRingTimer);
		ringPath.style.animation = '';
		let previous = wallMs();
		const step = () => {
			restRingTimer = setTimeout(() => {
				if (!resting) return;
				const at = wallMs();
				const dt = Math.min(1, Math.max(0, (at - previous) / 1000));
				previous = at;
				// A background tab keeps the ring still: nobody sees it, and timers there run once a second.
				const tabHidden = typeof document !== 'undefined' && document.hidden;
				if (!tabHidden) {
					ringAngle = (ringAngle + ringTarget * dt) % 360;
					ringPath.style.strokeDashoffset = (-ringAngle).toFixed(2);
				}
				step();
			}, ringRestMs());
		};
		step();
	}
	const later = (fn, ms) => restTimers.push(setTimeout(fn, ms));

	function enterRest(now) {
		resting = true;
		frameId = 0;
		root.classList.add('pet-nghi');
		spinRingRest();
		// Standing pose, no breathing or nod; the CSS transition does the gliding.
		placeFace(clamp(glanceX, -1, 1), clamp(glanceY, -1, 1), 0, '');
		const glanceLoop = () =>
			later(
				() => {
					if (!resting) return;
					[glanceX, glanceY] = glanceTarget();
					glanceToX = glanceX;
					glanceToY = glanceY;
					placeFace(clamp(glanceX, -1, 1), clamp(glanceY, -1, 1), 0, '');
					glanceLoop();
				},
				3600 + Math.random() * 3200,
			);
		glanceLoop();
		const blinkLoop = () => {
			if (dozing) return;
			const wait = Math.max(400, nextBlink - now) + (nextBlink < now ? Math.random() * 3200 : 0);
			later(() => {
				if (!resting || dozing) return;
				blinkOnce();
				blinkLoop();
			}, wait);
			nextBlink = 0;
		};
		blinkLoop();
		if (!dozing && activeAt) {
			later(
				() => {
					if (resting && !dozing && state === 'idle') doze(true);
				},
				Math.max(0, activeAt + DOZE_AFTER - now),
			);
		}
	}

	function leaveRest() {
		resting = false;
		restTimers.forEach(clearTimeout);
		restTimers = [];
		// The ring carries on from where the rest timer left it, so it does not jump.
		clearTimeout(restRingTimer);
		restRingTimer = 0;
		ringPath.style.animation = '';
		ringPath.style.strokeDashoffset = (-ringAngle).toFixed(2);
		root.classList.remove('pet-nghi');
		const at = clock();
		if (!nextBlink || nextBlink < at) nextBlink = at + 2800 + Math.random() * 3200;
	}

	function showState() {
		const look = STATES[state] || STATES.idle;
		mood = look.eyes;
		reactionEyes = '';
		if (state === 'idle') {
			// Idle with the pointer over it: look back curiously instead of sitting blank.
			if (hovered) mood = 'curious';
			if (dozing) mood = 'sleepy';
		}
		// Re-entering "thinking" starts at the first pose and waits a full beat; with the old
		// deadline long past, the eyes would flip to the next pose at once and look jerky.
		thinkPhase = 0;
		nextThinkSwap = clock() + THINK_HOLD[0];
		if (!blinking) drawEyes(mood);
		const asleep = dozing && state === 'idle';
		ringTarget = asleep ? 2 : look.spin;
		ringPath.style.strokeDasharray = look.dashes;
		ringPath.style.opacity = String(asleep ? 0.3 : look.opacity);
		root.dataset.state = state;
	}

	// Play a short reaction (see REACTIONS). With reduced motion the eyes still change; only the
	// body move is skipped.
	function playReaction(name) {
		const reaction = REACTIONS[name];
		if (!reaction || !root || root.hidden) return;
		const now = clock();
		reactionEyes = reaction.eyes[Math.floor(Math.random() * reaction.eyes.length)];
		mood = reactionEyes;
		if (!blinking) drawEyes(mood);
		reactionEnds = now + reaction.ms; // the loop returns to the real state afterwards
		nextBlink = Math.max(nextBlink, now + reaction.ms);
		if (reaction.motion && !motionReduced()) {
			// Remove, then set again a frame later, so two reactions in a row both animate.
			delete root.dataset.anim;
			clearTimeout(motionTimer);
			requestAnimationFrame(() => {
				if (!root) return;
				root.dataset.anim = reaction.motion;
				motionTimer = setTimeout(() => {
					if (root) delete root.dataset.anim;
				}, 900);
			});
		}
		startLoop();
	}

	// Someone touched the page (pointer, key, tap). A dozing mascot wakes with a start.
	function wake() {
		activeAt = clock();
		if (!dozing) return;
		dozing = false;
		if (!root) return;
		delete root.dataset.ngu;
		ringTarget = (STATES[state] || STATES.idle).spin;
		if (state === 'idle') playReaction('thuc');
		else showState();
	}

	// ---- Interaction ----
	// TWO separate flags, do not merge them:
	//   data-out  = standing fully out, or tucked half behind the edge;
	//   data-menu = quick menu open or closed.
	// Merged, a click elsewhere pulled the pet back in while closing the menu, when it should
	// stay out until thrown back against the edge.
	function setOut(out) {
		root.dataset.out = out ? '1' : '0';
		drawEyes(blinking ? 'blink' : mood); // tucked, the eyes move to the visible half
	}
	function setMenuOpen(open) {
		// Redraw on EVERY open: the mic label follows the mic, which also toggles elsewhere
		// (button under the input, Space, a Live session closing).
		if (open) renderMenu();
		const show = open && menuBox.children.length > 0; // an emptied menu opens no box
		menuBox.hidden = !show;
		root.dataset.menu = show ? '1' : '0';
		if (show) keepMenuOnScreen();
	}
	// The menu hangs from the middle of the body, and the body can sit at the very top or bottom.
	// Five rows are taller than 200px, so the end rows got cut off. Push it back with
	// marginTop: `transform` stays free for the opening animation (petMenuVao).
	function keepMenuOnScreen() {
		menuBox.style.marginTop = '';
		const box = menuBox.getBoundingClientRect();
		if (!box.height) return;
		const margin = 8;
		const lowest = window.innerHeight - margin;
		let shift = 0;
		if (box.top < margin) shift = margin - box.top;
		else if (box.bottom > lowest) shift = lowest - box.bottom;
		if (shift) menuBox.style.marginTop = Math.round(shift) + 'px';
	}

	function onPressStart(e) {
		if (e.button !== undefined && e.button !== 0) return;
		const box = root.getBoundingClientRect();
		const middle = box.top + box.height / 2;
		drag = { id: e.pointerId, x0: e.clientX, y0: e.clientY, dy: e.clientY - middle, moved: false };
		try {
			bodyButton.setPointerCapture(e.pointerId);
		} catch (err) {}
	}
	function onPressMove(e) {
		if (!drag || e.pointerId !== drag.id) return;
		// A lost pointerup (pointer left the window, capture failed, an OS dialog) would leave
		// `drag` stuck and the pet trailing the mouse. No buttons held means it is over.
		if (e.buttons === 0) {
			drag = null;
			delete root.dataset.dragging;
			return;
		}
		if (!drag.moved) {
			const travel = Math.abs(e.clientX - drag.x0) + Math.abs(e.clientY - drag.y0);
			if (travel < DRAG_THRESHOLD) return;
			drag.moved = true;
			root.dataset.dragging = '1';
			setMenuOpen(false);
			setOut(true);
		}
		const pos = clamp((e.clientY - drag.dy) / Math.max(window.innerHeight, 1), 0.06, 0.94);
		cfg.pos = pos;
		cfg.side = e.clientX < window.innerWidth / 2 ? 'left' : 'right';
		root.style.top = (pos * 100).toFixed(2) + '%';
		// Changing sides turns the glance at once; waiting for the next wander (3.6 to 6.8 s) left
		// it staring off screen for a while after the drop.
		if (root.dataset.side !== cfg.side) {
			root.dataset.side = cfg.side;
			drawEyes(mood);
			nextGlance = 0;
		}
		pinToSide();
	}
	function onPressEnd(e) {
		if (!drag || (e && e.pointerId !== drag.id)) return;
		const dragged = drag.moved;
		const releaseX = e ? e.clientX : 0;
		drag = null;
		delete root.dataset.dragging;
		if (dragged) {
			// Only a THROW against the edge tucks it in. Dropped mid-screen it snaps to the
			// nearest edge but stays fully out. The threshold scales with the pet's width, so a
			// small pet does not need a more precise throw.
			const edgeDistance = Math.min(releaseX, window.innerWidth - releaseX);
			setOut(edgeDistance > root.getBoundingClientRect().width * 0.5);
			writeLocal();
			pushToServer();
			return;
		}
		const wasOut = root.dataset.out === '1';
		// Frantic tapping (4 taps within 1.6 s, tucked taps included) makes it dizzy.
		const at = performance.now();
		recentTaps = recentTaps.filter((tap) => at - tap < 1600).concat(at);
		const frantic = recentTaps.length >= 4;
		if (frantic) recentTaps = [];
		if (!wasOut) {
			// Tucked: slide all the way out, open the menu, and say hello.
			setOut(true);
			setMenuOpen(true);
			mood = 'excited';
			drawEyes(mood);
			reactionEnds = at + 1500;
			return;
		}
		// Already out: a tap only toggles the menu, it never tucks the pet in. It also reacts,
		// but only while idle, so it never lies about listening, thinking or speaking.
		setMenuOpen(root.dataset.menu !== '1');
		if (frantic) playReaction('choang');
		else if (state === 'idle') playReaction('click');
	}
	function onMenuClick(e) {
		const button = e.target.closest('[data-pet-go]');
		if (!button || button.disabled) return;
		const target = button.dataset.petGo;
		setMenuOpen(false);
		if (target === 'mic') {
			// Press the real mic button instead of calling the voice API again: that button also
			// drives the speaker, Live mode and the mic error messages (voiceBtn in app.js), and
			// a second path would sooner or later tell a different story.
			const micButton = document.getElementById('voiceBtn');
			if (micButton) micButton.click();
			return;
		}
		if (target === 'agent' || target === 'workflow') {
			// Partners and Workflows are two TABS of the same page. openTab picks the right one;
			// NaotaNav.go('workspace') would land on whichever tab was open last. workspace.js is
			// lazy: load its group first, or fall back to the page itself.
			const openTab = () => {
				try {
					if (window.NaotaWorkspace) {
						window.NaotaWorkspace.openTab(target);
						return;
					}
				} catch (err) {}
				try {
					if (window.NaotaNav) window.NaotaNav.go('workspace');
				} catch (err) {}
			};
			if (window.NaotaNapCham) window.NaotaNapCham.goi('congviec', openTab);
			else openTab();
			return;
		}
		try {
			if (window.NaotaNav) window.NaotaNav.go(target);
		} catch (err) {}
	}
	// Aim the eyes at a page point. The divisors are WIDER than the body: dividing by its own
	// width, the eyes hit their limit a few dozen px away and froze there.
	function aimAt(x, y) {
		const box = root.getBoundingClientRect();
		aimX = clamp((x - (box.left + box.width / 2)) / 420, -1, 1);
		aimY = clamp((y - (box.top + box.height / 2)) / 320, -1, 1);
	}
	function bindInteractions() {
		bodyButton.addEventListener('pointerdown', onPressStart);
		bodyButton.addEventListener('pointermove', onPressMove);
		bodyButton.addEventListener('pointerup', onPressEnd);
		bodyButton.addEventListener('pointercancel', onPressEnd);
		menuBox.addEventListener('click', onMenuClick);

		// A click elsewhere closes the MENU and nothing else: the pet stays where it stands. No
		// auto-tuck timer either: a widget that walks off just as you reach for it is the worst.
		document.addEventListener(
			'pointerdown',
			(e) => {
				if (!root || root.hidden || root.dataset.menu !== '1') return;
				if (!root.contains(e.target)) setMenuOpen(false);
			},
			true,
		);

		window.addEventListener(
			'pointermove',
			(e) => {
				if (!root || root.hidden || drag) return;
				if (!root.getBoundingClientRect().width) return;
				aimAt(e.clientX, e.clientY);
				pointerAt = performance.now();
				wake();
				if (resting) startLoop(); // the loop is asleep while resting: wake it to follow
			},
			{ passive: true },
		);

		// Pointer over the body while idle: look back curiously (slightly bigger eyes).
		const idleAndFree = () => state === 'idle' && !reactionEyes && !dozing;
		bodyButton.addEventListener('pointerenter', () => {
			hovered = true;
			if (!idleAndFree()) return;
			mood = 'curious';
			if (!blinking) drawEyes(mood);
		});
		bodyButton.addEventListener('pointerleave', () => {
			hovered = false;
			if (idleAndFree()) showState();
		});

		// Typing in the chat box turns its eyes there, as if waiting to read. Delegated on the
		// document because the chat box can be rebuilt, and app.js need not report anything.
		document.addEventListener(
			'input',
			(e) => {
				const field = e.target;
				if (!root || root.hidden || !field || field.id !== 'chatInput') return;
				wake();
				const own = root.getBoundingClientRect();
				const box = field.getBoundingClientRect();
				if (!own.width || !box.width) return;
				aimAt(box.left + box.width / 2, box.top + box.height / 2);
				pointerAt = performance.now();
				if (state !== 'idle' || reactionEyes || mood === 'curious') return;
				mood = 'curious';
				if (!blinking) drawEyes(mood);
				reactionEnds = pointerAt + 1800;
			},
			true,
		);
		document.addEventListener('keydown', () => wake(), true);
		document.addEventListener('visibilitychange', () => {
			if (document.hidden) stopLoop();
			else startLoop();
		});
	}

	// ---- Public API ----
	function setState(next) {
		const known = STATES[next] ? next : 'idle';
		if (known === state) return;
		state = known;
		reactionEnds = 0;
		if (known === 'error') cheerPending = false;
		if (known !== 'idle' && dozing) {
			dozing = false;
			if (root) delete root.dataset.ngu;
		}
		if (root) {
			showState();
			startLoop(); // a resting pet wakes up to show the new state
		}
		// Answered while still reading aloud: cheer only once reading ends (idle or listening
		// again), or the hop would cut into the sentence.
		if (cheerPending && (known === 'idle' || known === 'listening')) {
			cheerPending = false;
			playReaction('xong');
		}
	}
	// Events from app.js that are not orb states:
	//   "xong" = a turn just got its answer (not an error, not a stop)
	//   "viet" = the answer text started streaming (thinking -> writing)
	//   "nghe" = the mic caught more words: nod once
	function react(name) {
		switch (name) {
			case 'nghe':
				nodUntil = clock() + 260;
				wake();
				startLoop();
				return;
			case 'viet':
				if (state === 'thinking') setState('writing');
				return;
			case 'xong':
				if (state === 'idle' || state === 'listening') playReaction('xong');
				else cheerPending = true;
				return;
			default:
				if (REACTIONS[name]) playReaction(name);
		}
	}
	// `live`: a TEMPORARY change while a slider is dragged or the colour picker hovered. The pet
	// shows it at once but nothing is saved: one drag fires dozens of input events. The final
	// change event calls again without `live`.
	function setCfg(patch, live) {
		cfg = normalize(Object.assign({}, cfg, patch || {}));
		if (!live) {
			writeLocal();
			pushToServer();
		}
		if (root) {
			applyLook();
			startLoop();
		}
		paintMark();
		syncFavicon();
		try {
			window.dispatchEvent(new CustomEvent('naota:pet', { detail: Object.assign({}, cfg) }));
		} catch (e) {}
	}
	const setEnabled = (on) => setCfg({ enabled: !!on });

	function refreshAll() {
		applyLook();
		showState();
		startLoop();
	}
	function init() {
		cfg = normalize(readLocal());
		build();
		renderMenu();
		applyLook();
		showState();
		reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
		try {
			reducedMotion.addEventListener('change', () => startLoop());
		} catch (e) {}
		nextBlink = performance.now() + 2600;
		activeAt = performance.now();
		watchLoginGate();
		startLoop();
		paintMark();
		syncFavicon();
		try {
			if (window.naotaTheme) {
				window.naotaTheme.on(() => {
					applyLook();
					paintMark();
				});
			}
		} catch (e) {}
		window.addEventListener('naota:i18n', () => renderMenu());
		// The mascot menu was saved (here or in another window): close an open one so no row
		// moves under the pointer; the next open builds it from the new list.
		window.addEventListener('naota:pet-menu', () => {
			if (root && root.dataset.menu === '1') setMenuOpen(false);
		});
		// The owner's own logo beats the mascot, so ask the server once, AFTER drawing from
		// localStorage: waiting for the network first made the sidebar flash on load.
		fetch('/settings')
			.then((res) => res.json())
			.then((settings) => {
				ownLogo = !!(settings.branding || {}).logo_ext;
				const stored = (settings.dashboard || {}).pet;
				if (stored) {
					const beforeLook = !('look' in stored);
					cfg = normalize(overlaySaved(stored));
					writeLocal();
					refreshAll();
					// Saved before LOOK existed: write the look back once so every device gets it.
					if (beforeLook) pushToServer();
				}
				paintMark();
				syncFavicon();
			})
			.catch(() => {});
	}

	// ---- Still portrait ----
	// Same shape, palette and glance as the live mascot. Used by the preview on the mascot page,
	// the sidebar mark and partner avatars.
	//
	// opts (public keys, other scripts pass them):
	//   vanh   draw the orbit ring around it (off by default). On in the mascot page's shape
	//          picker so the choices look like the real pet; off for partner avatars and the
	//          small mark, where under 30px the ring is only a smudge.
	//   liecX / liecY  another glance (viewBox units; default up and to the right).
	//   mau    body code for the "custom" palette.
	//   mat    eye colour key ("den" / "trang" / "custom") with `mauMat` the custom code. Left
	//          empty (an older partner with no eye pick) the colour is derived from the body.
	//   coMat  eye factor (or an old step name); default normal size.
	//   anh    the owner's picture name from /avatars.
	let clipCounter = 0; // each still portrait with a picture needs its own clipPath id
	// With the ring the frame widens: the triangle scaled 1.14x plus half the stroke reaches
	// 274, past the old 58..262 box. Widening every portrait would shrink the avatars and marks
	// already in use, a change nobody asked for, so only ringed ones widen.
	const portraitBox = (ringed) => (ringed ? '42 42 236 236' : '58 58 204 204');
	// The ring reuses the body path scaled 1.14x about the centre, like the live .pet-ring.
	function portraitRing(d, rim, ringed) {
		if (!ringed) return '';
		return (
			`<path d="${d}" fill="none" stroke="${rim}" stroke-width="5" stroke-linecap="round" ` +
			'transform="translate(160 160) scale(1.14) translate(-160 -160)"/>'
		);
	}
	// The owner's picture cut to the shape, same frame and ring, no drawn eyes.
	function photoPortrait(d, tone, opts) {
		clipCounter += 1;
		const clipId = 'petClip' + clipCounter;
		return (
			`<svg viewBox="${portraitBox(opts.vanh)}" aria-hidden="true">` +
			`<defs><clipPath id="${clipId}"><path d="${d}"/></clipPath></defs>` +
			portraitRing(d, tone[1], opts.vanh) +
			`<path d="${d}" fill="${tone[0]}"/>` +
			`<image href="/avatars/${opts.anh}" x="54" y="54" width="212" height="212" preserveAspectRatio="xMidYMid slice" ` +
			`clip-path="url(#${clipId})"/></svg>`
		);
	}
	function portrait(shape, palette, opts) {
		const o = opts || {};
		const d = (SHAPES[shape] || SHAPES.circle).d;
		const tone = toneFor(palette, o.mau);
		if (isPictureName(o.anh)) return photoPortrait(d, tone, o);
		const eyeFill = eyeColorFor(o.mat, o.mauMat) || autoEyeColor(tone[0]);
		const centreX = 160 + (o.liecX === undefined ? GLANCE_X : Number(o.liecX));
		const centreY = 160 + (o.liecY === undefined ? GLANCE_Y : Number(o.liecY));
		// Same factor and the same spacing rule as the live eyes, so a preview never disagrees
		// with the pet at the edge. Keep these NUMBERS until the string is built: an earlier
		// toFixed() here turned the spacing into a string, `centre + spacing` concatenated, the
		// right eye landed at x=17615 and every still portrait showed one eye.
		const k = eyeFactor(o.coMat);
		const spacing = 15 * (1 + (k - 1) * 0.47);
		const eye = (x) =>
			`<ellipse cx="${x}" cy="${centreY}" rx="${7.2 * k}" ry="${17.5 * k}" fill="${eyeFill}"/>`;
		return (
			`<svg viewBox="${portraitBox(o.vanh)}" aria-hidden="true">` +
			portraitRing(d, tone[1], o.vanh) +
			`<path d="${d}" fill="${tone[0]}"/>` +
			eye(centreX - spacing) +
			eye(centreX + spacing) +
			'</svg>'
		);
	}

	// ---- Look editor, shared by the mascot page and partner avatars ----
	// Partner avatar settings reuse the mascot's implementation, so there is ONE editor and
	// both places call it: a control added here appears in both and they cannot drift apart.
	//
	// `look`: { shape, palette, color, eye, eyeColor, eyeSize, size }.
	// `opts.size`: show the body size slider (partners have none: their size is set by where
	//   they are drawn, 26px in lists, 100px in the preview).
	// `opts.vanh`: draw the orbit ring in the shape picker (only the mascot has one).
	// `opts.image`: offer the owner's own picture (mascot page only).
	function nearestStep(table, field, value) {
		let best = null;
		let bestGap = Infinity;
		for (const name of Object.keys(table)) {
			const gap = Math.abs(table[name][field] - value);
			if (gap < bestGap) {
				bestGap = gap;
				best = name;
			}
		}
		return table[best];
	}
	const sizeLabel = (px) => tr(nearestStep(SIZES, 'px', px).key) + ' · ' + px + 'px';
	const eyeSizeLabel = (k) =>
		tr(nearestStep(EYE_SIZES, 'k', k).key) + ' · ' + Math.round(k * 100) + '%';
	function paletteLabel(look) {
		if (look.palette === 'custom') return tr('pet.color.custom', 'Custom');
		return tr((PALETTES[look.palette] || PALETTES.amber).key);
	}
	function eyeLabel(look) {
		if (look.eye === 'custom') return tr('pet.eye.custom', 'Custom');
		return tr((EYE_COLORS[look.eye] || EYE_COLORS.den).key);
	}
	const normalizeLook = (look) => fixLook(Object.assign({}, look || {}));
	const portraitOpts = (look) => ({
		mau: look.color,
		mat: look.eye,
		mauMat: look.eyeColor,
		coMat: look.eyeSize,
	});
	// The palette's own body colour shown in the colour-code field.
	const paletteCode = (look) =>
		look.palette === 'custom' ? look.color : (PALETTES[look.palette] || PALETTES.amber).sun[0];
	const eyeCode = (look) => eyeColorFor(look.eye, look.eyeColor) || EYE_COLORS.den.mau;
	function shapePickerHtml(look, opts) {
		const extra = { vanh: !!opts.vanh, anh: opts.image ? look.image : '' };
		return Object.keys(SHAPES)
			.map((name) => {
				const face = portrait(name, look.palette, Object.assign({}, extra, portraitOpts(look)));
				return (
					`<button type="button" class="pet-pick" data-pet-shape="${esc(name)}" aria-pressed="${name === look.shape}">` +
					`${face}<span>${esc(tr(SHAPES[name].key))}</span></button>`
				);
			})
			.join('');
	}
	const colorAttr = (kind) => (kind === 'eye' ? 'eye-color' : 'color');
	// The CUSTOM swatch: a round dot covered by a transparent <input type="color">, so a tap
	// opens the OS colour picker. Unpicked it shows a rainbow ring (CSS), picked it wears the
	// colour. A code field goes under it because not every phone picker lets you type a code,
	// and owners need to paste their exact brand colour.
	function customSwatch(kind, active, fill, value, text) {
		const dot = active ? 'background:' + esc(fill) : '';
		return (
			`<label class="pet-swatch pet-swatch-custom" data-pet-custom="${kind}" aria-pressed="${active}" title="${esc(text)}">` +
			`<i style="${dot}"></i>` +
			`<input type="color" data-pet-${colorAttr(kind)} value="${esc(value)}" aria-label="${esc(text)}"></label>`
		);
	}
	function hexField(kind, value) {
		return (
			`<label class="pet-hex"><span>${esc(tr('settings.pet_hex', 'Color code'))}</span>` +
			`<input type="text" data-pet-${colorAttr(kind)}-hex value="${esc(value.toUpperCase())}" maxlength="7" ` +
			'spellcheck="false" autocomplete="off" autocapitalize="off"></label>'
		);
	}
	function sectionHead(title, tag, tagText) {
		const badge = tag ? `<span class="gcard-tag" data-pet-tag="${tag}">${esc(tagText)}</span>` : '';
		return `<div class="settings-card-head pet-ed-head"><b>${esc(title)}</b>${badge}</div>`;
	}
	function slider(attr, min, max, step, value, startText, endText, aria) {
		return (
			`<div class="pet-range-row"><span>${esc(startText)}</span>` +
			`<input type="range" class="pet-range" ${attr} min="${min}" max="${max}" step="${step}" value="${value}" aria-label="${esc(aria)}">` +
			`<span>${esc(endText)}</span></div>`
		);
	}
	function swatchButton(attr, name, active, fill, text) {
		return (
			`<button type="button" class="pet-swatch" ${attr}="${esc(name)}" aria-pressed="${active}" title="${esc(text)}" aria-label="${esc(text)}">` +
			`<i style="background:${esc(fill)}"></i></button>`
		);
	}
	function editorHtml(look0, opts) {
		const o = opts || {};
		const look = normalizeLook(look0);
		const customText = tr('pet.color.custom', 'Custom');
		const parts = [];
		if (o.image) parts.push(pictureHtml(look));
		parts.push(
			sectionHead(tr('settings.pet_shape', 'Shape')),
			`<div class="pet-picker" role="group" data-pet-part="shapes">${shapePickerHtml(look, o)}</div>`,
		);
		if (o.size) {
			const sizeText = tr('settings.pet_size', 'Size');
			parts.push(
				sectionHead(sizeText, 'size', sizeLabel(look.size)),
				slider(
					'data-pet-size',
					SIZE_MIN,
					SIZE_MAX,
					2,
					look.size,
					tr('pet.size.nho', 'Small'),
					tr('pet.size.rat_lon', 'Extra large'),
					sizeText,
				),
			);
		}
		const paletteSwatches = Object.keys(PALETTES).map((name) => {
			const text = tr(PALETTES[name].key);
			return swatchButton('data-pet-palette', name, name === look.palette, toneFor(name)[0], text);
		});
		const paletteCustom = look.palette === 'custom';
		parts.push(
			sectionHead(tr('settings.pet_color', 'Palette'), 'palette', paletteLabel(look)),
			'<div class="pet-picker" role="group">' +
				paletteSwatches.join('') +
				customSwatch(
					'palette',
					paletteCustom,
					toneFor('custom', look.color)[0],
					look.color,
					customText,
				) +
				'</div>',
			hexField('palette', paletteCode(look)),
		);
		const eyeSwatches = Object.keys(EYE_COLORS).map((name) => {
			const text = tr(EYE_COLORS[name].key);
			return swatchButton('data-pet-eye', name, name === look.eye, EYE_COLORS[name].mau, text);
		});
		parts.push(
			sectionHead(tr('settings.pet_eye', 'Eye colour'), 'eye', eyeLabel(look)),
			'<div class="pet-picker" role="group">' +
				eyeSwatches.join('') +
				customSwatch(
					'eye',
					look.eye === 'custom',
					look.eyeColor,
					look.eyeColor,
					tr('pet.eye.custom', 'Custom'),
				) +
				'</div>',
			hexField('eye', eyeCode(look)),
		);
		const eyeSizeText = tr('settings.pet_eye_size', 'Eye size');
		parts.push(
			sectionHead(eyeSizeText, 'eyeSize', eyeSizeLabel(look.eyeSize)),
			slider(
				'data-pet-eye-size',
				EYE_MIN,
				EYE_MAX,
				0.05,
				look.eyeSize,
				tr('pet.eyesize.nho', 'Small'),
				tr('pet.eyesize.rat_to', 'Extra large'),
				eyeSizeText,
			),
		);
		return parts.join('');
	}
	// ---- Own picture (mascot page only, opts.image) ----
	// Uploads go through the partner avatar store (NaotaAvatar.uploadImage: square crop, 256px,
	// EXIF dropped in the browser). The drawn face stays underneath, so "Use the Naota face"
	// brings it straight back. The tab icon switch only shows while a picture is in use.
	function pictureHtml(look) {
		const inUse = !!look.image;
		const icon = typeof window.ic === 'function' ? window.ic('image') : '';
		const uploadText = tr(
			inUse ? 'settings.pet_image_change' : 'settings.pet_image_upload',
			'Upload a picture',
		);
		let html =
			'<div class="settings-card-head pet-ed-head">' +
			`<b>${esc(tr('settings.pet_image', 'Own picture'))}</b>` +
			(inUse
				? `<span class="gcard-tag">${esc(tr('settings.pet_image_on', 'In use'))}</span>`
				: '') +
			'</div>' +
			'<div class="aa-upload pet-upload">' +
			`<button type="button" class="gcard-btn ghost" data-pet-upload>${icon} ${esc(uploadText)}</button>` +
			(inUse
				? '<button type="button" class="gcard-btn ghost" data-pet-unimg>' +
					esc(tr('settings.pet_image_remove', 'Use the Naota face')) +
					'</button>'
				: '') +
			'<input type="file" accept="image/png,image/jpeg,image/webp,image/gif" data-pet-file hidden></div>' +
			'<div class="aa-upload-msg pet-upload-msg" role="status" aria-live="polite"></div>';
		if (inUse) {
			html +=
				`<label class="pet-favicon"><input type="checkbox" data-pet-favicon${look.favicon ? ' checked' : ''}> ` +
				`<span>${esc(tr('settings.pet_favicon', 'Use as the browser tab icon'))}</span></label>`;
		}
		return html;
	}

	// While DRAGGING (input events) only the pieces that change are touched, never a full
	// redraw: redrawing would replace the slider under the finger and break the drag.
	function refreshLive(host, look, opts) {
		const find = (selector) => host.querySelector(selector);
		const shapes = find('[data-pet-part="shapes"]');
		if (shapes) shapes.innerHTML = shapePickerHtml(look, opts);
		const tags = {
			size: sizeLabel(look.size),
			palette: paletteLabel(look),
			eye: eyeLabel(look),
			eyeSize: eyeSizeLabel(look.eyeSize),
		};
		for (const name of Object.keys(tags)) {
			const tag = find(`[data-pet-tag="${name}"]`);
			if (tag) tag.textContent = tags[name];
		}
		host.querySelectorAll('[data-pet-palette]').forEach((button) => {
			button.setAttribute('aria-pressed', String(button.dataset.petPalette === look.palette));
		});
		host.querySelectorAll('[data-pet-eye]').forEach((button) => {
			button.setAttribute('aria-pressed', String(button.dataset.petEye === look.eye));
		});
		const customs = [
			['palette', look.palette === 'custom', toneFor('custom', look.color)[0]],
			['eye', look.eye === 'custom', look.eyeColor],
		];
		for (const [kind, active, fill] of customs) {
			const swatch = find(`[data-pet-custom="${kind}"]`);
			if (!swatch) continue;
			swatch.setAttribute('aria-pressed', String(active));
			swatch.querySelector('i').style.background = active ? fill : '';
		}
		// Leave a code field alone while the owner is typing in it.
		const typing = document.activeElement;
		const paletteField = find('[data-pet-color-hex]');
		const eyeField = find('[data-pet-eye-color-hex]');
		if (paletteField && paletteField !== typing)
			paletteField.value = paletteCode(look).toUpperCase();
		if (eyeField && eyeField !== typing) eyeField.value = eyeCode(look).toUpperCase();
	}
	const EDITOR_ATTRS = [
		'data-pet-shape',
		'data-pet-palette',
		'data-pet-eye',
		'data-pet-size',
		'data-pet-eye-size',
		'data-pet-color',
		'data-pet-eye-color',
		'data-pet-color-hex',
		'data-pet-eye-color-hex',
	];
	// Selector that finds the focused control again after a full redraw.
	function focusSelector(host) {
		const focused = document.activeElement;
		if (!focused || !host.contains(focused)) return null;
		const attr = EDITOR_ATTRS.find((name) => focused.hasAttribute(name));
		if (!attr) return null;
		const value = focused.getAttribute(attr);
		return value ? `[${attr}="${value}"]` : `[${attr}]`;
	}
	// Wire the editor inside `host` (where editorHtml was put). onChange(patch, live, look):
	// `live` means a drag or hover in the picker, not the final choice yet (see setCfg).
	// Events are DELEGATED on the host: the shape picker is redrawn constantly while the eye
	// slider moves, so per-button listeners would be lost on every redraw.
	function editorBind(host, look0, onChange, opts) {
		if (!host || !host.addEventListener) return;
		const editor = { look: normalizeLook(look0), onChange, opts: opts || {} };
		const alreadyBound = !!host._petEditor;
		host._petEditor = editor;
		if (alreadyBound) return;

		function change(patch, live) {
			editor.look = normalizeLook(Object.assign({}, editor.look, patch));
			try {
				if (editor.onChange) editor.onChange(patch, !!live, Object.assign({}, editor.look));
			} catch (e) {}
			if (live) {
				refreshLive(host, editor.look, editor.opts);
				return;
			}
			// Final choice: redraw everything so every preview matches, then give focus back to
			// the control just used (keyboard users are not thrown to the top each time).
			const refocus = focusSelector(host);
			host.innerHTML = editorHtml(editor.look, editor.opts);
			if (!refocus) return;
			const again = host.querySelector(refocus);
			if (again) {
				try {
					again.focus();
				} catch (e) {}
			}
		}
		// A colour code being typed: preview only once it is complete; leaving the field
		// (change) commits. A bad code gets a red border (aria-invalid) and the colour stays.
		function readCode(field, colorKey, selection, live) {
			const code = hex(field.value);
			field.setAttribute('aria-invalid', code ? 'false' : 'true');
			if (!code) return;
			change(Object.assign({ [colorKey]: code }, selection), live);
		}
		function onField(e, live) {
			const field = e.target;
			if (!field || !field.hasAttribute) return;
			const has = (name) => field.hasAttribute(name);
			if (has('data-pet-file')) {
				if (!live) uploadPicture(field);
			} else if (has('data-pet-favicon')) {
				if (!live) change({ favicon: !!field.checked });
			} else if (has('data-pet-size')) change({ size: Number(field.value) }, live);
			else if (has('data-pet-eye-size')) change({ eyeSize: Number(field.value) }, live);
			else if (has('data-pet-color')) change({ palette: 'custom', color: field.value }, live);
			else if (has('data-pet-eye-color')) change({ eye: 'custom', eyeColor: field.value }, live);
			else if (has('data-pet-color-hex')) readCode(field, 'color', { palette: 'custom' }, live);
			else if (has('data-pet-eye-color-hex')) readCode(field, 'eyeColor', { eye: 'custom' }, live);
		}
		// Upload the chosen file, then switch to it. A failure keeps the current look and says
		// why under the button.
		function uploadPicture(input) {
			const file = input.files && input.files[0];
			input.value = '';
			if (!file) return;
			const button = host.querySelector('[data-pet-upload]');
			const status = host.querySelector('.pet-upload-msg');
			const avatars = window.NaotaAvatar;
			const say = (text, isError) => {
				if (!status) return;
				status.textContent = text;
				status.classList.toggle('loi', !!isError);
			};
			const failText = tr('settings.pet_image_fail', 'Could not upload the picture.');
			if (!avatars || !avatars.uploadImage) {
				say(failText, true);
				return;
			}
			if (button) button.disabled = true;
			say('', false);
			avatars
				.uploadImage(file, () => say(tr('ws.avatar_uploading', 'Uploading...'), false))
				.then((name) => {
					if (!isPictureName(name)) throw new Error('');
					change({ image: name });
				})
				.catch((err) => {
					if (button) button.disabled = false;
					// Cancelled in the crop frame: nothing to say.
					if (avatars.isCancel && avatars.isCancel(err)) {
						say('', false);
						return;
					}
					const message = err && err.message;
					const useful = message && message !== 'decode' && message !== 'encode';
					say(useful ? message : failText, true);
				});
		}

		host.addEventListener('click', (e) => {
			if (e.target.closest('[data-pet-upload]')) {
				const picker = host.querySelector('[data-pet-file]');
				if (picker) picker.click();
				return;
			}
			if (e.target.closest('[data-pet-unimg]')) {
				change({ image: '' });
				return;
			}
			const choice = e.target.closest('[data-pet-shape], [data-pet-palette], [data-pet-eye]');
			if (!choice || !host.contains(choice)) return;
			const { petShape, petPalette, petEye } = choice.dataset;
			if (petShape) change({ shape: petShape });
			else if (petPalette) change({ palette: petPalette });
			else if (petEye) change({ eye: petEye });
		});
		host.addEventListener('input', (e) => onField(e, true));
		host.addEventListener('change', (e) => onField(e, false));
		// Enter in a code field commits without leaving it.
		host.addEventListener('keydown', (e) => {
			const field = e.target;
			if (e.key !== 'Enter' || !field || !field.matches) return;
			if (!field.matches('[data-pet-color-hex], [data-pet-eye-color-hex]')) return;
			e.preventDefault();
			onField(e, false);
		});
	}

	// ---- Mark in the sidebar ----
	// With the mascot on, the logo slot could show the same face so the app wears one identity.
	// With it off, OR with the owner's own logo uploaded, the original <img src="/brand-logo">
	// comes back: an owner's logo is theirs and no creature covers it. Only the INSIDE of the
	// mark slot is replaced; the "NAOTA" text sits next to it in the same block and replacing
	// the block would wipe it on every shape or palette change.
	const MARK_SLOTS = '.rail-brand .brand-mark, .brand .brand-icon';
	let ownLogo = false; // the owner uploaded their own logo
	// Portrait options matching the live pet: custom body, eye colour, eye size, picture.
	const liveOpts = () => ({
		mau: cfg.color,
		mat: cfg.eye,
		mauMat: cfg.eyeColor,
		coMat: cfg.eyeSize,
		anh: cfg.image,
	});
	// NAOTA 1.0.0 (decided 31/10/2026): the logo slot always shows the NAOTA wordmark and the
	// mascot never replaces it. The function and the way back to <img> stay, so turning it on
	// again is a one-line change here.
	const markInUse = () => false && !!cfg.enabled && !ownLogo;
	function paintMark() {
		const useMark = markInUse();
		document.querySelectorAll(MARK_SLOTS).forEach((slot) => {
			if (slot.dataset.brandGoc === undefined) slot.dataset.brandGoc = slot.innerHTML;
			if (useMark) {
				slot.classList.add('brand-pet');
				slot.innerHTML = portrait(cfg.shape, cfg.palette, liveOpts());
				return;
			}
			if (!slot.classList.contains('brand-pet')) return;
			slot.classList.remove('brand-pet');
			slot.innerHTML = slot.dataset.brandGoc;
		});
	}

	// ---- Tab icon from the own picture ----
	// The server already writes the right icon into the page (server/main.py, /pet-icon), so the
	// first paint is right. This follows later changes: upload, removal, the switch. Browsers
	// cache icons stubbornly and some ignore a changed href, so the old <link> tags are
	// replaced, as branding.js does.
	const faviconHref = () =>
		cfg.image && cfg.favicon ? '/pet-icon?v=' + cfg.image.split('.')[0] : '';
	function replaceIcons(href) {
		try {
			const head = document.head;
			if (!head || !head.querySelectorAll) return;
			const old = head.querySelectorAll(
				'link[rel="icon"], link[rel="shortcut icon"], link[rel="apple-touch-icon"]',
			);
			Array.prototype.forEach.call(old, (link) => {
				if (link.parentNode) link.parentNode.removeChild(link);
			});
			for (const rel of ['icon', 'apple-touch-icon']) {
				const link = document.createElement('link');
				link.setAttribute('rel', rel);
				link.setAttribute('href', href);
				head.appendChild(link);
			}
		} catch (e) {
			// The tab icon is decoration: never break the pet over it.
		}
	}
	function syncFavicon() {
		try {
			const current =
				document.head &&
				document.head.querySelector &&
				document.head.querySelector('link[rel="icon"]');
			const shown = (current && current.getAttribute('href')) || '';
			const wanted = faviconHref();
			if (wanted) {
				if (shown !== wanted) replaceIcons(wanted);
				return;
			}
			// Back to the logo only while the tab still shows a mascot picture.
			if (shown.indexOf('/pet-icon') === 0) replaceIcons('/brand-logo?v=' + Date.now());
		} catch (e) {}
	}

	window.NaotaPet = {
		setState,
		react,
		setCfg,
		setEnabled,
		get: () => Object.assign({}, cfg),
		shapes: () => SHAPES,
		sizes: () => SIZES,
		palettes: () => PALETTES,
		// `mau` only matters for "custom". An unknown name gives null, as before.
		toneOf(name, color) {
			if (name === 'custom') return hex(color) ? toneFor(name, color) : null;
			return PALETTES[name] ? PALETTES[name][isLight() ? 'sun' : 'moon'] : null;
		},
		// The Settings page merges the server config in: localStorage is only the first-paint
		// copy, the server is the per-person source.
		hydrate(saved) {
			if (!saved || typeof saved !== 'object') return;
			cfg = normalize(overlaySaved(saved));
			writeLocal();
			if (root) refreshAll();
			paintMark();
			syncFavicon();
		},
		// branding.js calls this when the owner uploads a logo or restores the default.
		setLogoRieng(own) {
			ownLogo = !!own;
			paintMark();
		},
		// The mascot page preview and the sidebar mark: one function, one face.
		previewSvg: portrait,
		markSvg: () => portrait(cfg.shape, cfg.palette, liveOpts()),
		// Eye colours for the picker: {name: {key, mau}}, so callers need no second table.
		eyeColors: () => Object.assign({}, EYE_COLORS),
		// The eye size steps (old-config anchors and slider labels).
		eyeSizes: () => EYE_SIZES,
		// The shared look editor (mascot page and partner avatar settings).
		editorHtml,
		editorBind,
		// Normalise a colour code ("#abc", "ABCDEF" -> "#aabbcc"; invalid -> "").
		hex,
		// Is the sidebar using the mascot face instead of the logo?
		usingMark: () => markInUse(),
		// Save to the server NOW and read back to be sure it landed (mascot page Save button).
		luu: saveAndVerify,
		// The tab icon the mascot picture wants, "" when the logo should stay (branding.js asks).
		faviconHref,
	};

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
	else init();
})();
