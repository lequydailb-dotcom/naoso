/* mic-test.js - the "Test mic" and "Test speaker" buttons in Settings > Voice.

   Automatic checks all run on silence, so a muted mic, an input level at zero or a privacy shutter
   pass every one of them and the call just hears nothing. Only someone talking can tell: the meter
   runs for 5 seconds and the loudest level is reported, with a hint when it stayed close to zero.
   The mic opens with the same options a call uses (echo cancellation, noise suppression, gain),
   so the meter shows what Naota will hear. Both tests use the mic and speaker chosen right next
   to them (audio-devices.js), and a finished mic test refreshes those pickers (browsers only
   name devices once access was granted).

   The pure helpers (level, verdict) are exported for node tests; the buttons are wired only in a
   page. */
(function () {
	'use strict';

	const TEST_MS = 5000;
	// A peak below QUIET means nothing was heard; below FAINT, very little.
	const QUIET = 0.04;
	const FAINT = 0.12;
	const CALL_AUDIO = {
		echoCancellation: true,
		noiseSuppression: true,
		autoGainControl: true,
		channelCount: 1,
	};
	// [frequency in Hz, start offset in seconds] of the two chime notes.
	const CHIME = [
		[660, 0],
		[880, 0.25],
	];

	// Root mean square of a block of float samples, scaled so normal speech lands mid-meter (0..1).
	const level = (samples) => {
		const count = samples ? samples.length : 0;
		let energy = 0;
		for (let index = 0; index < count; index++) energy += samples[index] * samples[index];
		return count ? Math.min(1, Math.sqrt(energy / count) * 4) : 0;
	};

	// 'silent', 'low' or 'ok' for the loudest level measured during the test.
	const verdict = (peak) => (!(peak >= QUIET) ? 'silent' : peak < FAINT ? 'low' : 'ok');

	const api = { level, verdict, TEST_MS };
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
	if (typeof window === 'undefined' || typeof document === 'undefined') return;
	window.NaotaMicTest = api;

	// Runs `work`, swallowing whatever it throws (and giving `fallback` back instead).
	function quietly(work, fallback) {
		try {
			return work();
		} catch {
			return fallback;
		}
	}
	const say = (key, vars) => quietly(() => (window.t ? window.t(key, vars) : key), key);
	const byId = (id) => document.getElementById(id);
	const RESULT_KEYS = {
		ok: 'settings.vc_mic_ok',
		low: 'settings.vc_mic_low',
		silent: 'settings.vc_mic_silent',
	};
	let busy = false;

	const audioContext = () => new (window.AudioContext || window.webkitAudioContext)();

	function openMic() {
		const devices = window.NaotaAudioDevices;
		if (devices) return devices.getMic(CALL_AUDIO);
		return navigator.mediaDevices.getUserMedia({ audio: CALL_AUDIO });
	}

	// Animate the meter for TEST_MS and resolve with the highest level seen.
	function measure(analyser, meter) {
		const block = new Float32Array(analyser.fftSize);
		const stopAt = Date.now() + TEST_MS;
		let loudest = 0;
		const tick = (resolve) => {
			analyser.getFloatTimeDomainData(block);
			const now = level(block);
			if (now > loudest) loudest = now;
			meter.style.width = Math.round(now * 100) + '%';
			if (Date.now() < stopAt) requestAnimationFrame(() => tick(resolve));
			else resolve(loudest);
		};
		return new Promise(tick);
	}

	const testMic = async () => {
		const meter = byId('vcMicBar');
		const result = byId('vcMicResult');
		const button = byId('vcMicTest');
		if (busy || !meter || !result) return;
		busy = true;
		if (button) button.disabled = true;
		result.textContent = say('settings.vc_mic_speak');
		let stream = null;
		let context = null;
		try {
			stream = await openMic();
			context = audioContext();
			const analyser = context.createAnalyser();
			analyser.fftSize = 2048;
			context.createMediaStreamSource(stream).connect(analyser);
			const peak = await measure(analyser, meter);
			result.textContent = say(RESULT_KEYS[verdict(peak)], { pct: Math.round(peak * 100) });
		} catch (e) {
			result.textContent = say('settings.vc_mic_denied', { err: (e && e.name) || 'error' });
		} finally {
			quietly(() => stream && stream.getTracks().forEach((track) => track.stop()));
			quietly(() => context && context.close());
			meter.style.width = '0%';
			if (button) button.disabled = false;
			busy = false;
			quietly(() => window.NaotaAudioDevices && window.NaotaAudioDevices.refresh());
		}
	};

	// Two rising notes through `context`, then the context is closed.
	function playChime(context) {
		const gain = context.createGain();
		gain.connect(context.destination);
		for (const [frequency, offset] of CHIME) {
			const tone = context.createOscillator();
			tone.frequency.value = frequency;
			tone.connect(gain);
			tone.start(context.currentTime + offset);
			tone.stop(context.currentTime + offset + 0.22);
		}
		const envelope = gain.gain;
		envelope.setValueAtTime(0.0001, context.currentTime);
		envelope.exponentialRampToValueAtTime(0.3, context.currentTime + 0.03);
		envelope.exponentialRampToValueAtTime(0.0001, context.currentTime + 0.5);
		setTimeout(() => quietly(() => context.close()), 800);
	}

	// A short chime on the chosen output, so "I hear nothing" is told apart from "the speaker is off".
	const testSpeaker = () => {
		const result = byId('vcMicResult');
		const show = (key) => {
			if (result) result.textContent = say(key);
		};
		const fail = () => show('settings.vc_spk_fail');
		try {
			// Created inside the press: an iPhone only allows sound from a context made by one.
			const context = audioContext();
			const chime = () => {
				try {
					playChime(context);
					show('settings.vc_spk_played');
				} catch {
					fail();
				}
			};
			const devices = window.NaotaAudioDevices;
			// When the context can be routed, wait for the chosen speaker, or the chime would begin
			// on the default one. Elsewhere (Safari, iPhone) play at once, still inside the press.
			const routable = devices && devices.applySpeaker && typeof context.setSinkId === 'function';
			if (!routable) return chime();
			devices.applySpeaker(context).then(chime, chime);
		} catch {
			fail();
		}
	};

	function wireOnce(button, handler) {
		if (!button || button._wired) return;
		button._wired = true;
		button.addEventListener('click', handler);
	}

	const wire = () => {
		wireOnce(byId('vcMicTest'), testMic);
		wireOnce(byId('vcSpkTest'), testSpeaker);
	};
	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
	else wire();
})();
