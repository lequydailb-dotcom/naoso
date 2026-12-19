/* effort-slider.js - the thinking-level slider in the composer.
 * The pure helpers (stops, position, lock) run under node tests; the drawing (an orange particle
 * canvas) only runs in a browser. The Fast mode bolt sits in this popover's top-right corner (it
 * used to be a composer button of its own, which is now the plan usage ring). Particles move only
 * while Fast mode is on; otherwise the fill is a still gradient.
 */
(function () {
	'use strict';

	var LEVELS = ['off', 'low', 'medium', 'high', 'xhigh', 'ultra'];
	var TOP = LEVELS.length - 1;
	var LOCKED_SUFFIX = /-(minimal|low|medium|high|xhigh|max)$/i;
	// Written out in full: the i18n test looks for literal keys, so no "eff." + level joins.
	var LABEL_KEY = {
		off: 'eff.off',
		low: 'eff.low',
		medium: 'eff.medium',
		high: 'eff.high',
		xhigh: 'eff.xhigh',
		ultra: 'eff.ultra',
	};
	var SUFFIX_TO_LEVEL = { minimal: 'low', max: 'ultra' };
	var EDGE = 13; // px between the track's ends and the first / last stop
	var THUMB_HALF = 11;
	var SPECKS = 70;
	var FALLBACK_ACCENT = '#ff7a3c';
	var MOTION_QUERY = '(prefers-reduced-motion: reduce)';

	function clamp(n, low, high) {
		return Math.min(high, Math.max(low, n));
	}

	function levelFromRatio(r) {
		var share = clamp(Number(r) || 0, 0, 1);
		return LEVELS[clamp(Math.round(share * TOP), 0, TOP)];
	}

	function ratioFromLevel(v) {
		var stop = LEVELS.indexOf(v);
		return stop === -1 ? 0 : stop / TOP;
	}

	// Antigravity models name their level (agy rejects an extra --effort), so the slider is locked.
	function isLocked(provider, model) {
		if (provider !== 'antigravity-cli') return false;
		return LOCKED_SUFFIX.test(String(model || ''));
	}

	// The level a locked model actually runs at, mapped to a slider stop ("" if none).
	function lockedLevel(model) {
		var hit = LOCKED_SUFFIX.exec(String(model || ''));
		if (!hit) return '';
		var suffix = hit[1].toLowerCase();
		return SUFFIX_TO_LEVEL[suffix] || suffix;
	}

	var api = {
		LEVELS: LEVELS,
		LABEL_KEY: LABEL_KEY,
		levelFromRatio: levelFromRatio,
		ratioFromLevel: ratioFromLevel,
		isLocked: isLocked,
		lockedLevel: lockedLevel,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof document === 'undefined') return;

	function tw(key) {
		return window.t ? window.t(key) : key;
	}

	function motionQuery() {
		try {
			return window.matchMedia(MOTION_QUERY);
		} catch (err) {
			return null;
		}
	}

	var BOLT =
		'<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">' +
		'<path d="M13 2 4 14h6l-1 8 9-12h-6l1-8z"/></svg>';

	function popoverHtml(locked, withFast) {
		// "Recommended" sits in the head next to the level: as a row under the track it left a
		// blank line whenever another level was chosen.
		var head =
			'<div class="eff-head"><span class="eff-lbl"></span><span class="eff-val"></span>' +
			(locked ? '' : '<span class="eff-rec"></span>') +
			(withFast
				? '<button type="button" class="eff-fast" aria-label="Fast mode">' + BOLT + '</button>'
				: '') +
			'</div>';
		if (locked) return head + '<p class="eff-locked"></p>';
		var ticks = new Array(LEVELS.length + 1).join('<i></i>');
		return (
			head +
			'<div class="eff-ends"><span class="eff-faster"></span><span class="eff-smarter"></span></div>' +
			'<div class="eff-track" role="slider" tabindex="0" aria-valuemin="0" aria-valuemax="5">' +
			'<canvas class="eff-cv" aria-hidden="true"></canvas>' +
			'<div class="eff-ticks" aria-hidden="true">' +
			ticks +
			'</div><div class="eff-thumb" aria-hidden="true"></div></div>'
		);
	}

	function makeSpecks() {
		var list = [];
		for (var n = 0; n < SPECKS; n += 1) {
			list.push({
				x: Math.random(),
				y: Math.random(),
				s: Math.random() * 1.6 + 0.6,
				v: Math.random() * 0.0025 + 0.0008,
				p: Math.random() * 6,
			});
		}
		return list;
	}

	var KEY_STEPS = { ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1 };

	function mount(el, opt) {
		opt = opt || {};
		var value = LEVELS.indexOf(opt.value) === -1 ? 'off' : opt.value;
		var fast = opt.fast || null;
		el.innerHTML = popoverHtml(opt.locked, !!fast);
		el.querySelector('.eff-lbl').textContent = tw('eff.head');
		var levelText = el.querySelector('.eff-val');
		var fastOn = !!(fast && fast.supported && fast.on);
		var fastBtn = el.querySelector('.eff-fast');
		var redraw = function () {};

		function paintFast() {
			if (!fastBtn) return;
			fastBtn.setAttribute('aria-pressed', String(fastOn));
			fastBtn.setAttribute('aria-disabled', String(!fast.supported));
			fastBtn.title = fast.title ? fast.title(fastOn) : 'Fast mode';
		}

		if (fastBtn) {
			paintFast();
			fastBtn.addEventListener('click', function () {
				if (!fast.supported) return;
				fastOn = !fastOn;
				paintFast();
				redraw();
				if (fast.onToggle) fast.onToggle(fastOn);
			});
			// On hover the tooltip is refreshed with the brain's latest real Fast mode state.
			fastBtn.addEventListener('mouseenter', function () {
				if (fast.onHover) fast.onHover();
			});
		}

		if (opt.locked) {
			el.querySelector('.eff-locked').textContent = tw('eff.locked');
			levelText.textContent = tw(LABEL_KEY[opt.lockedValue] || LABEL_KEY[value]);
			return {
				set: function () {},
				setFast: function (on) {
					fastOn = !!on;
					paintFast();
				},
				refreshFast: paintFast,
				destroy: function () {
					el.innerHTML = '';
				},
			};
		}

		el.querySelector('.eff-faster').textContent = tw('eff.faster');
		el.querySelector('.eff-smarter').textContent = tw('eff.smarter');
		var recommended = el.querySelector('.eff-rec');
		recommended.textContent = tw('eff.recommended');
		var track = el.querySelector('.eff-track');
		var thumb = el.querySelector('.eff-thumb');
		var canvas = el.querySelector('.eff-cv');
		var pen = canvas.getContext && canvas.getContext('2d');
		var specks = makeSpecks();
		var frame = 0;
		var alive = true;
		var dragging = false;
		// Sizes and colour are read once, then on resize or a theme / motion change; never per frame.
		var pxW = 0;
		var pxH = 0;
		var accent = FALLBACK_ACCENT;
		var media = motionQuery();
		var calm = !!(media && media.matches);

		function measure() {
			pxW = track.clientWidth * 2;
			pxH = track.clientHeight * 2;
			accent = getComputedStyle(el).getPropertyValue('--accent').trim() || FALLBACK_ACCENT;
		}

		// Animate only with Fast mode on and motion allowed; otherwise draw one still frame.
		function moving() {
			return fastOn && !calm;
		}

		function kick() {
			if (!moving()) {
				cancelAnimationFrame(frame);
				draw(0);
			} else if (!frame) {
				frame = requestAnimationFrame(draw);
			}
		}
		redraw = kick;

		function onMotion() {
			calm = !!(media && media.matches);
			kick();
		}

		function onResize() {
			measure();
			if (!moving()) draw(0);
		}

		var watcher = null;
		if (window.ResizeObserver) {
			watcher = new ResizeObserver(onResize);
			watcher.observe(track);
		} else {
			window.addEventListener('resize', onResize);
		}
		if (media && media.addEventListener) media.addEventListener('change', onMotion);

		function fillPx() {
			return EDGE + (track.clientWidth - 2 * EDGE) * ratioFromLevel(value);
		}

		function paint() {
			var label = tw(LABEL_KEY[value]);
			thumb.style.left = fillPx() - THUMB_HALF + 'px';
			levelText.textContent = label;
			track.setAttribute('aria-valuenow', String(LEVELS.indexOf(value)));
			track.setAttribute('aria-valuetext', label);
			track.title = value === 'ultra' ? tw('eff.ultra_hint') : '';
			recommended.hidden = value !== 'medium';
		}

		function drawSpeck(speck, reach, t) {
			if (!calm) {
				speck.x += speck.v;
				if (speck.x > 1) speck.x = 0;
			}
			var px = speck.x * pxW;
			if (px > reach - 6) return;
			var depth = px / Math.max(reach, 1);
			var pulse = Math.abs(Math.sin((calm ? 0 : t) / 500 + speck.p));
			var alpha = (0.35 + 0.65 * pulse) * (0.3 + 0.7 * depth);
			pen.fillStyle = 'rgba(255,255,255,' + alpha.toFixed(2) + ')';
			pen.beginPath();
			pen.arc(px, speck.y * pxH, speck.s * (1 + depth), 0, 7);
			pen.fill();
		}

		function draw(t) {
			frame = 0;
			if (!alive || !pen) return;
			if (canvas.width !== pxW || canvas.height !== pxH) {
				canvas.width = pxW;
				canvas.height = pxH;
			}
			var reach = fillPx() * 2 + 20;
			var width = Math.max(reach, 0);
			pen.clearRect(0, 0, pxW, pxH);
			pen.globalAlpha = 1;
			var shade = pen.createLinearGradient(0, 0, reach, 0);
			shade.addColorStop(0, accent + '59');
			shade.addColorStop(1, accent);
			pen.fillStyle = shade;
			pen.beginPath();
			if (pen.roundRect) pen.roundRect(0, 0, width, pxH, pxH / 2);
			else pen.rect(0, 0, width, pxH);
			pen.fill();
			if (fastOn) {
				specks.forEach(function (speck) {
					drawSpeck(speck, reach, t);
				});
			}
			if (fastOn && !calm) frame = requestAnimationFrame(draw);
		}

		function set(level, fire) {
			if (LEVELS.indexOf(level) === -1 || level === value) return;
			value = level;
			paint();
			if (!moving()) draw(0);
			if (fire && opt.onChange) opt.onChange(level);
		}

		function pick(e) {
			var box = track.getBoundingClientRect();
			var share = (e.clientX - box.left - EDGE) / Math.max(box.width - 2 * EDGE, 1);
			set(levelFromRatio(share), true);
		}

		function stopDrag() {
			dragging = false;
		}

		track.addEventListener('pointerdown', function (e) {
			dragging = true;
			try {
				track.setPointerCapture(e.pointerId);
			} catch (err) {
				/* capture is optional */
			}
			pick(e);
		});
		track.addEventListener('pointermove', function (e) {
			if (dragging) pick(e);
		});
		track.addEventListener('pointerup', stopDrag);
		// A cancelled touch (scrolling, a system gesture) must end the drag, or the next hover
		// would keep changing the value.
		track.addEventListener('pointercancel', stopDrag);
		track.addEventListener('lostpointercapture', stopDrag);
		track.addEventListener('keydown', function (e) {
			var stop = LEVELS.indexOf(value);
			if (KEY_STEPS[e.key]) stop += KEY_STEPS[e.key];
			else if (e.key === 'Home') stop = 0;
			else if (e.key === 'End') stop = TOP;
			else return;
			e.preventDefault();
			set(LEVELS[clamp(stop, 0, TOP)], true);
		});

		measure();
		paint();
		frame = requestAnimationFrame(draw);

		return {
			set: function (level) {
				set(level, false);
			},
			setFast: function (on) {
				fastOn = !!on;
				paintFast();
				kick();
			},
			refreshFast: paintFast,
			focus: function () {
				track.focus();
			},
			destroy: function () {
				alive = false;
				cancelAnimationFrame(frame);
				if (watcher) watcher.disconnect();
				else window.removeEventListener('resize', onResize);
				if (media && media.removeEventListener) media.removeEventListener('change', onMotion);
				el.innerHTML = '';
			},
		};
	}

	api.mount = mount;
	window.NaotaEffortSlider = api;
})();
