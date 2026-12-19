/* quick-settings.js: whether replies are read aloud during this page session.

   Speech FOLLOWS THE MIC. app.js calls window.NaotaTts.set() whenever the mic goes on or off,
   and the mic is the only control that can turn speech on. The speaker buttons on the input
   bar (#ttsToggleBar) and in the header (#ttsToggle) are gone, and the Quick settings switch
   (#qsTts) was removed as a duplicate of the mic (tap the mic to call, hang up to mute). The
   code below still copes when that switch is missing.

   The state is deliberately NOT remembered across reloads: every page load starts silent,
   because nobody expects a page to start talking the moment it opens. So nothing is written
   to localStorage here. */
(() => {
	'use strict';

	const byId = (id) => document.getElementById(id);

	function safely(read, fallback) {
		try {
			return read();
		} catch (e) {
			return fallback;
		}
	}

	const voiceLayer = () => safely(() => (typeof voice !== 'undefined' ? voice : null), null);
	const label = (key) => safely(() => (window.t ? window.t(key) : key), key);
	const micIsOn = () =>
		safely(() => typeof handsFreeActive === 'function' && !!handsFreeActive(), false);

	// Every load starts muted, even if the mic was on last time; only turning the mic on
	// enables speech again.
	let speaking = false;

	// Show the speech state on the Quick settings switch.
	// While the mic is off the switch is locked: flipping it would only mute again and snap it
	// back with no explanation, which looks broken. Locking it and saying why in the title
	// tells the truth.
	function showState(on) {
		const toggle = byId('qsTts');
		if (!toggle) return;
		const locked = !on && !micIsOn();
		toggle.checked = on;
		toggle.disabled = locked;
		const row = (toggle.closest && toggle.closest('.qs-row')) || toggle;
		if (locked) row.title = label('qs.tts_can_mic');
		else if (row.removeAttribute) row.removeAttribute('title');
	}

	function silence(layer) {
		if (!layer.stopSpeaking) return;
		try {
			layer.stopSpeaking();
		} catch (e) {}
	}

	function setSpeech(on) {
		speaking = Boolean(on);
		const layer = voiceLayer();
		if (layer) {
			layer.ttsEnabled = on;
			if (!on) silence(layer);
		}
		showState(speaking);
	}

	function wireUp() {
		showState(speaking);
		const layer = voiceLayer();
		if (layer) layer.ttsEnabled = speaking;
		const toggle = byId('qsTts');
		if (toggle) toggle.addEventListener('change', () => setSpeech(toggle.checked && micIsOn()));
		// The dictionary arrives later (i18n is fetched); redraw the hint so no bare key shows.
		if (window.addEventListener) window.addEventListener('naota:i18n', () => showState(speaking));
	}

	// app.js calls this when the mic toggles. It goes through setSpeech so the voice layer and
	// the Quick settings switch always change together; there is no side door.
	window.NaotaTts = { set: setSpeech, isOn: () => speaking };

	if (document.readyState !== 'loading') wireUp();
	else document.addEventListener('DOMContentLoaded', wireUp);
})();
