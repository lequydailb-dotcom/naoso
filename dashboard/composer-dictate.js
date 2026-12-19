/* composer-dictate.js: the main chat's dictation mic ("speak, get text").

   Like Codex and ChatGPT the composer carries two voice buttons. The sound-wave button (#voiceBtn)
   remains the live voice chat; the mic (#dictBtn) only records. During a recording the button row
   becomes a bar: X throws the recording away, a meter shows the mic level, a timer counts, the
   square stops and leaves the text in the box for editing, and the send button stops and sends in a
   single press. Nothing is ever sent on its own.

   The speech work lives in dictate.js (Web Speech for live text, Groq Whisper on stop when the
   server has an upload ear). This file only draws the composer around it. fmtTime, levelOf,
   waveLevel and enterSendsFrom are pure so node tests can call them.

   History worth keeping in mind:

   - iPhone: the first recording worked, later ones did not (X and stop ignored, the timer kept
     going). Stop used to focus the text box, raising the keyboard; the next mic press made that
     still-focused box read-only, iOS lowered the keyboard yet kept focus and left the page shifted
     up, and on a shifted page iOS hit-tests a fixed layer away from where it paints it, so taps on
     X or stop hit the box (the "AutoFill" bubble). Now, on touch screens, the box gives up focus
     while recording and cannot regain it, stop no longer raises the keyboard, and mobile-chat.js
     moves the page back once the keyboard is down even if something keeps focus.

   - Enter while recording stops and sends at once, like the send button (owner: "bật mic ghi âm
     thành chữ thì ấn Enter phải gửi luôn, không cần ấn tắt"). Pressing the mic focuses the mic and
     the bar then hides it, so focus drops to the page and Enter arrives on <body>; the old check
     only looked at the text box. Enter now sends from the box, from the page or from the composer's
     buttons. X and stop reached with Tab keep their own meaning; other fields keep their Enter.

   - 2026-11-05: words appear when the recording ends, like a voice memo (owner: "no need to copy
     the text onto the screen as I speak; press it like a recorder, then the text comes out"). The
     box keeps what was typed before; the heard text waits in state.heard and is written once the
     run is idle (stop, send or the 5-minute limit). X still throws everything away.

   - A faded live bubble at the foot of the chat was tried on computers and later removed. Today a
     computer writes the words into the box while the owner speaks; when the recording ends the main
     brain rewrites the whole sentence in context (dictate.js polish, server/transcript_fix.py) and
     that sentence lands in the box, or is sent when Send or Enter ended the recording. A phone only
     gets the text at the end (Android resends the whole sentence on every result). Tablets count
     as computers here.

   - 2026-11-08: hiding the tab no longer stops the recording (dictate.js handles the background).

   - The wave always moves while a phone hears. A phone without an ear runs only the browser's
     recognizer and may refuse a second mic capture for the meter, which left the wave flat. Without
     an analyser the bars now follow the recognizer's own events (dictate.js onHeard): up while it
     hears sound or returns words, down when it reports silence. A wave that never moves therefore
     means the phone hears nothing. */
(function () {
	'use strict';

	// A voice note, not a meeting recorder: the recording ends itself after five minutes.
	var MAX_SECONDS = 300;
	// The recognizer counts as hearing for this long after its last result.
	var RESULT_GLOW_MS = 700;

	function fmtTime(seconds) {
		var whole = Math.max(0, Math.floor(Number(seconds) || 0));
		var rest = whole % 60;
		return Math.floor(whole / 60) + ':' + String(rest).padStart(2, '0');
	}

	// How loud one time-domain frame is (bytes centred on 128) on a 0..1 scale. Two square roots lift
	// quiet speech into a visible bar; the offset keeps room hiss at zero.
	function levelOf(frame) {
		var count = frame ? frame.length : 0;
		if (!count) return 0;
		var energy = 0;
		for (var i = 0; i < count; i++) {
			var sample = (frame[i] - 128) / 128;
			energy += sample * sample;
		}
		var level = Math.sqrt(Math.sqrt(energy / count)) * 1.6 - 0.12;
		return Math.min(1, Math.max(0, level));
	}

	// Does Enter on `target` during a recording mean "stop and send"? `ids` holds the composer's own
	// element ids ({ input, cancel, stop }) and `card` is the composer card. Only reads the DOM.
	function enterSendsFrom(el, ids, composer) {
		if (!el) return true;
		var id = el.id || '';
		if (id) {
			if (id === ids.input) return true;
			if (id === ids.cancel || id === ids.stop) return false;
		}
		var tag = String(el.tagName || '').toUpperCase();
		if (tag === 'BODY' || tag === 'HTML') return true;
		return !!(composer && composer.contains && composer.contains(el));
	}

	// One wave bar when no mic stream can be measured, driven by the recognizer's events. `voice`: it
	// reports sound right now; `since`: ms since its last result. The wobble is a fixed function of
	// time, so the same moment always gives the same bar.
	function waveLevel(soundNow, sinceResult, now) {
		var hearing = soundNow || (sinceResult >= 0 && sinceResult < RESULT_GLOW_MS);
		if (!hearing) return 0;
		var slow = Math.abs(Math.sin(now / 97));
		var fast = Math.abs(Math.sin(now / 41));
		return Math.min(1, 0.3 + slow * 0.45 + fast * 0.25);
	}

	var helpers = {
		fmtTime: fmtTime,
		levelOf: levelOf,
		waveLevel: waveLevel,
		enterSendsFrom: enterSendsFrom,
		MAX_SECONDS: MAX_SECONDS,
	};
	if (typeof module !== 'undefined' && module.exports) module.exports = helpers;
	if (typeof document === 'undefined') return;
	window.NaotaComposerDictate = helpers;

	var byId = (id) => document.getElementById(id);
	var translate = (key) => (window.t ? window.t(key) : key);
	var COMPOSER_IDS = { input: 'chatInput', cancel: 'dictCancel', stop: 'dictStop' };

	// A finger rather than a mouse: no Shift+Enter, and an on-screen keyboard that follows focus.
	function isTouch() {
		try {
			return !!(window.matchMedia && window.matchMedia('(pointer: coarse)').matches);
		} catch (err) {
			return false;
		}
	}

	// Take focus off the text box so iOS lowers the keyboard and the page settles before the bar is used.
	function releaseFocus(box) {
		if (!box || !isTouch() || document.activeElement !== box) return;
		try {
			box.blur();
		} catch (err) {}
	}

	var USER_AND_REPLY = '.msg-user:not(.msg-nhap-giong) .utext, .msg-naota > .bubble';

	// The latest messages of the main chat, given to the rewrite as context.
	function chatContext() {
		var engine = window.NaotaDictate;
		if (!engine || !engine.recentMessages) return [];
		return engine.recentMessages(byId('chatArea'), USER_AND_REPLY, 4);
	}

	// phase: "idle" | "listening" | "transcribing"
	var state = {
		session: null,
		phase: 'idle',
		base: '',
		heard: '',
		sendAfter: false,
		startedAt: 0,
		timer: null,
		audio: null,
		source: null,
		analyser: null,
		samples: null,
		frame: 0,
		levels: [],
		lastPush: 0,
		voice: false,
		resultAt: 0,
	};

	function flash(key) {
		try {
			if (window.NaotaNoteFlash) window.NaotaNoteFlash(translate(key));
		} catch (err) {}
	}

	function voiceChatActive() {
		var voiceButton = byId('voiceBtn');
		if (!voiceButton) return false;
		var classes = voiceButton.classList;
		return classes.contains('handsfree') || classes.contains('in-call');
	}

	function setBoxText(value) {
		var box = byId('chatInput');
		if (!box) return;
		box.value = value;
		// app.js resizes the box and reveals the send button on "input".
		box.dispatchEvent(new Event('input', { bubbles: true }));
		box.scrollTop = box.scrollHeight;
	}

	// Level meter

	function wakeAudio() {
		var AudioCtor = window.AudioContext || window.webkitAudioContext;
		if (!AudioCtor) return false;
		if (!state.audio) state.audio = new AudioCtor();
		// iOS also says "interrupted" after another app took the audio: anything but running needs resume.
		if (state.audio.state !== 'running' && state.audio.resume) state.audio.resume();
		return true;
	}

	function connectMeter(stream) {
		var analyser = state.audio.createAnalyser();
		analyser.fftSize = 512;
		state.source = state.audio.createMediaStreamSource(stream);
		state.analyser = analyser;
		state.samples = new Uint8Array(analyser.fftSize);
		state.source.connect(analyser);
	}

	function attachStream(stream) {
		detachMeter();
		try {
			if (stream && wakeAudio()) connectMeter(stream);
		} catch (err) {
			state.source = null;
			state.analyser = null;
		}
	}

	function detachMeter() {
		try {
			if (state.source) state.source.disconnect();
		} catch (err) {}
		state.source = null;
		state.analyser = null;
	}

	function pushLevel(now) {
		if (state.analyser) {
			state.analyser.getByteTimeDomainData(state.samples);
			state.levels.push(levelOf(state.samples));
		} else {
			// No mic stream (a phone on the browser's recognizer): its own events move the wave.
			var since = state.resultAt ? Date.now() - state.resultAt : -1;
			state.levels.push(waveLevel(state.voice, since, now));
		}
		state.lastPush = now;
	}

	var BAR_STEP = 5;

	function paintWave(canvas) {
		var ratio = window.devicePixelRatio || 1;
		var width = canvas.clientWidth;
		var height = canvas.clientHeight || 28;
		var pixelWidth = Math.round(width * ratio);
		var pixelHeight = Math.round(height * ratio);
		if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
			canvas.width = pixelWidth;
			canvas.height = pixelHeight;
		}
		var pen = canvas.getContext('2d');
		pen.setTransform(ratio, 0, 0, ratio, 0, 0);
		pen.clearRect(0, 0, width, height);
		pen.fillStyle = getComputedStyle(canvas).color;
		var slots = Math.floor(width / BAR_STEP);
		var levels = state.levels;
		if (levels.length > slots) levels.splice(0, levels.length - slots);
		var blank = slots - levels.length;
		for (var slot = 0; slot < slots; slot++) {
			var level = slot < blank ? 0 : levels[slot - blank];
			var barHeight = Math.max(2, level * (height - 2));
			pen.globalAlpha = level > 0 ? 1 : 0.45;
			pen.fillRect(slot * BAR_STEP + 1.5, (height - barHeight) / 2, 2, barHeight);
		}
		pen.globalAlpha = 1;
	}

	function animate(now) {
		state.frame = 0;
		if (state.phase !== 'listening') return;
		var canvas = byId('dictWave');
		if (canvas && canvas.clientWidth) {
			if (now - state.lastPush > 70) pushLevel(now);
			paintWave(canvas);
		}
		state.frame = requestAnimationFrame(animate);
	}

	// Timer

	function onTick() {
		var elapsed = (Date.now() - state.startedAt) / 1000;
		var clock = byId('dictTime');
		if (clock) clock.textContent = fmtTime(elapsed);
		var overTime = elapsed >= MAX_SECONDS;
		if (overTime && state.session && state.phase === 'listening') state.session.stop();
	}

	function startTimers() {
		state.startedAt = Date.now();
		onTick();
		state.timer = setInterval(onTick, 250);
		if (!state.frame) state.frame = requestAnimationFrame(animate);
	}

	function stopTimers() {
		if (state.timer) clearInterval(state.timer);
		state.timer = null;
		if (state.frame) cancelAnimationFrame(state.frame);
		state.frame = 0;
	}

	// Phases

	function showPhase(phase) {
		var active = phase !== 'idle';
		var transcribing = phase === 'transcribing';
		var composer = byId('hudVoice');
		if (composer) composer.classList.toggle('dictating', active);
		if (composer) composer.classList.toggle('dict-busy-on', transcribing);
		var spinner = byId('dictBusy');
		if (spinner) spinner.hidden = !transcribing;
		var stopButton = byId('dictStop');
		if (stopButton) stopButton.disabled = transcribing;
		var micButton = byId('dictBtn');
		if (micButton) micButton.setAttribute('aria-pressed', active ? 'true' : 'false');
		// The words fill in by themselves; anything typed now would be overwritten by the next result.
		var box = byId('chatInput');
		if (box) box.readOnly = active;
		if (phase !== 'listening') stopTimers();
		else if (!state.timer) startTimers();
		if (!active) detachMeter();
	}

	// Browser speech hears one language, so a Vietnamese sentence with English words comes out wrong;
	// only an ear (a model listening to the audio again) fixes it. The tip that says how to get one
	// is switched off: ordinary users never set Groq up, and a hint about an API key is just noise.
	var SHOW_EAR_TIP = false;
	var earTipDone = false;
	function maybeEarTip(engine, box) {
		if (!SHOW_EAR_TIP || earTipDone) return;
		if (!engine || !engine.ear || engine.ear() !== '') return;
		if (!box || box.value === state.base) return;
		earTipDone = true;
		flash('dict.no_ear');
	}

	function placeCaretAtEnd(box) {
		try {
			box.focus();
			var end = box.value.length;
			box.setSelectionRange(end, end);
		} catch (err) {}
	}

	function onFinished() {
		var box = byId('chatInput');
		var shouldSend = state.sendAfter;
		var engine = window.NaotaDictate;
		state.session = null;
		state.sendAfter = false;
		// The rewritten sentence (or the raw words when the rewrite failed) arrives now, in one piece.
		var words = state.heard;
		state.heard = '';
		if (words && engine) setBoxText(engine.joinText(state.base, words));
		maybeEarTip(engine, box);
		if (!box) return;
		box.readOnly = false;
		if (shouldSend && box.value.trim()) {
			var sendButton = byId('sendBtn');
			if (sendButton && !sendButton.disabled) {
				sendButton.click();
				return;
			}
		}
		// A phone leaves the keyboard down: it would hide the text and reopen the trap described above.
		// One tap on the box raises it when the owner wants to edit.
		if (!isTouch()) placeCaretAtEnd(box);
	}

	function errorKey(engine, code) {
		// Safari on an iPhone has no padlock in the address bar, so point at its real mic switch.
		var ios = !!(engine.isIOS && engine.isIOS());
		switch (code) {
			case 'denied':
				return ios ? 'dict.denied_ios' : 'dict.denied';
			case 'service':
				return ios ? 'dict.service_ios' : 'dict.service';
			case 'unsupported':
				return 'dict.unsupported';
			case 'nothing':
				return engine.nothingKey ? engine.nothingKey() : 'dict.nothing';
			default:
				return 'dict.failed';
		}
	}

	function openChatSession() {
		var chatApi = window.NaotaChatApi;
		return chatApi && chatApi.sid ? chatApi.sid() : '';
	}

	function startRecording() {
		var engine = window.NaotaDictate;
		if (!engine) {
			flash('dict.unsupported');
			return;
		}
		if (state.phase !== 'idle') return;
		if (voiceChatActive()) {
			flash('dict.in_call');
			return;
		}
		var box = byId('chatInput');
		releaseFocus(box);
		Object.assign(state, {
			base: box ? box.value : '',
			heard: '',
			sendAfter: false,
			levels: [],
			voice: false,
			resultAt: 0,
		});
		var writesLive = !(engine.isPhoneUA && engine.isPhoneUA());
		state.session = engine.create({
			// A computer shows the words in the box as they come; onFinished writes the final text.
			onText: (text, final) => {
				if (state.phase === 'idle') return;
				state.heard = String(text || '');
				var showNow = writesLive && !final && state.phase === 'listening';
				if (showNow) setBoxText(engine.joinText(state.base, state.heard));
			},
			context: chatContext,
			onHeard: (kind) => {
				if (kind === 'result') state.resultAt = Date.now();
				else state.voice = kind === 'sound';
			},
			// The open chat: a partner's chat, or one pinned to a model, is transcribed by that vendor.
			session: openChatSession,
			onState: (phase) => {
				var previous = state.phase;
				state.phase = phase;
				showPhase(phase);
				if (phase === 'idle' && previous !== 'idle') onFinished();
			},
			onError: (code) => flash(errorKey(engine, code)),
			onStream: attachStream,
		});
		// iOS runs an AudioContext only when it is created inside the press. The mic stream arrives a
		// moment later, outside it, and a context made then stays suspended (a flat meter), so create
		// or wake it here.
		try {
			wakeAudio();
		} catch (err) {}
		// Show the bar immediately; the mic and the ear respond a moment later.
		state.phase = 'listening';
		showPhase('listening');
		state.session.start();
	}

	function stopRecording() {
		if (state.session && state.phase === 'listening') state.session.stop();
	}

	function stopAndSend() {
		if (!state.session) return;
		state.sendAfter = true;
		if (state.phase === 'listening') state.session.stop();
	}

	function discardRecording() {
		if (!state.session) return;
		var original = state.base;
		state.sendAfter = false;
		state.heard = '';
		setBoxText(original);
		state.session.cancel();
		setBoxText(original);
	}

	function swallow(event) {
		event.preventDefault();
		event.stopPropagation();
	}

	function bindComposer() {
		var card = byId('hudVoice');
		var micButton = byId('dictBtn');
		if (!card || !micButton) return;
		micButton.addEventListener('click', () => {
			if (state.phase === 'idle') startRecording();
			else stopRecording();
		});
		// While recording the box only displays words; on a phone a tap must not refocus it (keyboard,
		// AutoFill).
		var box = byId('chatInput');
		if (box) {
			box.addEventListener('focus', () => {
				if (state.phase !== 'idle') releaseFocus(box);
			});
		}
		var cancelButton = byId('dictCancel');
		if (cancelButton) cancelButton.addEventListener('click', discardRecording);
		var stopButton = byId('dictStop');
		if (stopButton) stopButton.addEventListener('click', stopRecording);
		// Send during a recording: stop, wait for the final text, then send it. Caught on the card in
		// the capture phase so app.js's own send handler never sees a half-heard sentence.
		card.addEventListener(
			'click',
			(event) => {
				if (state.phase === 'idle') return;
				var target = event.target;
				var hit = target && target.closest ? target.closest('#sendBtn') : null;
				if (!hit) return;
				swallow(event);
				stopAndSend();
			},
			true,
		);
		// Enter stops and sends at once. Esc throws the recording away (and, unlike usual, does not stop
		// a running answer).
		window.addEventListener(
			'keydown',
			(event) => {
				if (state.phase === 'idle') return;
				if (event.key === 'Escape') {
					swallow(event);
					discardRecording();
					return;
				}
				// Enter obeys the chat's own rule (NaotaActs.enterSends): on a phone it stays a new line.
				var acts = window.NaotaActs;
				var sends = acts ? acts.enterSends(event, false) : event.key === 'Enter' && !event.shiftKey;
				// Not only from the text box: focus usually rests on the page (see the notes above).
				if (sends && enterSendsFrom(event.target, COMPOSER_IDS, card)) {
					swallow(event);
					stopAndSend();
				}
			},
			true,
		);
		// Switching tab or app no longer ends the recording (owner: Alt Tab cut it off). It goes on in
		// the background and dictate.js recovers whatever the browser dropped once the page returns.
		// Only the meter needs a nudge here: iOS suspends its AudioContext while the page is away.
		document.addEventListener('visibilitychange', () => {
			if (document.hidden || state.phase !== 'listening' || !state.audio) return;
			try {
				if (state.audio.state !== 'running' && state.audio.resume) state.audio.resume();
			} catch (err) {}
		});
	}

	if (document.readyState === 'loading')
		document.addEventListener('DOMContentLoaded', bindComposer);
	else bindComposer();
})();
