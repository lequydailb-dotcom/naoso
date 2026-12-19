// Naota's interface sounds and their on/off switch (window.NaotaSound). The owner asked for them in two steps:
// "nút tích nghe thật đã tai, nút phá băng cũng vậy", then "để bật tắt âm thanh vào chỗ gần với chỗ sáng tối, không
// cần có volume chỉnh chỉ cần nút thôi".
// Everything is synthesized with Web Audio, no sound files: a crisp click and a bright ding for a tick, a rising
// sparkle for a priority, a whoosh into a warm chord when a habit lights up, cracking ice then glass chimes when it
// thaws, a short fanfare for a celebration. The switch (#soundToggle, beside #themeToggle) is a single setting for
// this device and off means silence everywhere. A hidden tab stays quiet; without Web Audio nothing plays.
(() => {
	'use strict';

	const STORAGE_KEY = 'naota.sound';
	const MASTER_GAIN = 0.55;
	const SILENT = 0.0001;

	let context = null; // null: not created yet, false: this browser has no Web Audio
	let noiseBuffer = null;

	function liveContext() {
		if (context === false) return null;
		try {
			if (!context) {
				const Ctor = window.AudioContext || window.webkitAudioContext;
				context = Ctor ? new Ctor() : false;
				if (!context) return null;
			}
			if (context.state === 'suspended' && context.resume) context.resume();
			return context;
		} catch (err) {
			context = false;
			return null;
		}
	}

	function envelope(gain, at, peak, attack, dur) {
		gain.gain.setValueAtTime(SILENT, at);
		gain.gain.exponentialRampToValueAtTime(peak, at + attack);
		gain.gain.exponentialRampToValueAtTime(SILENT, at + dur);
	}

	// One oscillator note; `glideTo` slides the pitch during the first 60% of the note.
	function tone(ac, out, freq, at, dur, wave, peak, glideTo) {
		const osc = ac.createOscillator();
		const gain = ac.createGain();
		osc.type = wave || 'sine';
		osc.frequency.setValueAtTime(freq, at);
		if (glideTo) osc.frequency.exponentialRampToValueAtTime(glideTo, at + dur * 0.6);
		envelope(gain, at, peak, 0.006, dur);
		osc.connect(gain);
		gain.connect(out);
		osc.start(at);
		osc.stop(at + dur + 0.03);
	}

	function whiteNoise(ac) {
		if (noiseBuffer && noiseBuffer.sampleRate === ac.sampleRate) return noiseBuffer;
		noiseBuffer = ac.createBuffer(1, Math.floor(ac.sampleRate * 0.5), ac.sampleRate);
		const samples = noiseBuffer.getChannelData(0);
		for (let n = 0; n < samples.length; n++) samples[n] = Math.random() * 2 - 1;
		return noiseBuffer;
	}

	// A burst of filtered noise; `sweepTo` moves the filter frequency over the whole burst.
	function noise(ac, out, at, dur, peak, filterType, freq, sweepTo, q) {
		const source = ac.createBufferSource();
		const filter = ac.createBiquadFilter();
		const gain = ac.createGain();
		source.buffer = whiteNoise(ac);
		filter.type = filterType;
		filter.Q.value = q || 1;
		filter.frequency.setValueAtTime(freq, at);
		if (sweepTo) filter.frequency.exponentialRampToValueAtTime(sweepTo, at + dur);
		envelope(gain, at, peak, Math.min(0.01, dur / 4), dur);
		source.connect(filter);
		filter.connect(gain);
		gain.connect(out);
		source.start(at);
		source.stop(at + dur + 0.02);
	}

	function arpeggio(ac, out, notes, start, step, dur, wave, peak) {
		notes.forEach((freq, n) => tone(ac, out, freq, start + n * step, dur, wave, peak));
	}

	// Each recipe schedules its notes on `out`; `dest` is there for recipes that chain another sound.
	const SOUNDS = {
		tick(ac, out, dest, at) {
			noise(ac, out, at, 0.03, 0.3, 'bandpass', 3200, 1800, 1.4); // the click
			tone(ac, out, 520, at, 0.07, 'sine', 0.32, 1250); // the pop
			tone(ac, out, 1568, at + 0.035, 0.42, 'triangle', 0.2); // the ding, G6 with D7
			tone(ac, out, 2349, at + 0.035, 0.3, 'sine', 0.07);
		},
		star(ac, out, dest, at) {
			SOUNDS.tick(ac, out, dest, at);
			arpeggio(ac, out, [1047, 1319, 1568, 2093, 2637], at + 0.09, 0.05, 0.34, 'triangle', 0.12);
			tone(ac, out, 4186, at + 0.36, 0.5, 'sine', 0.05);
		},
		lit(ac, out, dest, at) {
			noise(ac, out, at, 0.3, 0.3, 'bandpass', 260, 2600, 0.9); // the flame's whoosh
			tone(ac, out, 196, at, 0.3, 'sine', 0.24, 392);
			tone(ac, out, 784, at + 0.17, 0.55, 'triangle', 0.2); // a warm chord
			tone(ac, out, 988, at + 0.19, 0.55, 'triangle', 0.15);
			tone(ac, out, 1175, at + 0.21, 0.6, 'sine', 0.13);
		},
		thaw(ac, out, dest, at) {
			[
				[0, 0.035, 0.36, 2600],
				[0.05, 0.03, 0.32, 3400],
				[0.11, 0.05, 0.38, 2200],
			].forEach(([delay, dur, peak, freq]) => {
				noise(ac, out, at + delay, dur, peak, 'highpass', freq, 0, 0.7); // the ice cracking
			});
			tone(ac, out, 170, at, 0.16, 'sine', 0.22, 80);
			// glass chimes while it melts, and then the fire is back
			arpeggio(ac, out, [2637, 3136, 3520, 4186, 5274], at + 0.17, 0.055, 0.45, 'sine', 0.09);
			schedule(ac, dest, 'lit', at + 0.42);
		},
		cel(ac, out, dest, at) {
			[523, 659, 784, 1047].forEach((freq, n) => {
				tone(ac, out, freq, at + n * 0.09, n === 3 ? 0.9 : 0.32, 'triangle', 0.21);
			});
			tone(ac, out, 1319, at + 0.27, 0.9, 'sine', 0.08);
			tone(ac, out, 1568, at + 0.27, 0.9, 'sine', 0.06);
		},
	};

	// Pure scheduling on any context (a live one, or an OfflineAudioContext in a test).
	function schedule(ac, dest, kind, at) {
		const out = ac.createGain();
		out.gain.value = MASTER_GAIN;
		out.connect(dest);
		if (Object.prototype.hasOwnProperty.call(SOUNDS, kind)) SOUNDS[kind](ac, out, dest, at);
	}

	function isEnabled() {
		try {
			return localStorage.getItem(STORAGE_KEY) !== 'off';
		} catch (err) {
			return true;
		}
	}

	function play(kind) {
		if (!isEnabled() || document.hidden) return;
		const ac = liveContext();
		if (!ac) return;
		try {
			schedule(ac, ac.destination, kind, ac.currentTime + 0.01);
		} catch (err) {
			/* no sound is fine */
		}
	}

	// The button shows the state right NOW, like the light/dark one: a speaker with waves when on, crossed out when off.
	function refreshButton() {
		const button = document.getElementById('soundToggle');
		if (!button) return;
		const enabled = isEnabled();
		const key = enabled ? 'top.sound_on' : 'top.sound_off';
		let label = window.t ? window.t(key) : key;
		if (label === key) {
			label = enabled
				? 'Sound effects are on - click to turn them off'
				: 'Sound effects are off - click to turn them on';
		}
		button.setAttribute('aria-pressed', String(enabled));
		button.title = label;
		button.setAttribute('aria-label', label);
	}

	function set(value) {
		try {
			localStorage.setItem(STORAGE_KEY, value ? 'on' : 'off');
		} catch (err) {
			// Private mode: the choice lasts for this page only.
		}
		refreshButton();
	}

	function toggle() {
		const next = !isEnabled();
		set(next);
		if (next) play('tick'); // switching on answers with the tick itself
	}

	function init() {
		const button = document.getElementById('soundToggle');
		if (button) button.addEventListener('click', toggle);
		refreshButton();
		window.addEventListener('naota:i18n', refreshButton);
		// Other tabs follow a change made here.
		window.addEventListener('storage', (event) => {
			if (event.key === STORAGE_KEY) refreshButton();
		});
	}

	window.NaotaSound = { on: isEnabled, set, play, _sfxPlay: schedule };
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
	else init();
})();
