/* audio-devices.js - the microphone and speaker a voice call uses, picked in Settings > Voice.

   Both pickers live in the voice card beside "Test mic" and "Test speaker". The choice is kept
   per browser in localStorage ("naota.mic", "naota.speaker"), since a device id is meaningless on
   another machine. Storage errors (private windows) are swallowed and the defaults stay.

   Microphone: getMic() asks for the saved device with `deviceId: { exact }`. If that device is
   unplugged or busy, the call falls back to the default mic rather than failing. The Live call,
   the Basic call, the wake-by-voice level check and the mic test all go through it, so the meter
   hears what the call hears. Browser speech recognition in the Basic call cannot pick a device.

   Speaker: applySpeaker() calls setSinkId on an <audio> element or an AudioContext that offers
   it. Browsers without HTMLMediaElement.setSinkId (Safari, iPhone) get no speaker picker. A new
   speaker reaches a running call right away through the "naota:audio-devices" event; a new mic
   is picked up the next time the call opens the mic.

   The pure helpers are exported for tests/js/test_audio_devices.js. */
((root) => {
	'use strict';

	const MIC_KEY = 'naota.mic';
	const SPEAKER_KEY = 'naota.speaker';
	const EVENT = 'naota:audio-devices';
	// Errors meaning "this device cannot be used right now", as opposed to a refused permission.
	const UNUSABLE_DEVICE_ERRORS = ['OverconstrainedError', 'NotFoundError', 'NotReadableError'];
	// Chrome on Windows lists these two extra ids for a real device; "System default" covers them.
	const CHROME_ALIAS_IDS = ['default', 'communications'];

	// Run `work`; if it throws, hand back `fallback` instead.
	const attempt = (work, fallback) => {
		try {
			return work();
		} catch (ignored) {
			return fallback;
		}
	};

	const loadChoice = (key) =>
		attempt(() => (root.localStorage ? String(root.localStorage.getItem(key) || '') : ''), '');

	const saveChoice = (key, deviceId) =>
		attempt(() => {
			const store = root.localStorage;
			if (!store) return;
			if (deviceId) store.setItem(key, String(deviceId));
			else store.removeItem(key);
		});

	// A copy of the call's audio options, pinned to `deviceId` when one is given.
	const constraintsFor = (base, deviceId) =>
		Object.assign({}, base || {}, deviceId ? { deviceId: { exact: deviceId } } : {});

	const isUnusableDevice = (err) => !!err && UNUSABLE_DEVICE_ERRORS.includes(err.name);

	// Open the call's microphone. `media` stands in for navigator.mediaDevices in tests.
	const openMic = (base, media) => {
		const mediaDevices = media || (root.navigator && root.navigator.mediaDevices);
		const openDefault = () => mediaDevices.getUserMedia({ audio: constraintsFor(base) });
		const savedId = loadChoice(MIC_KEY);
		if (!savedId) return openDefault();
		const retryOnDefault = (failure) => {
			if (isUnusableDevice(failure)) return openDefault();
			throw failure;
		};
		return mediaDevices
			.getUserMedia({ audio: constraintsFor(base, savedId) })
			.catch(retryOnDefault);
	};

	const speakerChoiceSupported = () => {
		const MediaElement = root.HTMLMediaElement;
		const proto = MediaElement && MediaElement.prototype;
		return !!proto && typeof proto.setSinkId === 'function';
	};

	// Route `target` (an <audio> element or AudioContext) to the saved speaker. The promise
	// resolves true when a chosen speaker is active and false on the default; it never rejects,
	// because a missing speaker just leaves sound on the default output.
	const routeToSpeaker = (target) => {
		if (!target || typeof target.setSinkId !== 'function') return Promise.resolve(false);
		const wanted = loadChoice(SPEAKER_KEY);
		const active = typeof target.sinkId === 'string' ? target.sinkId : '';
		if (wanted === active) return Promise.resolve(Boolean(wanted));
		const onDefault = () => false;
		// The wanted speaker failed: move back to the default output if we had left it.
		const restoreDefault = () =>
			active
				? attempt(() => Promise.resolve(target.setSinkId('')).then(onDefault, onDefault), false)
				: false;
		const switching = attempt(() => Promise.resolve(target.setSinkId(wanted)), null);
		if (!switching) return Promise.resolve(restoreDefault());
		return switching.then(() => Boolean(wanted), restoreDefault);
	};

	// Entries for one picker: "System default", then every device of `kind` by name (numbered
	// when the browser hides names). The saved device is marked selected only while present.
	const pickerOptions = (devices, kind, saved, defaultLabel, unnamedLabel) => {
		const entries = [{ value: '', label: defaultLabel }];
		const listed = new Set();
		for (const device of devices || []) {
			const id = device && device.kind === kind ? device.deviceId : '';
			if (!id || CHROME_ALIAS_IDS.includes(id) || listed.has(id)) continue;
			listed.add(id);
			entries.push({ value: id, label: device.label || unnamedLabel + ' ' + listed.size });
		}
		const savedPresent = !!saved && entries.some((entry) => entry.value === saved);
		const selectedValue = savedPresent ? saved : '';
		for (const entry of entries) entry.selected = entry.value === selectedValue;
		return entries;
	};

	// Until mic permission is granted, browsers list inputs without labels (or list none).
	const permissionMissing = (devices) =>
		!(devices || []).some((device) => device && device.kind === 'audioinput' && device.label);

	const exported = {
		MIC_KEY,
		SPEAKER_KEY,
		EVENT,
		micConstraints: constraintsFor,
		deviceGone: isUnusableDevice,
		getMic: openMic,
		canPickSpeaker: speakerChoiceSupported,
		applySpeaker: routeToSpeaker,
		options: pickerOptions,
		needsPermission: permissionMissing,
		mic: () => loadChoice(MIC_KEY),
		speaker: () => loadChoice(SPEAKER_KEY),
		// Swapped for the real picker refresh below when a page is present.
		refresh: () => Promise.resolve(),
	};
	if (typeof module === 'object' && module.exports) module.exports = exported;
	root.NaotaAudioDevices = exported;

	const page = root.document;
	if (!page || !page.getElementById) return;

	// ---- Settings > Voice: the two <select> pickers ----

	const translate = (key, params) => attempt(() => (root.t ? root.t(key, params) : key), key);

	const findPickers = () => ({
		mic: page.getElementById('vcMicSel'),
		speaker: page.getElementById('vcSpkSel'),
		hint: page.getElementById('vcDevHint'),
	});

	// Rebuild a <select> from `entries`, skipping the work when nothing changed.
	const renderPicker = (select, entries) => {
		const signature = JSON.stringify(entries);
		if (select._devSig === signature) return;
		select._devSig = signature;
		select.textContent = '';
		for (const entry of entries) {
			const option = page.createElement('option');
			option.value = entry.value;
			option.textContent = entry.label;
			option.selected = Boolean(entry.selected);
			select.appendChild(option);
		}
	};

	const entriesFor = (devices, kind, key, unnamedKey) =>
		pickerOptions(
			devices,
			kind,
			loadChoice(key),
			translate('settings.vc_dev_default'),
			translate(unnamedKey),
		);

	const refreshPickers = () => {
		const ui = findPickers();
		if (!ui.mic && !ui.speaker) return Promise.resolve();
		const mediaDevices = root.navigator && root.navigator.mediaDevices;
		if (!mediaDevices || typeof mediaDevices.enumerateDevices !== 'function') {
			if (ui.mic) ui.mic.hidden = true;
			if (ui.speaker) ui.speaker.hidden = true;
			return Promise.resolve();
		}
		const render = (devices) => {
			if (ui.mic)
				renderPicker(ui.mic, entriesFor(devices, 'audioinput', MIC_KEY, 'settings.vc_dev_mic'));
			if (ui.speaker) ui.speaker.hidden = !speakerChoiceSupported();
			if (ui.speaker && !ui.speaker.hidden)
				renderPicker(
					ui.speaker,
					entriesFor(devices, 'audiooutput', SPEAKER_KEY, 'settings.vc_dev_spk'),
				);
			if (ui.hint) ui.hint.hidden = !permissionMissing(devices);
		};
		return mediaDevices.enumerateDevices().then(render, () => {});
	};
	exported.refresh = refreshPickers;

	const broadcastChange = (kind) =>
		attempt(() => root.dispatchEvent(new root.CustomEvent(EVENT, { detail: { kind } })));

	// Save the choice and tell listeners whenever `select` changes (wired once per element).
	const listenTo = (select, key, kind) => {
		if (!select || select._devWired) return;
		select._devWired = true;
		select.addEventListener('change', () => {
			saveChoice(key, select.value);
			broadcastChange(kind);
		});
	};

	let watching = false;
	const start = () => {
		const ui = findPickers();
		listenTo(ui.mic, MIC_KEY, 'mic');
		listenTo(ui.speaker, SPEAKER_KEY, 'speaker');
		if (!watching) {
			watching = true;
			const mediaDevices = root.navigator && root.navigator.mediaDevices;
			if (mediaDevices && typeof mediaDevices.addEventListener === 'function')
				mediaDevices.addEventListener('devicechange', refreshPickers);
			// Option labels come from the i18n dictionary, which can load after this script.
			attempt(() => root.addEventListener('naota:i18n', refreshPickers));
		}
		refreshPickers();
	};

	if (page.readyState === 'loading') page.addEventListener('DOMContentLoaded', start);
	else start();
})(typeof window !== 'undefined' ? window : globalThis);
