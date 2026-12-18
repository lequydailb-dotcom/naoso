// NAOTA voice: the ear (Web Speech + optional server transcription) and the mouth (Edge TTS
// through /tts, browser speech as a fallback) of the dashboard.

class NaotaVoice {
	// Mic errors that a retry can never fix. Retrying only reproduces them, and when the caller
	// reports through alert() that turns into a loop that locks the whole page:
	//   not-allowed          permission refused, or the page is not a secure context
	//   service-not-allowed  the browser blocks its speech service
	//   audio-capture        no microphone at all (common on remote-desktop sessions)
	static FATAL_MIC_ERRORS = ['not-allowed', 'service-not-allowed', 'audio-capture'];
	// Ceiling for ONE utterance: after this many ms of talk with no pause, commit anyway instead
	// of waiting for silence (see onresult). People giving an order pause well before it, so it
	// only cuts what deserves cutting: an unbroken stream of TV or of someone else in the room.
	static TRAN_LUOT_MS = 30000;
	// How long start()/stop() may go without onstart, onend or onerror before the recognizer is
	// treated as wedged. Chrome sometimes stops answering after many open/close cycles, which is
	// exactly what the wait-for-name loop of a long live call does (after ~5 minutes it hears
	// nothing, and calling again does not help). The flags then stayed set for good: no more
	// listening, and every new call said "mic not closed yet" until a reload. See
	// _rebuildWedgedRecognizer.
	static WEDGE_MS = 5000;

	// ---- Voice barge-in: the volume DIP trick ----
	// A mic level meter cannot tell a human voice from the LOUDSPEAKER echoing back, so a fixed
	// threshold was always wrong one way or the other: low and Naota heard itself and fell
	// silent, high and nothing the user said would stop it. Instead of guessing, TEST: when
	// someone might be talking, drop the speaker volume for a moment and measure again. Echo
	// follows the volume down by an order of magnitude; a person does not. Comparing the level
	// during the dip with the level before it settles it, with no manual calibration and no
	// wait for recognized words (Web Speech needs 0.5 to 1.5 s for its first word, longer than a
	// short "stop", which is why the old version could never be interrupted).
	static BARGE_SAN = 0.045; // absolute floor of the suspicion threshold (0..1)
	static NHA_GAIN = 0.12; // the dip: 12% volume
	static NHA_TICKS = 4; // probe for 4 ticks of 100 ms
	static NHA_MIN_HIT = 2; // 2 loud ticks during the dip = a real person
	static DIP_KEEP_RATIO = 0.45; // keeping over 45% of the pre-dip level is not echo
	static DIP_QUIET_FLOOR = 0.02; // below this the room is quiet, nothing to catch

	// How many seconds a chunk may stand still before it counts as STALLED (see _canhTreo).
	static TREO_CHUA_PHAT = 12; // no sound yet: be generous with slow networks
	static TREO_DANG_PHAT = 6; // was playing and froze: the stream broke, cut sooner

	// Were the samples taken during a dip a HUMAN voice? Pure, no DOM, so node can test it:
	// speaker echo shrinks with the volume, a voice keeps its level.
	static laNguoiThat(preLevel, samples) {
		const bar = Math.max((preLevel || 0) * NaotaVoice.DIP_KEEP_RATIO, NaotaVoice.DIP_QUIET_FLOOR);
		const loud = (samples || []).filter((level) => level > bar).length;
		return loud >= NaotaVoice.NHA_MIN_HIT;
	}

	constructor(opts = {}) {
		const noop = () => {};
		this.lang = opts.lang || 'vi-VN';
		this.inputOnly = !!opts.inputOnly;
		// Multilingual listening ("auto"): nothing is pinned. this.lang still holds the latest
		// concrete code for SPEAKING; only listening drops the pin (see setRecognitionLang).
		this.langAuto = false;
		this.onTranscript = opts.onTranscript || noop;
		this.onInterim = opts.onInterim || noop;
		this.onStart = opts.onStart || noop;
		this.onEnd = opts.onEnd || noop;
		this.onError = opts.onError || noop;
		this.onTranscribing = opts.onTranscribing || noop;
		this.preserveTranscript = !!opts.preserveTranscript;
		this.onTranscriptSuggestion = opts.onTranscriptSuggestion || noop;
		this.onPlaybackError = opts.onPlaybackError || noop;
		this._transcriptEpoch = 0;
		this._pendingTranscripts = 0;
		this._pendingEarCommits = 0; // commitWithEar calls still waiting for the ear
		this._uploadAborts = new Set();
		this._sttDelivery = Promise.resolve();
		this._micGeneration = 0;
		this._speechGeneration = 0;
		this._frozenText = '';
		this._captureEndWaiters = new Set();

		this.recognition = null;
		this.synth = window.speechSynthesis;
		this.isListening = false;
		// Every page load starts with reading aloud OFF and does not remember the last choice: a
		// page that starts talking on its own is a surprise nobody wants. Only switching the MIC
		// on turns reading on, and only for this page session (quick-settings.js calls
		// window.NaotaTts.set along with the mic).
		this.ttsEnabled = false;
		this.vietnameseVoice = null;

		// Edge TTS on the server; null means use the browser voice.
		this.ttsBackend = opts.ttsBackend || '/tts';
		// UI labels: Hoai My (female) | Nam Minh (male) | 5 multilingual voices (Ava, Emma, Andrew,
		// Brian, William).
		this.ttsVoice = opts.ttsVoice || 'en-US-EmmaMultilingualNeural';
		this.ttsRate = opts.ttsRate || '+5%';
		this.currentAudio = null;
		this.ttsQueue = [];
		this.speechQueue = []; // texts read back to back (progress lines + the answer)
		this.isPlaying = false;
		this._resumeAfterTTS = false; // mic was open when speech began: reopen it afterwards
		this._reopenTimer = null;

		// ---- Voice V1 (voice-call-spec appendix A1): hooks for the voice-turn.js director ----
		// This file only owns the EAR and the MOUTH. The rules ("how long to wait before sending,
		// may the user interrupt") live in the director, which app.js wires in here. Unwired, the
		// old behaviour stays: fixed silenceMs, and a barge-in stops speech at once.
		this.endpointDelay = opts.endpointDelay || null; // (text) -> ms of silence before sending
		this.managedEndpoint = false; // adaptive controller owns commit; capture end is only rollover
		this.onBargeStart = opts.onBargeStart || null; // SUSPECTED interruption (old path: pause, wait for words)
		this.onBargeConfirm = opts.onBargeConfirm || null; // CONFIRMED a real person (after the dip): stop
		this.onSpeakStart = opts.onSpeakStart || null; // sound starts
		this.onSpeakEnd = opts.onSpeakEnd || null; // queue drained or stopped
		this.onSlow = opts.onSlow || null; // (bool) a TTS chunk takes too long to arrive
		this.bargeEnabled = true; // the "interrupt by voice" switch
		this.handsFree = false; // app.js sets it during a voice conversation
		// Two 100 ms ticks are enough to SUSPECT, because suspicion only leads to a 400 ms dip and
		// no longer to a full stop. A cough or a cup set down dies during the dip and cannot cut
		// a sentence, while a short "stop" still lands inside the probe window. The old version
		// needed 5 ticks because crossing the line meant going silent right away.
		this.bargeMinTicks = 2;
		// The room's echo level, LEARNED sentence by sentence and remembered across page loads.
		// Capped at 0.3 so a junk value in localStorage cannot kill barge-in for good.
		this._echoFloor = Math.min(0.3, parseFloat(localStorage.getItem('naota.nenVong')) || 0);
		this._dangNha = false; // a probing dip is running
		this._dipTimer = null;
		this._paused = false; // PAUSED because an interruption is suspected
		this._finishedChunks = []; // chunks fully played in this reading
		// ---- Voice V3: count the WORDS already spoken so the bubble reveals text with the voice ----
		// Unlike _finishedChunks (reset per reading) this only resets when app.js opens a new chat
		// turn, so a model slower than the speaker (queue empties, then refills) keeps counting.
		// Progress lines and background notices read with opts.uncounted do not count, since they
		// are not part of the answer.
		this._wordsDone = 0;
		this._countThis = true;
		this._uncounted = [];

		// ---- Voice V2: transcription on the server (voice-call-spec appendix A4) ----
		// Web Speech still gives the live words and the end of the sentence; meanwhile a
		// MediaRecorder captures the audio, and at the end of the sentence the file goes to /stt
		// and the server's text REPLACES Chrome's. If the server fails, Chrome's text stays.
		// onTranscript is wrapped here so the recognizer's onend needs to know nothing about it.
		this.sttUpload = false; // app.js sets it when stt_provider = groq
		this.sttUrl = '/stt';
		this.sttSession = null; // app.js: () => id of the open chat, so its model's ear hears
		this._rec = null;
		this._recordingParts = [];
		const deliver = this.onTranscript;
		this.onTranscript = (text) => {
			// Decide on the raw utterance before any optional upload, send or persistence.
			if (!opts.acceptTranscript || opts.acceptTranscript(text)) {
				this._quaStt(text, deliver);
				return;
			}
			// Web Speech often mishears the wake name, so the attention gate can block by mistake.
			// With an ear available, let it listen again and judge the committed text instead, but
			// only for openings that LOOK like the name, so room TV is still dropped before upload.
			if (this.sttUpload && opts.wakeCandidate && opts.wakeCandidate(text)) {
				this._quaStt(text, (heard) => {
					if (opts.acceptTranscript(heard)) deliver(heard);
				});
				return;
			}
			this._stopRecorder().catch(() => {});
		};

		// Audio analysis for the glow that follows the sound.
		this.audioCtx = null;
		this.outAnalyser = null; // what Naota says (TTS)
		this.inAnalyser = null; // the mic (while listening)
		this.micStream = null;
		this._spectrum = new Uint8Array(64);

		this._buildRecognizer();
		if (!opts.inputOnly) this._pickBrowserVoice();
	}

	_ensureCtx() {
		if (!this.audioCtx) {
			const Ctx = window.AudioContext || window.webkitAudioContext;
			this.audioCtx = new Ctx();
			NaotaVoice.toSpeaker(this.audioCtx); // read-aloud is routed through this context when it runs
		}
		if (this.audioCtx.state === 'suspended') this.audioCtx.resume();
		return this.audioCtx;
	}

	async _startMicMeter() {
		if (this.inputOnly) return; // wake-only recognition needs no second capture or TTS graph
		const generation = this._micGeneration;
		try {
			const ctx = this._ensureCtx();
			if (!this.micStream) {
				// Echo cancelling and noise suppression keep the mic from hearing the TTS voice (no
				// self-trigger, no doubled speech). The mic comes from Settings > Voice
				// (audio-devices.js), or the default one when that is gone.
				const constraints = {
					echoCancellation: true,
					noiseSuppression: true,
					autoGainControl: true,
				};
				const devices = window.NaotaAudioDevices;
				const stream = await (devices
					? devices.getMic(constraints)
					: navigator.mediaDevices.getUserMedia({ audio: constraints }));
				// The await can be long (the permission prompt waits for a click). Meanwhile a PHONE
				// may already be LISTENING again; taking this stream would make both capture paths
				// fight over the mic and mute recognition, the exact bug _nhaMicStream prevents.
				// Give it back at once; the next reading asks again.
				const stale = generation !== this._micGeneration;
				if (stale || (this._laDiDong() && (this.isListening || this._starting))) {
					NaotaVoice._stopTracks(stream);
					return;
				}
				this.micStream = stream;
			}
			if (this.inAnalyser) {
				this._startRecorder();
				return;
			}
			const source = ctx.createMediaStreamSource(this.micStream);
			const meter = ctx.createAnalyser();
			meter.fftSize = 128;
			source.connect(meter);
			this._micNode = source;
			this.inAnalyser = meter;
		} catch (e) {
			// the meter is optional
		}
		this._startRecorder(); // Voice V2: with a mic stream, record for the server ear (if on)
	}

	static _stopTracks(stream) {
		try {
			for (const track of stream.getTracks ? stream.getTracks() : []) {
				try {
					track.stop();
				} catch (e) {}
			}
		} catch (e) {}
	}

	// ---- Voice V2: record next to Web Speech, send to the server at the end of a sentence ----
	_startRecorder() {
		const capturing = this.isListening || this._starting;
		if (!this.sttUpload || !this.micStream || !capturing) return;
		if (this._rec && this._rec.state === 'recording') return;
		if (typeof MediaRecorder === 'undefined') return;
		try {
			const opus = 'audio/webm;codecs=opus';
			const canOpus = MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(opus);
			const recorder = new MediaRecorder(this.micStream, canOpus ? { mimeType: opus } : {});
			const parts = [];
			this._recordingParts = parts;
			// stop() hands over the LAST part before onstop; it still belongs to this recorder even
			// when a new turn has started.
			recorder.ondataavailable = (e) => {
				if (e.data && e.data.size) parts.push(e.data);
			};
			this._recComplete = !this._recognizerOpened;
			recorder.start(250);
			this._rec = recorder;
		} catch (e) {
			this._rec = null;
		}
	}

	// Stop recording and resolve with a Blob (null when nothing was captured).
	_stopRecorder() {
		const recorder = this._rec;
		this._rec = null;
		if (!recorder || recorder.state === 'inactive') return Promise.resolve(null);
		const parts = this._recordingParts;
		this._recordingParts = [];
		return new Promise((resolve) => {
			recorder.onstop = () => {
				const type = recorder.mimeType || 'audio/webm';
				resolve(parts.length ? new Blob(parts, { type }) : null);
			};
			try {
				recorder.stop();
			} catch (e) {
				resolve(null);
			}
		});
	}

	_quaStt(text, cb) {
		// Freeze the settings at commit time; a later turn's settings must not leak in after an await.
		const epoch = this._transcriptEpoch;
		const upload = this.sttUpload;
		const whole = this._recComplete;
		const lang = this.langAuto ? 'auto' : this.lang;
		const url = this.sttUrl;
		this._pendingTranscripts++;
		this.onTranscribing(true);
		const heard = this._stopRecorder().then((blob) =>
			// Whether the recording covers the whole sentence is proven by when it started, not by
			// counting words.
			epoch === this._transcriptEpoch && upload && whole
				? this._askEar(blob, text, lang, url)
				: text,
		);
		const handOver = async () => {
			const finalText = await heard;
			if (epoch !== this._transcriptEpoch) return;
			// The dashboard already shows this utterance. A second recognizer may suggest another
			// reading, but it cannot silently change the words the user committed.
			if (this.preserveTranscript && finalText !== text) this.onTranscriptSuggestion(finalText);
			cb(this.preserveTranscript ? text : finalText);
		};
		const delivery = this._sttDelivery
			.catch(() => {})
			.then(handOver)
			.finally(() => {
				if (epoch !== this._transcriptEpoch) return;
				this._pendingTranscripts--;
				this.onTranscribing(this.isTranscribing);
			});
		this._sttDelivery = delivery;
		return delivery;
	}

	// Send one sentence's recording to the ear (POST /stt) and resolve with the committed text.
	// Errors, more than 8 seconds or a too-short recording fall back to the draft. Shared by the
	// normal commit (_quaStt) and commitWithEar.
	async _askEar(blob, text, lang, url) {
		if (!blob || blob.size < 2000) return text;
		const abort = new AbortController();
		this._uploadAborts.add(abort);
		const timer = setTimeout(() => abort.abort(), 8000);
		try {
			const form = new FormData();
			const type = blob.type;
			const ext = type.includes('mp4') ? 'm4a' : type.includes('ogg') ? 'ogg' : 'webm';
			form.append('file', blob, 'voice.' + ext);
			form.append('lang', lang);
			// The Web Speech draft goes along: the server compares, and when the ear INVENTS a
			// closing line (audio missing words) it answers ok=false and the draft is kept
			// (stt.khop_ban_nhap).
			form.append('draft', text);
			let session = '';
			try {
				if (typeof this.sttSession === 'function') session = String(this.sttSession() || '');
			} catch (e) {
				session = '';
			}
			if (session) form.append('session', session);
			const reply = await fetch(url || this.sttUrl, {
				method: 'POST',
				body: form,
				signal: abort.signal,
			});
			const data = await reply.json();
			const said = data ? String(data.text || '').trim() : '';
			return reply.ok && data && data.ok && said ? String(data.text).trim() : text;
		} catch (e) {
			return text;
		} finally {
			clearTimeout(timer);
			this._uploadAborts.delete(abort);
		}
	}

	// Natural mode (voice-adaptive-ui.js) decides the end of a sentence itself and then CANCELS
	// recognition. That used to cancel the recording too, so the sentence never reached the ear.
	// Here the recording is taken out BEFORE cancelling and handed to the ear; the result is a
	// Promise of the committed text, or of the draft when there is no ear.
	commitWithEar(text) {
		const upload = this.sttUpload;
		const whole = this._recComplete;
		const lang = this.langAuto ? 'auto' : this.lang;
		const url = this.sttUrl;
		const recording = this._stopRecorder();
		this.cancelListening();
		const draft = () => text;
		if (!upload || !whole) return recording.then(draft, draft);
		this._pendingEarCommits++;
		this.onTranscribing(true);
		return recording
			.then((blob) => this._askEar(blob, text, lang, url), draft)
			.finally(() => {
				this._pendingEarCommits--;
				this.onTranscribing(this.isTranscribing);
			});
	}

	get isTranscribing() {
		return this._pendingTranscripts > 0 || this._pendingEarCommits > 0;
	}

	_meanLevel(analyser, scale) {
		analyser.getByteFrequencyData(this._spectrum);
		const total = this._spectrum.reduce((sum, bin) => sum + bin, 0);
		return Math.min(1, total / this._spectrum.length / scale);
	}

	getInputLevel() {
		return this.inAnalyser && this.isListening ? this._meanLevel(this.inAnalyser, 200) : 0;
	}

	getOutputLevel() {
		return this.outAnalyser ? this._meanLevel(this.outAnalyser, 180) : 0;
	}

	getLevel() {
		return Math.max(this.getInputLevel(), this.getOutputLevel());
	}

	_buildRecognizer() {
		const Recognizer = window.SpeechRecognition || window.webkitSpeechRecognition;
		if (!Recognizer) {
			console.warn('This browser does not support SpeechRecognition. Use Chrome or Edge.');
			return;
		}
		const rec = new Recognizer();
		this.recognition = rec;
		// Web Speech takes one language per session. When the server ear detects the language,
		// Vietnamese is the browser's fallback; an empty lang could silently pick another locale.
		rec.lang = this.lang;
		rec.continuous = true; // keep listening, do not stop mid-sentence
		// iPhone/iPad: WebKit cannot listen continuously. With continuous=true it enters a
		// "recording" session that never ends a sentence, and onend restarting it only stretches
		// it, so switching the mic on turned into a voice recorder. On iOS each utterance is one
		// session: speak -> send -> the hands-free loop in app.js reopens after Naota reads.
		if (this._laIOS()) rec.continuous = false;
		rec.interimResults = true;
		rec.maxAlternatives = 1;

		this.accumulatedTranscript = '';
		this._committed = ''; // words heard in earlier sessions of the SAME utterance
		this._duoiTam = ''; // the interim (not final) tail of the last onresult
		this._batDauLuot = 0; // ms of this utterance's first word (TRAN_LUOT_MS ceiling)
		this.userStopped = false; // did the user stop on purpose?
		this.silenceMs = 1500; // silence before sending on its own
		this._silenceTimer = null;
		this._starting = false; // start() called, onstart not yet
		this._stopPending = false; // a stop arrived while the session was opening
		this._deadMicError = ''; // a mic error that retrying cannot fix (FATAL_MIC_ERRORS)

		rec.onstart = () => this._onRecognizerStart();
		rec.onresult = (event) => this._onRecognizerResult(event);
		rec.onerror = (event) => this._onRecognizerError(event);
		rec.onend = () => this._onRecognizerEnd();
	}

	_onRecognizerStart() {
		this._starting = false;
		this.isListening = true;
		this.userStopped = false;
		this.accumulatedTranscript = '';
		this._duoiTam = '';
		// A stop that arrived BEFORE the session opened (Space pressed and released very fast,
		// mic button hit twice): isListening was still false, so stopListening() could stop
		// nothing, the mic stayed OPEN for good and onend kept restarting it. The user thought it
		// was off while Naota still listened, and room music or TV was transcribed and SENT as
		// their message. The debt is paid here: close the session the moment it opens, keep no
		// words, send nothing.
		if (this._stopPending) {
			this._stopPending = false;
			this.userStopped = true; // no auto-restart in onend
			try {
				this.recognition.abort();
			} catch (e) {}
			return;
		}
		this.onStart();
	}

	_onRecognizerResult(event) {
		// While TTS plays, DROP every result: it is the mic hearing Naota's own voice
		// (SpeechRecognition captures on its own, WITHOUT the echo cancelling of the level meter
		// stream), not the user. Unblocked, Naota's voice was typed into the chat and sent.
		const hearingSelf = this.isSpeaking() && !this._awaitingFirstAudio;
		if (hearingSelf || this._discardRecognition || (this._stopping && this._frozenText)) return;
		// REBUILD from ALL of event.results each time, never accumulate across events. The old
		// `accumulated += final` from resultIndex on was fine on desktop Chrome, which delivers one
		// piece at a time, but on Android resultIndex often stays at 0 and every "final" holds the
		// WHOLE sentence so far, so accumulating copied it again on every event ("Ok" + "Ok co" +
		// "Ok co ve" ...): a page-long message. results is a full snapshot of the session, so
		// reading it from 0 is always right; what earlier sessions heard (Chrome closed, we
		// reopened) is kept in _committed.
		// Pieces are joined with ghepManh, not `+=`: Android delivers several pieces in one event
		// and a later piece is usually a LONGER version of the previous one (same sentence, more
		// words), not the next part. Plain concatenation repeated the sentence for every piece.
		// ghepManh REPLACES when the new piece covers what is there and appends only real new text.
		let finalPart = '';
		let livePart = '';
		for (const result of Array.from(event.results)) {
			const words = (result[0] || {}).transcript || '';
			if (result.isFinal) finalPart = NaotaVoice.ghepManh(finalPart, words);
			else livePart = NaotaVoice.ghepManh(livePart, words);
		}
		this.accumulatedTranscript = this._ghepChuyenBien(finalPart.trim());
		// Remember the INTERIM tail of the last event. WebKit on iOS often delivers only interim
		// words and ends the session without ever marking a final (especially after many
		// open/close cycles), so an onend that looked only at accumulatedTranscript lost a
		// sentence that was already on screen: pale orange words that vanished instead of reaching
		// the chat. Desktop Chrome marks final before onend, so this tail is empty there.
		this._duoiTam = livePart.trim();
		// Show the user everything so far plus what is being heard right now.
		const display = NaotaVoice.ghepDuoiTam(this.accumulatedTranscript, livePart);
		if (!display) return;
		this.onInterim(display);
		clearTimeout(this._silenceTimer);
		if (!this._batDauLuot) this._batDauLuot = Date.now();
		if (this.managedEndpoint) {
			const overdue = Date.now() - this._batDauLuot >= NaotaVoice.TRAN_LUOT_MS;
			if (overdue && !this.userStopped) {
				this._batDauLuot = Date.now();
				try {
					this.recognition.stop();
				} catch (e) {
					this.onError('rollover-failed');
				}
			}
			return;
		}
		// CEILING FOR ONE UTTERANCE. The silence timer is re-armed on EVERY interim piece, so TV
		// or two people chatting in the room keep it from ever firing: words pile into one giant
		// turn and Naota looks deaf the whole time (a page-long turn mixed with TV, the real
		// question only at the end). Past the ceiling, commit NOW instead of re-arming: each
		// 30-second piece then goes through the noise gate of the voice brain and is dropped
		// unless it speaks to Naota, and a real question is answered within half a minute.
		if (Date.now() - this._batDauLuot >= NaotaVoice.TRAN_LUOT_MS) return this.stopListening();
		// Re-arm the silence timer: more talk postpones, enough silence sends. With a director
		// the delay depends on the sentence (ending on a conjunction waits longer).
		let wait = this.silenceMs;
		try {
			if (this.endpointDelay) wait = this.endpointDelay(display) || wait;
		} catch (e) {}
		this._silenceTimer = setTimeout(() => this.stopListening(), wait);
	}

	_onRecognizerError(event) {
		this._starting = false;
		// 'no-speech' and 'aborted' are not real errors: the session restarts on its own.
		if (event.error === 'no-speech' || event.error === 'aborted') return;
		this.isListening = false;
		// These three NEVER fix themselves on retry: permission refused, speech service blocked,
		// or no mic. Without settling it here the loop could not be escaped, and it happened for
		// real: onend saw userStopped still false and reopened; the new session failed with
		// 'not-allowed'; app.js alerted again. alert() BLOCKS, so after OK the next round fired
		// at once and the page could not be clicked any more. Setting userStopped closes the
		// restart branch in onend instead of merely remembering the error.
		if (NaotaVoice.FATAL_MIC_ERRORS.includes(event.error)) {
			this._deadMicError = event.error;
			this.userStopped = true;
		}
		this.onError(event.error);
	}

	_onRecognizerEnd() {
		this._starting = false;
		this._stopping = false;
		// Not stopped by the user: restart to keep the session alive while they pause to think.
		// Not on iOS, where the end of a session is the end of one sentence: send it (see
		// continuous above).
		const keepAlive = !this.userStopped && !this._deadMicError;
		if (keepAlive && (!this._laIOS() || this.managedEndpoint)) {
			try {
				// A new session starts event.results from empty. Fold what was heard into _committed
				// first (the uncommitted tail too), or onstart wipes it and the first half of the
				// sentence disappears.
				const heard = this.accumulatedTranscript || this._committed;
				this._committed = NaotaVoice.ghepDuoiTam(heard, this._duoiTam);
				this._duoiTam = '';
				this._chuyenLuc = Date.now();
				this._starting = true;
				this.recognition.start();
				return;
			} catch (e) {
				this._starting = false;
				if (this.managedEndpoint) {
					this.isListening = false;
					this.onError('restart-failed');
					this.onEnd();
					return;
				}
			}
		}
		this.isListening = false;
		this._recognizerOpened = false;
		this._releaseCaptureWaiters();
		clearTimeout(this._silenceTimer);
		// Send everything gathered now that the user stopped. An interim tail never marked final
		// is added (iOS never marks it; Chrome rarely misses one) with the same de-duplicating
		// join as _committed, so a final that already covers the tail is not added twice.
		const finalText = NaotaVoice.ghepDuoiTam(
			this.accumulatedTranscript || this._committed,
			this._duoiTam,
		);
		this._frozenText = '';
		this._committed = '';
		this._duoiTam = '';
		this._batDauLuot = 0; // this utterance is closed: the ceiling restarts with the next one
		if (finalText) this.onTranscript(finalText);
		else this._stopRecorder().catch(() => {});
		this.onEnd();
	}

	_releaseCaptureWaiters() {
		for (const finish of this._captureEndWaiters) finish(true);
	}

	// Join what earlier sessions committed with this session's final text. Android sometimes
	// delivers a final that is a LONGER version of the previous final (same sentence, more
	// words), so a new sentence that starts with the old one replaces it instead of being
	// appended: that is how "Ok co ve" does not become "Ok Ok co ve".
	_ghepChuyenBien(finalNay) {
		const before = (this._committed || '').trim();
		const now = (finalNay || '').trim();
		if (!now || before.endsWith(now)) return before;
		if (!before || now.startsWith(before)) return now;
		// the new session may deliver a CORRECTED version of what was committed
		const corrected = NaotaVoice.ghepSua(before, now);
		return corrected !== null ? corrected : `${before} ${now}`.trim();
	}

	// Compare without case and without trailing punctuation.
	static _plain(text) {
		return text
			.toLowerCase()
			.replace(/[.,!?;:…]+$/, '')
			.trim();
	}

	// Add ONE piece of event.results to the text being built within ONE onresult event. Pure so
	// node can test it. Three moves, ignoring case and trailing punctuation:
	//   - the piece starts with all of the current text: it is a longer version, REPLACE (an
	//     exact match included);
	//   - a multi-word piece already sits at the end of the text: already copied, SKIP;
	//   - anything else is genuinely new: append.
	// A one-word piece that repeats the end is still appended, since people do repeat words.
	static ghepManh(daCo, manh) {
		const have = String(daCo || '').trim();
		const piece = String(manh || '').trim();
		if (!piece) return have;
		if (!have) return piece;
		const haveKey = NaotaVoice._plain(have);
		const pieceKey = NaotaVoice._plain(piece);
		if (pieceKey.startsWith(haveKey)) return piece;
		if (haveKey.endsWith(pieceKey) && /\s/.test(pieceKey)) return have;
		const corrected = NaotaVoice.ghepSua(have, piece);
		return corrected !== null ? corrected : have + ' ' + piece;
	}

	// Share of words two lists have in common (longest common subsequence), 0..1.
	static _overlap(left, right) {
		let previous = new Array(right.length + 1).fill(0);
		for (let row = 1; row <= left.length; row++) {
			const current = [0];
			for (let col = 1; col <= right.length; col++) {
				current[col] =
					left[row - 1] === right[col - 1]
						? previous[col - 1] + 1
						: Math.max(previous[col], current[col - 1]);
			}
			previous = current;
		}
		return (2 * previous[right.length]) / (left.length + right.length);
	}

	// Is the piece a CORRECTED version of the end of the current text? If so return the text
	// with that end replaced by the piece, otherwise null. Pure so node can test it.
	// Why: Android Chrome does not only EXTEND a sentence between pieces, it REVISES it:
	// "tim hieu cho anh Ford plat for" -> "tim hieu cho anh ford plat" (shorter, other case)
	// -> "... ford plat form". The prefix rule of ghepManh misses that, so the user got five
	// copies of one sentence in a row (Android tablet).
	// It is a revision when the piece (3+ words) starts with the SAME word that opens some
	// tail of the text, and the two differ only in their LAST word, or share at least 80% of
	// their words. Two genuinely different sentences ("xem bao cao doanh thu" then "xem bao cao
	// chi phi": two words differ, 71% alike) are still appended.
	static ghepSua(daCo, manh) {
		const text = String(daCo || '').trim();
		const piece = String(manh || '').trim();
		const textWords = text.match(/\S+/g) || [];
		const pieceWords = piece.match(/\S+/g) || [];
		if (pieceWords.length < 3 || !textWords.length) return null;
		const bare = (word) => word.toLowerCase().replace(/^[("'“‘]+|[.,!?;:…)"'”’]+$/g, '');
		const a = textWords.map(bare);
		const b = pieceWords.map(bare);
		const firstTry = Math.max(0, a.length - b.length - 3);
		for (let start = firstTry; start < a.length; start++) {
			if (a[start] !== b[0]) continue;
			const tail = a.slice(start);
			let same = 0;
			while (same < tail.length && same < b.length && tail[same] === b[same]) same++;
			const lastWordOnly = same >= 3 && same >= tail.length - 1;
			if (!lastWordOnly && NaotaVoice._overlap(tail, b) < 0.8) continue;
			// character offset where word number `start` begins in the original text
			const wordRe = /\S+/g;
			let offset = 0;
			for (let k = 0; k <= start; k++) offset = wordRe.exec(text).index;
			const head = text.slice(0, offset).trim();
			return head ? head + ' ' + piece : piece;
		}
		return null;
	}

	// Add the INTERIM (not final) tail to the committed text when a session ends. Pure so node
	// can test it. Case and trailing punctuation are ignored, because Chrome often turns
	// "xem doanh thu" into "Xem doanh thu." when it marks the final: same sentence, must not be
	// joined twice.
	static ghepDuoiTam(daChot, duoi) {
		const done = String(daChot || '').trim();
		const tail = String(duoi || '').trim();
		if (!tail) return done;
		if (!done) return tail;
		const doneKey = NaotaVoice._plain(done);
		const tailKey = NaotaVoice._plain(tail);
		const grows = tailKey.startsWith(doneKey);
		if (grows || doneKey.endsWith(tailKey)) {
			return grows && tailKey.length > doneKey.length ? tail : done;
		}
		const corrected = NaotaVoice.ghepSua(done, tail);
		return corrected !== null ? corrected : `${done} ${tail}`.trim();
	}

	// Is the mic broken for good? Callers use it to turn hands-free OFF instead of retrying.
	micHong() {
		return this._deadMicError;
	}

	_laIOS() {
		if (this._iosCache === undefined) {
			const agent = navigator.userAgent || '';
			const iPadAsMac = navigator.platform === 'MacIntel' && (navigator.maxTouchPoints || 0) > 1;
			this._iosCache = /iP(hone|ad|od)/.test(agent) || iPadAsMac;
		}
		return this._iosCache;
	}

	// A PHONE (Android or iOS). It matters because a phone lets only ONE thing capture the mic
	// at a time, see _nhaMicStream.
	_laDiDong() {
		if (this._mobileCache === undefined) {
			this._mobileCache = this._laIOS() || /Android/i.test(navigator.userAgent || '');
		}
		return this._mobileCache;
	}

	// GIVE the mic back: stop the tracks, drop the meter and the recorder.
	//
	// WHY. This page captures the mic in TWO independent ways: the getUserMedia stream (level
	// meter for the glow, barge-in, server recording) and SpeechRecognition, which captures on
	// its OWN stream (that one has no echo cancelling, which is why recognition is paused
	// while TTS reads). A desktop runs both side by side. A PHONE DOES NOT: whichever grabs the
	// mic first wins and the other goes deaf.
	//
	// The old code opened the getUserMedia stream and KEPT IT FOR THE LIFE OF THE PAGE, never
	// stopping its tracks, and opened it right before recognition.start(). The result:
	//   - First visit, permission NOT yet granted: getUserMedia waits for the click, so
	//     recognition grabs the mic first -> exactly ONE turn is heard.
	//   - After that turn the stream sits there, the next turn's recognition has no mic -> deaf.
	//   - Reload: permission is granted, getUserMedia returns almost at once, beats recognition
	//     -> deaf from the first turn. "After a refresh it hears nothing."
	//   - Reset permission: the prompt is back, so is the delay, one more turn is heard. "I
	//     have to reset permission to make it listen again."
	// Three symptoms, one cause: a race between two capture paths.
	//
	// Fix: on a phone, only SpeechRecognition holds the mic while LISTENING. The getUserMedia
	// stream lives only while Naota READS, when recognition is already aborted (see
	// _muteRecognition), so barge-in still works. What a phone loses is the glow that follows
	// the user's voice and the server recording: decoration and an option, traded for a
	// working mic.
	_nhaMicStream() {
		this._micGeneration++;
		this._stopRecorder().catch(() => {});
		try {
			if (this._micNode) this._micNode.disconnect();
		} catch (e) {}
		this._micNode = null;
		const stream = this.micStream;
		this.micStream = null;
		this.inAnalyser = null;
		if (stream) NaotaVoice._stopTracks(stream);
	}

	// iOS only plays sound started by a user GESTURE, and every `new Audio()` is a fresh element
	// that is not "unlocked" yet. The old code made a new Audio per chunk plus one for preload,
	// so on iPhone the first chunk played and the rest were blocked or late: halting speech
	// cut mid-sentence. Fix: ONE reused Audio element, unlocked inside the mic-button gesture
	// with a silent WAV, and afterwards only its src changes.
	_moKhoaAudioIOS() {
		if (!this._laIOS() || this._iosUnlocked || this._iosUnlockBusy) return;
		const player = this._iosAudio || new Audio();
		player.setAttribute('playsinline', '');
		// PCM WAV with 80 silent samples (10 ms), not a file with an empty data chunk.
		const silentWav =
			'data:audio/wav;base64,UklGRsQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0Ya' +
			'A'.repeat(218);
		player.src = silentWav;
		this._iosAudio = player;
		this._iosUnlockBusy = true;
		player
			.play()
			.then(
				() => {
					this._iosUnlocked = true;
				},
				() => {
					this._iosUnlocked = false;
				},
			)
			.finally(() => {
				this._iosUnlockBusy = false;
			});
	}

	_pickBrowserVoice() {
		// best Vietnamese browser voice, in order of preference
		const choose = () => {
			const voices = this.synth.getVoices();
			const wanted = [
				(v) => v.lang === 'vi-VN' && v.name.includes('Google'),
				(v) => v.lang === 'vi-VN',
				(v) => v.lang.startsWith('vi'),
			];
			this.vietnameseVoice = null;
			for (const test of wanted) {
				const found = voices.find(test);
				if (found) {
					this.vietnameseVoice = found;
					break;
				}
			}
		};
		choose();
		if (this.synth.onvoiceschanged !== undefined) this.synth.onvoiceschanged = choose;
	}

	// `tuDong` = true: the machine calls (the hands-free keep-mic loop, reopening after TTS).
	// That path must NOT retry once the mic is dead for good: that is exactly where the loop
	// came from. A user pressing the mic button ALWAYS retries: they may just have granted
	// permission in the browser settings, and a button that does nothing is undiagnosable.
	// `giuTieng` = true: listen while audio is PAUSED on a suspected interruption (Voice V1).
	// Speech must not be killed here, since a false alarm has to resume playing.
	startListening(tuDong, giuTieng) {
		// Mic muted during a call (call bar): never listen until it is unmuted.
		if (this.muted) return;
		if (!this.recognition) {
			this.onError('not-supported');
			return;
		}
		if (this._recognizerWedged()) this._rebuildWedgedRecognizer();
		const busy = this.isListening || this._starting || this._stopping;
		if (busy || (tuDong && this.isTranscribing)) return;
		if (this._deadMicError) {
			if (tuDong) return;
			this._deadMicError = '';
		}
		// Listening on purpose cancels any pending reopen.
		if (!giuTieng) this._resumeAfterTTS = false;
		clearTimeout(this._reopenTimer);
		this._frozenText = '';
		this._committed = ''; // a NEW utterance: nothing carries over from the last one
		this._batDauLuot = 0; // the ceiling restarts from the first word of this one
		// the user wants to talk: stop the voice that is reading
		if (!giuTieng) {
			this.synth.cancel();
			this.stopSpeaking();
		}
		if (!tuDong) this._moKhoaAudioIOS(); // iOS: unlock only inside the mic gesture
		this._starting = true;
		this._recognizerOpened = false;
		this._discardRecognition = false;
		// Clear the previous session's stop debt here, not in _openRecognizer: a stop that arrives
		// while the first turn waits for the mic stream must survive for onstart to pay.
		this._stopPending = false;
		if (this._laDiDong()) {
			// Phone: GIVE the mic back before opening recognition, or the two capture paths fight
			// and recognition goes deaf (see _nhaMicStream). A desktop runs both, glow included.
			this._nhaMicStream();
		} else if (this.sttUpload && !this.micStream && !this.inputOnly) {
			// FIRST turn after load with an uploading ear: wait for the mic stream before opening
			// recognition. Otherwise the recorder starts AFTER Web Speech, _recComplete is false and
			// the first sentence never reaches the ear. Only once: later turns find the stream
			// ready. A stop or cancel during the wait is paid by onstart (_stopPending) as usual.
			this._startMicMeter().then(() => this._openRecognizer());
			return;
		} else {
			this._startMicMeter(); // mic level for the glow (plus server recording when on)
		}
		this._openRecognizer();
	}

	_openRecognizer() {
		try {
			this._startRecorder(); // with a stream ready, record BEFORE SpeechRecognition starts
			this._recognizerOpened = true;
			this._chuyenLuc = Date.now();
			this.recognition.start();
		} catch (e) {
			// "InvalidStateError": the previous session is open or opening (the hands-free keep-mic
			// loop called again before the first onstart). That session is about to open, so
			// _starting must NOT drop: without it a later stop has nowhere to be recorded and the
			// mic sticks open again.
			if (!e || e.name !== 'InvalidStateError') this._starting = false;
			this.onError('start-failed: ' + e.message);
		}
	}

	stopListening() {
		clearTimeout(this._silenceTimer);
		// The user closed the mic: do not reopen it after TTS.
		this._resumeAfterTTS = false;
		clearTimeout(this._reopenTimer);
		if (this._stopping) return;
		// Freeze only text already shown. If no result has arrived, stop() may deliver
		// the very first final, which still needs to reach the conversation.
		const shown = this.accumulatedTranscript || this._committed;
		this._frozenText = NaotaVoice.ghepDuoiTam(shown, this._duoiTam);
		if (this.recognition && this.isListening) {
			this.userStopped = true; // stopped on purpose: no auto-restart
			this._stopping = true;
			this._chuyenLuc = Date.now();
			try {
				this.recognition.stop();
			} catch (e) {
				this._stopping = false;
			}
			return;
		}
		// Still opening (start() called, no onstart yet): nothing to stop. Record the debt and
		// onstart closes the session right away. Without this branch the mic sticks open, see
		// _onRecognizerStart.
		if (this._starting) this._stopPending = true;
	}

	// Leaving the session / switching mode / Escape: a pending result must not land in the new
	// conversation.
	waitForCaptureEnd() {
		if (!this.isListening && !this._starting && !this._stopping) return Promise.resolve(true);
		return new Promise((resolve) => {
			// Two silent seconds used to resolve false, and the caller then hung up with "mic not
			// closed yet". A recognizer that will not close when told is wedged: rebuild it, which
			// releases the capture.
			const timer = setTimeout(() => this._rebuildWedgedRecognizer(), 2000);
			const finish = (ok) => {
				clearTimeout(timer);
				this._captureEndWaiters.delete(finish);
				resolve(ok);
			};
			this._captureEndWaiters.add(finish);
		});
	}

	// stopListening still COMMITS the sentence (Space released); cancelListening DROPS it and
	// releases the resources.
	cancelListening() {
		this._transcriptEpoch++;
		for (const abort of this._uploadAborts) abort.abort();
		this._uploadAborts.clear();
		this._sttDelivery = Promise.resolve();
		this._pendingTranscripts = 0;
		this._muteRecognition();
		this.userStopped = true;
		this._discardRecognition = true;
		this._frozenText = '';
		this.accumulatedTranscript = '';
		this._committed = '';
		this._duoiTam = '';
		this._resumeAfterTTS = false;
		clearTimeout(this._reopenTimer);
		clearTimeout(this._silenceTimer);
		this._nhaMicStream();
		this.onInterim('');
		this.onTranscribing(false);
	}

	toggleListening() {
		return this.isListening ? this.stopListening() : this.startListening();
	}

	// Read NOW: cut what is being read, clear the queue, read this.
	// opts.force = read even when reading aloud is off (the "try this voice" button).
	speak(text, opts = {}) {
		this.stopSpeaking();
		this.enqueueSpeak(text, opts);
	}

	// Read NEXT: append to the queue WITHOUT cutting what is being read. Used for streamed
	// progress updates.
	enqueueSpeak(text, opts = {}) {
		if (!this.ttsEnabled && !opts.force) return;
		const clean = this._cleanForTTS(text);
		// The same text twice in a row (a reconnecting socket replays an event, or the final
		// turn repeats the chunk just streamed) is read once.
		if (!clean || (clean === this._lastQueued && !opts.force)) return;
		this._lastQueued = clean;
		this.speechQueue.push(clean);
		if (opts.uncounted) this._uncounted.push(clean); // V3: not counted as spoken words
		// while the last chunk of the previous text plays, fetch this one already
		if (this.isPlaying) this._preloadNextQueued();
		else this._pumpQueue();
	}

	// Strip what should never be read aloud: markup, links, lists, tables, hidden blocks.
	_cleanForTTS(text) {
		// Naota's hidden blocks (<!-- NAOTA_... -->, even half-streamed) and an assistant's marker
		// lines (NAOTA_REACT, NAOTA_LESSON) are never read; the server strips them only after the
		// stream.
		return text
			.replace(/<!--[\s\S]*?(?:-->|$)/g, ' ')
			.replace(/^[ \t]*`?NAOTA_[A-Z_]+:.*$/gm, '')
			.replace(/```[\s\S]*?```/g, ' ') // code blocks
			.replace(/\*\*(.+?)\*\*/g, '$1')
			.replace(/\*(.+?)\*/g, '$1')
			.replace(/`(.+?)`/g, '$1')
			.replace(/!\[.*?\]\(.*?\)/g, '') // images
			.replace(/\[(.+?)\]\(.+?\)/g, '$1') // links keep their words
			.replace(/^#{1,6}\s+/gm, '') // headings
			.replace(/^\s*\d+[.)]\s+/gm, '') // numbered lists
			.replace(/^\s*[-*•]\s+/gm, '') // bullet lists
			.replace(/\s*[\u2014\u2013]\s*/g, ', ') // em/en dashes become commas (no stumbling)
			.replace(/\s*\|\s*/g, ', ') // markdown table cells
			.replace(/\n{2,}/g, '. ') // a new paragraph is a full stop
			.replace(/\n/g, ', ') // a line break is a comma: smooth, still a breath
			.replace(/\s*([,.])\s*([,.])/g, '$1') // collapse doubled marks (., ,. -> .)
			.replace(/\s{2,}/g, ' ')
			.trim();
	}

	// Fetch the audio of the NEXT queued text while the current one plays its last chunk, so it
	// starts right away. Preloading used to happen only inside one text, and between two texts
	// (two sentences streamed in a row) there was a full Edge TTS wait: it sounded chopped.
	_preloadNextQueued() {
		if (this._laIOS() || this._preloaded || !this.ttsBackend) return;
		const chunks = this.ttsChunks;
		if (!chunks || this._chunkIndex !== chunks.length - 1) return;
		const next = this.speechQueue && this.speechQueue[0];
		if (!next) return;
		const first = this._chunksFastFirst(next)[0];
		if (first) this._warmUp(this._chunkUrl(first, this._englishFlag(next)));
	}

	_warmUp(url) {
		const audio = new Audio(url);
		audio.preload = 'auto';
		try {
			audio.load();
		} catch (e) {}
		this._preloaded = { url, audio };
	}

	// Take the next queued text and read it; an empty queue ends the reading.
	_pumpQueue() {
		if (!this.speechQueue || !this.speechQueue.length) {
			this._finishReading();
			return;
		}
		if (!this.isPlaying) this._beginReading();
		this.isPlaying = true;
		if (!this._awaitingFirstAudio) this._enterSpeakingState();
		const text = this.speechQueue.shift();
		const skipAt = this._uncounted.indexOf(text); // V3: does this text count as spoken words?
		this._countThis = skipAt < 0;
		if (skipAt >= 0) this._uncounted.splice(skipAt, 1);
		if (this.ttsBackend) {
			this._speakWithServer(text); // Edge TTS (proper Vietnamese voice)
		} else {
			this._speakBrowser(text); // Web Speech fallback
		}
	}

	_finishReading() {
		const wasReading = this.isPlaying;
		this.isPlaying = false;
		this._awaitingFirstAudio = false;
		this._paused = false;
		this._stopBargeMonitor();
		this._reopenEarAfterSpeech(); // all read: reopen the mic if it was open before
		if (wasReading && this.onSpeakEnd) {
			try {
				this.onSpeakEnd();
			} catch (e) {}
		}
	}

	_beginReading() {
		this._finishedChunks = []; // a new reading: "already read" starts from zero
		// The echo floor learned last time is kept but LOWERED: after plugging in headphones or
		// turning the speaker down, a floor stuck at the old level would make barge-in deaf
		// again. 30% less per reading settles into the new room within a few sentences without
		// relearning from zero every time.
		this._echoFloor *= 0.7;
		this._awaitingFirstAudio = !!(this.managedEndpoint && this.handsFree);
		if (this._awaitingFirstAudio || !this.onSpeakStart) return;
		try {
			this.onSpeakStart();
		} catch (e) {}
	}

	_enterSpeakingState() {
		this._muteRecognition();
		this._giuTaiKhiDoc();
		this._startBargeMonitor();
	}

	// Naota starts reading while the mic listens: PAUSE recognition (abort, drop the partial
	// result), since SpeechRecognition would type Naota's own voice in as the user's message.
	// Voice barge-in keeps working: it measures the level on the echo-cancelled mic stream and
	// needs no recognition.
	_muteRecognition() {
		if (!this.recognition || (!this.isListening && !this._starting)) return;
		this._resumeAfterTTS = true;
		this._discardRecognition = true;
		this._stopPending = this._starting;
		this.userStopped = true; // no auto-restart in onend
		clearTimeout(this._silenceTimer);
		this.accumulatedTranscript = ''; // whatever was overheard is dropped, never sent
		this._committed = '';
		this._batDauLuot = 0; // and the ceiling clock of that discarded turn
		this._duoiTam = ''; // the interim tail too, or onend would join it into a message
		this.onInterim(''); // clear the half-shown words on screen
		this._stopRecorder().catch(() => {}); // Voice V2: drop the partial recording
		this._chuyenLuc = Date.now();
		try {
			this.recognition.abort();
		} catch (e) {}
	}

	// The recognizer has been opening or closing for longer than WEDGE_MS without one event.
	_recognizerWedged() {
		if (!(this._starting || this._stopping) || !this._chuyenLuc) return false;
		return Date.now() - this._chuyenLuc > NaotaVoice.WEDGE_MS;
	}

	// Drop a wedged recognizer, build a fresh one (same language and settings), then release
	// whoever waits for the capture to end. Before this only a reload recovered (see WEDGE_MS).
	_rebuildWedgedRecognizer() {
		const old = this.recognition;
		if (old) {
			try {
				old.onstart = null;
				old.onresult = null;
				old.onerror = null;
				old.onend = null;
			} catch (e) {}
			try {
				old.abort();
			} catch (e) {}
		}
		const keepSilence = this.silenceMs;
		this.isListening = false;
		this._stopping = false;
		this._recognizerOpened = false;
		this._chuyenLuc = 0;
		this._buildRecognizer(); // resets _starting, _stopPending, userStopped and the handlers
		this.silenceMs = keepSilence;
		try {
			console.warn('[voice] the browser recognizer stopped answering; rebuilt it');
		} catch (e) {}
		this._releaseCaptureWaiters();
	}

	_soundBegan(generation) {
		if (generation !== this._speechGeneration) return false;
		if (this._awaitingFirstAudio) {
			this._awaitingFirstAudio = false;
			this._enterSpeakingState();
			if (this.onSpeakStart) this.onSpeakStart();
		}
		return true;
	}

	// Done reading (or stopped): reopen the mic if TTS paused it. Wait a beat for the sound to
	// die out; the NEW recognition session does not pick up the old TTS voice.
	_reopenEarAfterSpeech() {
		if (!this._resumeAfterTTS) return;
		this._resumeAfterTTS = false;
		clearTimeout(this._reopenTimer);
		this._reopenTimer = setTimeout(() => {
			if (!this.isPlaying && !this.isListening) this.startListening(true);
		}, 400);
	}

	// In a voice conversation the mic stream must STAY alive while Naota reads, even with
	// recognition closed. Barge-in measures levels, not words: no stream, nothing to measure,
	// and barge-in goes silently deaf. The stream normally keeps its tracks, so reconnecting
	// the meter is enough; the first time it is opened (permission was granted when hands-free
	// was switched on, no new prompt).
	_giuTaiKhiDoc() {
		if (!this.handsFree || !this.bargeEnabled) return;
		// A suspended AudioContext (tab hidden for long, machine woke up) makes the analyser
		// return pure silence and barge-in goes deaf with no error. Wake it before measuring.
		try {
			this._ensureCtx();
		} catch (e) {}
		if (this.micStream && this.inAnalyser) return;
		// _startMicMeter is async: the watcher can only start once it is wired, so start it again
		// here rather than relying on the synchronous call right after (inAnalyser is not there
		// yet and the watcher would quit at once).
		try {
			this._startMicMeter()
				.then(() => this._startBargeMonitor())
				.catch(() => {});
		} catch (e) {}
	}

	// ---- Barge-in: the user talks loud/long enough while Naota reads -> stop and listen ----
	_startBargeMonitor() {
		// Only when the user REALLY uses their voice (mic granted). It measures the WAVE AMPLITUDE
		// (time-domain RMS) of the echo-cancelled mic stream, the true loudness, more reliable
		// than the spectrum mean (diluted by the silent high bands, so speech never reached the
		// line).
		// WHEN TO WATCH: during a voice conversation (hands-free), or when TTS just paused the mic.
		//
		// The old guard looked only at `_resumeAfterTTS`, which is why barge-in NEVER fired once in
		// a hands-free conversation: after the user spoke, the silence timer called
		// stopListening() and the mic CLOSED before the answer was read; when reading started,
		// _muteRecognition() saw isListening false and returned without setting that flag; the
		// keep-mic loop in app.js skipped because Naota was reading. Three guards, each right on
		// its own, together made it completely deaf (tested for real: talk over it and Naota just
		// read on).
		//
		// The old worry still holds, only the guard moved: the mic stream must not live for the
		// whole page with every reading watched, because a loud noise (music, TV, someone else)
		// would open the mic and type it into a message. The right guard is "is the user IN a
		// voice conversation" (handsFree), not "did the mic happen to stay open". With
		// hands-free off, Naota reads and hears nothing.
		if (!this._resumeAfterTTS && !this.handsFree) return;
		if (!this.bargeEnabled) return; // "interrupt by voice" switched off in quick settings
		if (this._dangNha) return; // a probing dip runs; no second watcher
		if (this._bargeTimer || !this.micStream || !this.inAnalyser) return;
		let streak = 0;
		let recent = [];
		// A SELF-LEARNING threshold instead of one early measurement. The old version took the
		// floor from the FIRST 600 ms, but the watcher starts BEFORE sound really comes out (the
		// TTS file is still loading), so it measured a quiet room and the threshold fell to the
		// 0.045 floor: a loud external speaker crossed it at once and Naota interrupted itself.
		// Now the floor is a running mean of the ticks that raised NO suspicion, so it climbs to
		// the room's real echo; and every dip that concludes "echo" lifts the floor right above
		// the measured level (see _finishDip), so false alarms stop after one or two dips.
		this._bargeTimer = setInterval(() => {
			if (!this.isPlaying || this._paused) {
				this._stopBargeMonitor();
				return;
			}
			const level = this._micLoudness();
			if (level == null) return;
			// Do NOT seed the floor with the first sample. Seeding puts the threshold at 1.8x the
			// current level, which that level can then never cross: the watcher freezes, no dip
			// ever happens and barge-in is dead (seen on the live page). The floor rises only from
			// the running mean and from dips that conclude "echo".
			const threshold = Math.max(NaotaVoice.BARGE_SAN, this._echoFloor * 1.8 + 0.01);
			if (level <= threshold) {
				streak = 0;
				recent = [];
				this._echoFloor = this._echoFloor * 0.9 + level * 0.1; // learn only when calm
				return;
			}
			recent.push(level);
			if (recent.length > 3) recent.shift();
			streak++;
			if (streak < this.bargeMinTicks) return;
			this._stopBargeMonitor();
			const before = recent.reduce((sum, value) => sum + value, 0) / recent.length;
			this._nhaTiengThuXem(before);
		}, 100);
	}

	// Wave amplitude (time-domain RMS) of the echo-cancelled mic stream: the true loudness.
	// null while there is no mic stream.
	_micLoudness() {
		const meter = this.inAnalyser;
		if (!meter) return null;
		const size = meter.fftSize || 128;
		if (!this._waveform || this._waveform.length !== size) this._waveform = new Uint8Array(size);
		meter.getByteTimeDomainData(this._waveform);
		let energy = 0;
		for (const sample of this._waveform) energy += (sample - 128) * (sample - 128);
		return Math.sqrt(energy / size) / 128; // 0..1 (silence ~0.005, normal speech ~0.05-0.2)
	}

	// The speaker picked in Settings > Voice (audio-devices.js); the default when none is or it
	// is gone.
	static toSpeaker(target) {
		try {
			if (window.NaotaAudioDevices) window.NaotaAudioDevices.applySpeaker(target);
		} catch (e) {}
	}

	// Speaker volume for the current state: low during a dip, full otherwise. Called at EVERY
	// place a new audio element is attached, because each TTS chunk is a different Audio:
	// forget one and the next chunk jumps back to full volume mid-probe, ruining the comparison.
	_apAmLuong(audio) {
		try {
			if (audio) audio.volume = this._dangNha ? NaotaVoice.NHA_GAIN : 1;
		} catch (e) {}
	}

	// ---- The probing dip: lower the volume for a moment and measure again ----
	// Speaker echo follows the volume down, a voice does not. Comparing the level during the
	// dip with the level before tells them apart without waiting for recognized words.
	_nhaTiengThuXem(preLevel) {
		if (this._dangNha) return;
		this._dangNha = true;
		this._apAmLuong(this.currentAudio);
		// Web Speech cannot lower the volume mid-utterance, so that path pauses outright during
		// the probe (the comparison still holds: echo disappears, a voice remains).
		const pausedSynth = !this.currentAudio && this.synth && this.synth.speaking;
		if (pausedSynth) {
			try {
				this.synth.pause();
			} catch (e) {}
		}
		const samples = [];
		this._dipTimer = setInterval(() => {
			if (!this.isPlaying) {
				this._finishDip(false, preLevel, pausedSynth);
				return;
			}
			const level = this._micLoudness();
			if (level != null) samples.push(level);
			if (samples.length < NaotaVoice.NHA_TICKS) return;
			this._finishDip(NaotaVoice.laNguoiThat(preLevel, samples), preLevel, pausedSynth);
		}, 100);
	}

	_clearDipTimer() {
		if (!this._dipTimer) return;
		clearInterval(this._dipTimer);
		this._dipTimer = null;
	}

	_finishDip(isPerson, preLevel, pausedSynth) {
		this._clearDipTimer();
		if (!this._dangNha) return;
		this._dangNha = false;
		this._apAmLuong(this.currentAudio);
		if (pausedSynth) {
			try {
				this.synth.resume();
			} catch (e) {}
		}
		if (isPerson) {
			this._bargeIn();
			// Safety net: the receiver (director) may swallow the interruption because of a state
			// mismatch. Still reading a beat later means nobody stopped anything, so watch again,
			// or barge-in stays dead until the end of the answer and the user cannot tell why.
			setTimeout(() => {
				if (this.isPlaying && !this._paused) this._startBargeMonitor();
			}, 300);
			return;
		}
		// Our own echo: raise the floor to that level so it is not suspected again, and read on.
		// The listener only hears a short dip, no jolt, no silence.
		//
		// The floor climbs in STEPS rather than jumping to the measured level: a loud cough (0.2)
		// would park the floor there, the threshold would shoot near 0.4 and Naota would hear
		// nothing for several turns. Stepping lets real (repeating) echo arrive within one or
		// two dips, while a single cough only pushes one small step.
		const ceiling = (preLevel || 0) * 1.05;
		const step = this._echoFloor * 1.6 + 0.02;
		this._echoFloor = Math.max(this._echoFloor, Math.min(ceiling, step));
		this._nhoNenVong();
		this._startBargeMonitor();
	}

	_stopBargeMonitor() {
		if (!this._bargeTimer) return;
		clearInterval(this._bargeTimer);
		this._bargeTimer = null;
	}

	// Remember the echo floor across page loads: one person's room hardly changes, so the
	// FIRST answer after a load already has the right threshold instead of relearning from
	// zero over a few dips. Broken localStorage (private mode) just means relearning.
	_nhoNenVong() {
		try {
			localStorage.setItem('naota.nenVong', String(this._echoFloor.toFixed(4)));
		} catch (e) {}
	}

	// Cancel a probe in progress (speech stopped, turn changed): full volume again, so the next
	// Audio element does not inherit the dip.
	_huyNha() {
		this._clearDipTimer();
		if (!this._dangNha) return;
		this._dangNha = false;
		this._apAmLuong(this.currentAudio);
		try {
			if (this.synth && this.synth.paused) this.synth.resume();
		} catch (e) {}
	}

	// The dip says a real person: STOP for good, no waiting for recognized words.
	// The old path (onBargeStart) paused and demanded words within 2 seconds before treating
	// it as real. Strict on paper, broken in use: recognition only opened AFTER the pause, and
	// Chrome needs 0.5 to 1.5 s for the first word, so a "stop" was over before the ear was
	// open. No words came, the director called it a false alarm and read on: talk however you
	// like, it would not stop. The dip is better evidence than words and takes 400 ms, so the
	// waiting window is gone.
	_bargeIn() {
		if (this.onBargeConfirm) {
			try {
				this.onBargeConfirm();
				return;
			} catch (e) {}
		}
		if (this.onBargeStart) {
			try {
				this.onBargeStart();
				return;
			} catch (e) {}
		}
		this.stopSpeaking(); // stop reading right away (no overlapping voices)
		this.startListening(true); // reopened by the machine (a level was measured), not a press
	}

	// ---- Voice V1: pause / resume / what was already read ----
	// Pause the audio where it is (queue kept). app.js opens recognition right after
	// (startListening(true, true)) to see whether the user really speaks.
	pauseSpeaking() {
		if (!this.isPlaying || this._paused) return false;
		this._paused = true;
		this._stopBargeMonitor();
		this._huyNha();
		try {
			if (this.currentAudio) this.currentAudio.pause();
		} catch (e) {}
		try {
			if (this.synth && this.synth.speaking) this.synth.pause();
		} catch (e) {}
		return true;
	}

	// False alarm (2 seconds without words): play on from where it stopped.
	resumeSpeaking() {
		if (!this._paused) return false;
		this._paused = false;
		try {
			if (this.currentAudio) this.currentAudio.play().catch(() => {});
		} catch (e) {}
		try {
			if (this.synth && this.synth.paused) this.synth.resume();
		} catch (e) {}
		this._startBargeMonitor();
		return true;
	}

	// Number of words in a string.
	static demTu(s) {
		return (String(s || '').match(/\S+/g) || []).length;
	}

	// Share 0..1 of the current chunk already played, or null when it cannot be told.
	_playedShare() {
		const audio = this.currentAudio;
		const index = this._chunkIndex;
		const chunks = this.ttsChunks;
		if (!audio || !chunks || index == null || index >= chunks.length || !(audio.duration > 0)) {
			return null;
		}
		return Math.max(0, Math.min(1, audio.currentTime / audio.duration));
	}

	// V3: words that REALLY came out of the speaker since the last reset (app.js resets when a
	// new chat turn opens): finished chunks plus the played share of the current one. The chat
	// bubble shows exactly that many words.
	resetSpokenWords() {
		this._wordsDone = 0;
	}

	spokenWords() {
		let words = this._wordsDone;
		try {
			const share = this._countThis && this.isPlaying ? this._playedShare() : null;
			if (share !== null) {
				words += Math.floor(NaotaVoice.demTu(this.ttsChunks[this._chunkIndex]) * share);
			}
		} catch (e) {}
		return words;
	}

	// Show the whole chunk being played so the words are always there to read, even with the
	// duration=Infinity of a streamed audio. spokenWords stays separate for the barge-in context.
	visibleWords() {
		const audio = this.currentAudio;
		const index = this._chunkIndex;
		const chunks = this.ttsChunks;
		const playing = this._countThis && this.isPlaying && audio && audio.currentTime > 0;
		if (playing && chunks && index != null && index < chunks.length) {
			return this._wordsDone + NaotaVoice.demTu(chunks[index]);
		}
		return this.spokenWords();
	}

	// What Naota HAS SAID ALOUD in this reading: finished chunks plus the played share of the
	// current one, cut at a word boundary. Used on a real interruption so the next message
	// carries "ngat_loi=" and the model does not start over (borrowed from LiveKit's
	// synchronized_transcript).
	lastSpokenPrefix() {
		const said = (this._finishedChunks || []).slice();
		try {
			const share = this._playedShare();
			if (share !== null) {
				const chunk = this.ttsChunks[this._chunkIndex];
				let cut = Math.floor(chunk.length * share);
				const space = chunk.lastIndexOf(' ', cut);
				if (space > 0) cut = space;
				if (cut > 0) said.push(chunk.slice(0, cut));
			}
		} catch (e) {}
		return said.join(' ').replace(/\s+/g, ' ').trim();
	}

	// `en` = whether the WHOLE message this chunk belongs to is English: the server reads an
	// English answer in English even with Hoai My picked, and keeps the Vietnamese way of saying
	// English words in a Vietnamese answer. Decided per message, so one chunk of an English
	// answer that names "Hoi thoai" stays English.
	_chunkUrl(text, en = this._msgEnglish) {
		const params = [
			`text=${encodeURIComponent(text)}`,
			`voice=${encodeURIComponent(this._voiceFor(text))}`,
			`rate=${encodeURIComponent(this.ttsRate)}`,
		].join('&');
		const flag = en ? `&en=${encodeURIComponent(en)}` : '';
		return `${this.ttsBackend}?${params}${flag}`;
	}

	_englishFlag(text) {
		const langs = typeof window !== 'undefined' && window.NaotaVoiceLang;
		return langs && langs.englishFlag ? langs.englishFlag(text) : '';
	}

	// "auto": the Edge voice follows the language of the text being read (voice-lang.js).
	_voiceFor(text) {
		if (this.ttsVoice !== 'auto') return this.ttsVoice;
		const langs = typeof window !== 'undefined' && window.NaotaVoiceLang;
		if (!langs) return 'en-US-EmmaMultilingualNeural';
		if (!this._voiceTracker) {
			this._voiceTracker = new langs.Tracker(String(this.lang || 'vi').split('-')[0]);
		}
		return this._voiceTracker.pick(text);
	}

	async _speakWithServer(text) {
		// NO stopSpeaking here: the queue (_pumpQueue) decides the reading order. The FIRST chunk
		// is small (one sentence) so the first audio is synthesized and fetched FAST (less
		// stalling); later chunks are big (smooth).
		this._msgEnglish = this._englishFlag(text);
		this.ttsChunks = this._chunksFastFirst(text);
		this._preloaded = null;
		this.isPlaying = true;
		this._playChunk(0);
	}

	// The FIRST sentence alone and short (plays fast), the rest packed into big chunks (smooth).
	_chunksFastFirst(text) {
		const sentences = this._sentenceList(text);
		let lead = (sentences.shift() || '').trim();
		// A long first sentence is cut at its first comma so the first audio comes out quickly.
		if (lead.length > 160) {
			const comma = lead.indexOf(',');
			if (comma > 20 && comma < 160) {
				sentences.unshift(lead.slice(comma + 1));
				lead = lead.slice(0, comma + 1).trim();
			}
		}
		const rest = sentences.join('').trim();
		const chunks = lead ? [lead] : [];
		if (rest) chunks.push(...this._packSentences(rest, 600));
		return chunks.filter((chunk) => chunk.length > 0);
	}

	_playChunk(i, retry) {
		const generation = this._speechGeneration;
		// This text has no more chunks: move to the next queued text (no stopping on its own).
		if (!this.ttsChunks || i >= this.ttsChunks.length) {
			this._pumpQueue();
			return;
		}
		const retryTag = retry ? '&retry=1' : '';
		const stale = () => generation !== this._speechGeneration;
		if (this._laIOS()) {
			// iOS: one reused Audio element, NO preload, NOT routed through the AudioContext
			// (createMediaElementSource on WebKit tends to mute sound while the context is not
			// running).
			const player = this._iosAudio || (this._iosAudio = new Audio());
			player.onended = null;
			player.onerror = null;
			player.src = this._chunkUrl(this.ttsChunks[i]) + retryTag;
			this.currentAudio = player;
			this._apAmLuong(player); // a dip in progress applies to the new chunk too
			this._chunkIndex = i;
			let settled = false;
			const failed = () => {
				if (settled || stale()) return;
				settled = true;
				player.onerror = null;
				this._chunkFailed(i, retry);
			};
			player.onended = () => {
				if (settled || stale()) return;
				settled = true;
				this._huyCanhTreo();
				if (this._countThis) this._wordsDone += NaotaVoice.demTu(this.ttsChunks[i]);
				this._playChunk(i + 1);
			};
			player.onerror = failed;
			player.onplaying = () => this._soundBegan(generation);
			player.play().catch(failed);
			this._canhTreo(player, failed); // a silent stall must move on too, see _canhTreo
			return;
		}
		// Reuse the preloaded audio when the URL matches (same text or the next queued one),
		// otherwise make a new one (a retry is always new, so a cached failure is not reused).
		const url = this._chunkUrl(this.ttsChunks[i]);
		const warm = this._preloaded;
		const audio = !retry && warm && warm.url === url ? warm.audio : new Audio(url + retryTag);
		this._preloaded = null;
		this.currentAudio = audio;
		this._apAmLuong(audio); // a dip in progress applies to the new chunk too
		// The speaker picked in Settings > Voice (no picker on iPhone); a change mid-call applies
		// from here on.
		NaotaVoice.toSpeaker(audio);
		if (this.audioCtx) NaotaVoice.toSpeaker(this.audioCtx);
		this._chunkIndex = i;
		// Network timing: from play() to actual sound. Over 2.5 s reports "slow network"; a real
		// measurement, not a decorative state (Voice V1 spec section 4).
		const requestedAt = Date.now();
		audio.onplaying = () => {
			if (!this._soundBegan(generation)) return;
			const slow = Date.now() - requestedAt > 2500;
			if (!this.onSlow || slow === !!this._slowNetwork) return;
			this._slowNetwork = slow;
			try {
				this.onSlow(slow);
			} catch (e) {}
		};
		this._routeForGlow(audio);

		// PRELOAD the next chunk as soon as this one starts, so it plays without a gap; on the
		// last chunk preload the NEXT queued text instead.
		if (i + 1 < this.ttsChunks.length) this._warmUp(this._chunkUrl(this.ttsChunks[i + 1]));
		else this._preloadNextQueued();

		// A broken audio makes Chrome fire BOTH 'error' AND a rejected play(), so handle it once
		// (otherwise two retries overlap and an orphan audio escapes stopSpeaking).
		let handled = false;
		const failed = () => {
			if (handled || stale()) return;
			handled = true;
			audio.onerror = null;
			this._chunkFailed(i, retry); // retry the same voice; still failing, report to the UI
		};
		audio.onended = () => {
			if (handled || stale()) return;
			this._huyCanhTreo();
			handled = true;
			this._finishedChunks.push(this.ttsChunks[i]); // this chunk was fully spoken
			if (this._countThis) this._wordsDone += NaotaVoice.demTu(this.ttsChunks[i]);
			this._playChunk(i + 1);
		};
		audio.onerror = failed;
		audio.play().catch(failed);
		this._canhTreo(audio, failed);
	}

	// Route the audio through an analyser (for the glow), only with a running context and once.
	_routeForGlow(audio) {
		try {
			const ctx = this._ensureCtx();
			if (!ctx || ctx.state !== 'running' || audio.__routed) return;
			audio.crossOrigin = 'anonymous';
			const source = ctx.createMediaElementSource(audio);
			const meter = ctx.createAnalyser();
			meter.fftSize = 128;
			source.connect(meter);
			meter.connect(ctx.destination);
			this.outAnalyser = meter;
			audio.__routed = true;
		} catch (e) {
			// playing directly is fine
		}
	}

	// ---- Watch for a chunk that STALLS silently (slow network, stream broken mid-way) ----
	// An <audio> element can jam WITHOUT firing 'error' or 'ended': an Edge TTS stream that
	// breaks half-way just sits there forever. The whole reading stops at that point, nothing
	// queued behind it is ever played, and `isPlaying` sticks at true so enqueueSpeak only
	// queues and never starts reading again. The user saw "the answer is complete but no voice
	// at all" with no error anywhere. A stall is treated as a broken chunk: take the
	// _chunkFailed path (retry once, then skip) so the sentence does not die with it.
	_canhTreo(audio, onFail) {
		this._huyCanhTreo();
		let lastTime = -1;
		let stillTicks = 0;
		this._stallTimer = setInterval(() => {
			if (this.currentAudio !== audio || audio.ended) {
				this._huyCanhTreo();
				return;
			}
			if (this._paused) {
				stillTicks = 0; // a deliberate pause is not a stall
				return;
			}
			const position = audio.currentTime || 0;
			if (position > lastTime + 0.05) {
				lastTime = position;
				stillTicks = 0;
				return;
			}
			stillTicks++;
			// No sound yet: be generous (slow network, Edge synthesizing); stuck after playing:
			// the stream broke, cut sooner.
			const limit = position > 0 ? NaotaVoice.TREO_DANG_PHAT : NaotaVoice.TREO_CHUA_PHAT;
			if (stillTicks < limit) return;
			this._huyCanhTreo();
			onFail();
		}, 1000);
	}

	_huyCanhTreo() {
		if (!this._stallTimer) return;
		clearInterval(this._stallTimer);
		this._stallTimer = null;
	}

	// Retry the selected voice once. A different voice requires an explicit selection.
	_chunkFailed(i, retry) {
		if (!this.ttsChunks || i >= this.ttsChunks.length) {
			this._pumpQueue();
		} else if (!retry) {
			this._playChunk(i, true);
		} else {
			this.stopSpeaking();
			this.onPlaybackError('tts-unavailable');
		}
	}

	// onDone: called when the text is read (default: take the next queued text).
	_speakBrowser(text, onDone) {
		const generation = this._speechGeneration;
		const finished = onDone || (() => this._pumpQueue());
		const pieces = this._packSentences(text, 200);
		const english = this._englishFlag(text) === '1'; // an English answer: no Vietnamese browser voice
		let next = 0;
		const sayNext = () => {
			if (generation !== this._speechGeneration) return;
			if (next >= pieces.length) {
				finished();
				return;
			}
			const piece = pieces[next++];
			const utter = new SpeechSynthesisUtterance(piece);
			utter.lang = english ? 'en-US' : this.lang;
			if (this.vietnameseVoice && !english) utter.voice = this.vietnameseVoice;
			utter.rate = 1.05;
			utter.onstart = () => this._soundBegan(generation);
			utter.onend = () => {
				if (generation !== this._speechGeneration) return;
				if (this._countThis) this._wordsDone += NaotaVoice.demTu(piece);
				sayNext();
			};
			utter.onerror = sayNext;
			this.synth.speak(utter);
		};
		sayNext();
	}

	stopSpeaking() {
		this._speechGeneration++;
		this._awaitingFirstAudio = false;
		const wasReading = this.isPlaying;
		this._stopBargeMonitor();
		this._huyCanhTreo();
		this._huyNha(); // drop a probe in progress and restore full volume
		this._paused = false;
		this.synth.cancel();
		if (this.currentAudio) {
			this.currentAudio.pause();
			this.currentAudio = null;
		}
		if (wasReading && this.onSpeakEnd) {
			try {
				this.onSpeakEnd();
			} catch (e) {}
		}
		const warm = this._preloaded;
		if (warm && warm.audio) {
			try {
				warm.audio.pause();
			} catch (e) {}
		}
		this._preloaded = null;
		this.ttsChunks = null;
		this.ttsQueue = [];
		this.speechQueue = [];
		this._lastQueued = '';
		this.isPlaying = false;
		this._reopenEarAfterSpeech(); // TTS paused the mic: listen again
	}

	setVoice(voiceName) {
		this.ttsVoice = voiceName;
	}

	setRate(rate) {
		this.ttsRate = rate;
	}

	setRecognitionLang(lang) {
		// "auto" lets the server ear detect the language (see /stt). Web Speech hears one
		// language only, so it uses the latest concrete code as its fallback, and this.lang keeps
		// that code so SPEAKING (utter.lang, the Vietnamese voice) still works.
		this.langAuto = lang === 'auto';
		if (!this.langAuto) this.lang = lang;
		if (this.recognition) this.recognition.lang = this.lang;
	}

	// Sentences for TTS. Same rule as the chunker: "2.10.3" and "1.5" do not end a sentence,
	// and Japanese/Chinese stops do, though no space follows them.
	_sentenceList(text) {
		const chunker = typeof window !== 'undefined' && window.NaotaVoiceChunker;
		if (chunker && chunker.splitSentences) {
			const found = chunker.splitSentences(text);
			return found.length ? found : [text];
		}
		return text.match(/[^.!?]+[.!?]+|\s*[^.!?]+$/g) || [text];
	}

	_packSentences(text, maxLen) {
		const packed = [];
		let buffer = '';
		for (const sentence of this._sentenceList(text)) {
			if (buffer && (buffer + sentence).length > maxLen) {
				packed.push(buffer.trim());
				buffer = sentence;
			} else {
				buffer += sentence;
			}
		}
		if (buffer.trim()) packed.push(buffer.trim());
		return packed.filter((chunk) => chunk.length > 0);
	}

	// While PAUSED (suspected interruption) Naota does NOT count as speaking: onresult must take
	// words now, because they are what tells a real interruption from a cough.
	isSpeaking() {
		if (this._paused) return false;
		return this.isPlaying || (this.synth && this.synth.speaking);
	}

	isPaused() {
		return !!this._paused;
	}

	isSupported() {
		return !!(window.SpeechRecognition || window.webkitSpeechRecognition);
	}
}

window.NaotaVoice = NaotaVoice;
