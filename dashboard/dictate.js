/* dictate.js - the mic of a text composer: the owner speaks and the words appear in the input box.

   It is NOT the voice call of the main chat (voice.js): nobody takes turns, nothing is read aloud
   and nothing is sent automatically. Speech only becomes text in the box; the owner reads it and
   presses Send. Team chat, the inbox, the note editor and the main composer (composer-dictate.js,
   which adds cancel(), a level meter through onStream, and restarts a run the browser ends by
   itself) all use it.

   Engines, chosen on every press:
   - Web Speech (Chrome, Edge, Safari) gives text while the owner talks. When the server has an
     upload ear (GET /voice/ear answers kind "upload"), the same audio is recorded too and posted
     to POST /stt on stop, and that text wins over the browser's draft, as in the main chat.
   - Without Web Speech (Firefox) the audio is only recorded and posted on stop; with no upload
     ear either the press reports "unsupported".

   Phones. A phone hands the mic to ONE capture at a time (see voice.js), so a press there uses a
   single engine: record only when there is an upload ear (the meter works, the text comes on
   stop), otherwise Web Speech only. iOS runs are not continuous; the restart loop joins them.

   The mic must open inside the tap on an iPhone: Safari allows it only right after a user
   gesture. So the ear is asked in the background (on load, when the tab is shown again, after
   each press) and remembered in localStorage "naota.dictate.ear"; a press uses whatever answer is
   known and treats "not known yet" as "no ear". A failed refresh keeps the last answer. A phone
   whose speech service is off (iOS "service-not-allowed") reports "service", not a blocked mic.

   Nothing may hang: a recognizer that never sends onend after stop(), a recorder that never sends
   onstop and a /stt call that never answers each have a timeout; a second stop forces the end and
   X closes the bar at once.

   Text of a run. Every result event rebuilds the run's text from the browser's whole result list
   (buildRun), so an entry the browser keeps growing is counted once. Chrome on some Android
   phones repeats the whole sentence so far as new entries ("tôi", "tôi bị", "tôi bị học"); there
   two neighbour rules apply: an entry equal to the one before is dropped and one that extends it
   replaces it. Known limit: a new sentence that begins with the whole previous one is taken for
   the same sentence grown. Computers and iPhones keep every entry.

   End of a recording. Stop, Enter, Send or the 5-minute cap sends the whole sentence to POST
   /stt/fix (`final`, plus a few recent chat messages as context) to be rewritten into what the
   owner meant (server/transcript_fix.py). The run stays "transcribing" meanwhile so Send gets the
   rewritten sentence. Text an ear produced is asked with `quick` (only a model that answers in
   about a second may polish it, waited for at most QUICK_POLISH_WAIT_MS); browser text gets the
   full rewrite. Any failure or slow answer keeps the words as heard. A phone shows the words
   only at the end; a computer shows them live.

   Stopping is fast: the bar turns "transcribing" as soon as stop is pressed and the recorder is
   stopped and uploaded right away, while the recognizer is still closing. Recording uses 32
   kbit/s Opus where supported (not on iOS) so uploads are small. localStorage
   "naota.debug.dictate" = "1" logs each step's timing and every result list.

   Background. Switching tabs or apps does not stop a recording (composer-dictate.js no longer
   stops it on hide). A recognizer run that ends or errors while the page is hidden is PARKED, not
   reported, and starts again when the page is visible, keeping what was heard. A phone may cut
   the mic or stop the recorder in the background: that audio is kept as a segment, the mic
   reopens on return, and on stop every segment goes to POST /stt and the texts are joined.

   opts.onHeard(kind) forwards the recognizer's "sound", "silence" and "result" events so a meter
   can move when a phone runs the recognizer with no mic stream to measure. nothingKey() picks the
   "nothing heard" note; on a phone with no ear it explains how to get one.

   joinText and buildRun are pure so node tests can call them. */
(function () {
	'use strict';

	// A browser run may end by itself this many times before the recording gives up; iOS ends one
	// per utterance, and the composer stops everything after five minutes anyway.
	const MAX_RESTARTS = 200;
	// Longest wait for onend after rec.stop() and for onstop after MediaRecorder.stop().
	const END_WAIT_MS = 1500;
	// Longest wait for POST /stt.
	const STT_WAIT_MS = 45000;
	// Opus at voice-message quality: a quarter of Chrome's default size, heard just as well.
	const SPEECH_BITRATE = 32000;
	const OPUS = 'audio/webm;codecs=opus';
	const EAR_KEY = 'naota.dictate.ear';
	const EAR_FRESH_MS = 60000;
	const MIN_AUDIO_BYTES = 2000;
	// How long a full rewrite may take: a subscription brain starts a CLI (a few seconds), an API
	// key answers in about one.
	const POLISH_WAIT_MS = 25000;
	// After an ear the server never starts a CLI, so a longer wait only means a stuck network.
	const QUICK_POLISH_WAIT_MS = 12000;
	const CONTEXT_MESSAGES = 6;
	const PUNCTUATION = /[.,!?;:\u2026"\u201c\u201d]/g;

	const text = (value) => (value == null ? '' : String(value));

	// Spoken words go after what is already typed, with one space unless the box is empty or
	// already ends in whitespace.
	const joinText = (base, spoken) => {
		const typed = text(base);
		const words = text(spoken).trim();
		if (!words) return typed;
		if (!typed) return words;
		const gap = /\s$/.test(typed) ? '' : ' ';
		return typed + gap + words;
	};

	// The words of a piece only, so two drafts of one sentence compare equal despite case,
	// punctuation and spacing.
	const comparable = (piece) =>
		text(piece).toLowerCase().replace(PUNCTUATION, ' ').replace(/\s+/g, ' ').trim();

	// The run's text from its whole result list (results[i][0].transcript, results[i].isFinal, as
	// SpeechRecognitionResultList gives them). With `android` the two neighbour rules apply.
	const buildRun = (results, android) => {
		const kept = [];
		const total = results && results.length ? results.length : 0;
		for (let index = 0; index < total; index++) {
			const result = results[index];
			const piece = String((result && result[0] && result[0].transcript) || '').trim();
			if (!piece) continue;
			if (android && kept.length > 0) {
				const before = comparable(kept[kept.length - 1]);
				const now = comparable(piece);
				if (now === before) continue;
				if (before && now.indexOf(before + ' ') === 0) {
					kept[kept.length - 1] = piece;
					continue;
				}
			}
			kept.push(piece);
		}
		return kept.reduce((sentence, piece) => joinText(sentence, piece), '');
	};

	const hasStorage = () => typeof localStorage !== 'undefined';

	function debugEnabled() {
		try {
			return hasStorage() && localStorage.getItem('naota.debug.dictate') === '1';
		} catch (e) {
			return false;
		}
	}

	function debugLine(label, since) {
		if (!debugEnabled()) return;
		try {
			console.debug('[dictate] ' + label + ' after ' + (Date.now() - since) + ' ms');
		} catch (x) {
			/* no console */
		}
	}

	function recognitionLanguage() {
		try {
			const pageLang = (document.documentElement.getAttribute('lang') || '').toLowerCase();
			if (pageLang.indexOf('en') === 0) return 'en-US';
		} catch (e) {
			/* node */
		}
		return 'vi-VN';
	}

	function inBackground() {
		try {
			return typeof document !== 'undefined' && !!document.hidden;
		} catch (e) {
			return false;
		}
	}

	const navigatorOf = (nav) => nav || (typeof navigator !== 'undefined' ? navigator : {});
	const userAgent = (nav) => String(navigatorOf(nav).userAgent || '');

	// iPhone, iPod or iPad; iPadOS calls itself a Mac with touch. `nav` is injectable for tests.
	const isIOS = (nav) => {
		const info = navigatorOf(nav);
		if (/iP(hone|ad|od)/.test(userAgent(info))) return true;
		return info.platform === 'MacIntel' && (info.maxTouchPoints || 0) > 1;
	};

	const isAndroid = (nav) => /Android/i.test(userAgent(nav));
	const isPhone = (nav) => isIOS(navigatorOf(nav)) || isAndroid(navigatorOf(nav));

	// A phone and not a tablet. Only computers and tablets show the words live in the box.
	const isPhoneUA = (nav) => /iPhone|iPod|Android.*Mobile/i.test(userAgent(nav));

	// MediaRecorder options for speech, or undefined to construct it as before (no Opus support,
	// or iOS, whose AAC/mp4 recorder is left untouched). `MR` and `nav` are injectable for tests.
	function speechRecorderOptions(MR, nav) {
		const Recorder = MR || (typeof MediaRecorder !== 'undefined' ? MediaRecorder : null);
		try {
			if (!Recorder || isIOS(nav)) return undefined;
			if (typeof Recorder.isTypeSupported !== 'function') return undefined;
			if (!Recorder.isTypeSupported(OPUS)) return undefined;
			return { mimeType: OPUS, audioBitsPerSecond: SPEECH_BITRATE };
		} catch (e) {
			return undefined;
		}
	}

	// The remembered answer of GET /voice/ear: only "upload" or "" count.
	function rememberedEar() {
		try {
			const saved = hasStorage() ? localStorage.getItem(EAR_KEY) : null;
			if (saved === 'upload' || saved === '') return saved;
			return null;
		} catch (e) {
			return null;
		}
	}

	function storeEar(kind) {
		try {
			if (hasStorage()) localStorage.setItem(EAR_KEY, kind);
		} catch (e) {
			/* private mode */
		}
	}

	// "upload", "" (no ear) or null (never asked). Asked again after a minute so a key added on the
	// Models page counts without a reload.
	let earKind = rememberedEar();
	let earAskedAt = 0;

	function fetchEar() {
		const known = earKind !== null && earAskedAt > 0;
		if ((known && Date.now() - earAskedAt < EAR_FRESH_MS) || typeof fetch !== 'function') {
			return Promise.resolve(earKind || '');
		}
		const answered = (reply) => {
			earKind = reply && reply.kind === 'upload' ? 'upload' : '';
			earAskedAt = Date.now();
			storeEar(earKind);
			return earKind;
		};
		// A network failure does not mean the server has no ear: keep the last answer.
		const unreachable = () => {
			if (earKind === null) earKind = '';
			earAskedAt = Date.now();
			return earKind;
		};
		return fetch('/voice/ear', { credentials: 'same-origin' })
			.then((response) => response.json())
			.then(answered, unreachable);
	}

	function refreshEar() {
		try {
			fetchEar();
		} catch (e) {
			/* the next press asks again */
		}
	}

	// Ask early (now, a bit after load, and whenever the tab is shown) so a press finds the answer
	// already there.
	if (typeof document !== 'undefined' && typeof window !== 'undefined' && window.addEventListener) {
		setTimeout(refreshEar, 0);
		window.addEventListener('load', () => setTimeout(refreshEar, 1500));
		document.addEventListener('visibilitychange', () => {
			if (!document.hidden) refreshEar();
		});
	}

	const speechRecognizer = () =>
		typeof window === 'undefined'
			? null
			: window.SpeechRecognition || window.webkitSpeechRecognition || null;

	// The engines of one press: { speech, record, meter }. A computer runs Web Speech next to the
	// recorder; a phone exactly one capture. Pure, for tests.
	const plan = (press) => {
		const record = !!(press.ear === 'upload' && press.mediaRecorder);
		if (!press.phone) return { speech: !!press.speech, record: record, meter: !!press.wantMeter };
		if (!record) return { speech: !!press.speech, record: false, meter: false };
		return { speech: false, record: true, meter: !!press.wantMeter };
	};

	// opts:
	//   onText(text, final)  the WHOLE text heard so far
	//   onState(s)           "listening" | "transcribing" | "idle"
	//   onError(code)        "unsupported" | "denied" | "service" (the device's speech service is
	//                        off) | "failed" | "nothing" (no word at all, and no other error shown)
	//   onStream(stream)     also opens the mic for a level meter, even without an upload ear
	//   onHeard(kind)        "sound" | "silence" | "result", the recognizer's own events
	//   session()            id of the chat the words go to, so the server hears with its model
	//   context()            recent messages for the rewrite; polish: false skips the rewrite
	// Returns { start, stop, cancel, active, busy }.
	function create(options) {
		const opts = options || {};
		let recognition = null;
		let recorder = null;
		let micStream = null;
		let pending = [];
		let running = false;
		let spoken = '';
		let discarded = false;
		let concluding = false;
		// Set by stop(): the upload already on its way while the recognizer closes, whether the
		// caller already saw "transcribing", when stop came (for the debug line), and `recognizerClosing`
		// while the recognizer has not closed (no new recording may start then).
		let earlyUpload = null;
		let toldBusy = false;
		let stoppedAt = 0;
		let recognizerClosing = false;
		// Background: audio a phone cut off, and a recognizer run waiting for the page to return.
		let segments = [];
		let awaitingPage = false;
		let Recognizer = null;
		let pressPlan = null;
		let mimeType = 'audio/webm';
		let errorShown = false; // a later "nothing" would only hide that error
		let deaf = false; // the recognizer died while the recorder runs: no partial draft is sent

		const setState = (value) => {
			if (opts.onState) opts.onState(value);
		};
		const report = (code) => {
			if (code === 'nothing' && errorShown) return;
			errorShown = true;
			if (opts.onError) opts.onError(code);
		};
		const recorderBusy = () => !!recorder || segments.length > 0 || pending.length > 0;

		function releaseMic() {
			if (micStream) {
				try {
					micStream.getTracks().forEach((track) => track.stop());
				} catch (e) {
					/* already gone */
				}
				if (opts.onStream) opts.onStream(null);
			}
			micStream = null;
		}

		function currentSession() {
			try {
				return typeof opts.session === 'function' ? String(opts.session() || '') : '';
			} catch (e) {
				return '';
			}
		}

		function audioName(blob) {
			if (/mp4/.test(blob.type)) return 'voice.m4a';
			return /ogg/.test(blob.type) ? 'voice.ogg' : 'voice.webm';
		}

		// One recorded segment heard by the server's ear; "" when it is too short or fails.
		function hear(blob) {
			if (!blob || blob.size < MIN_AUDIO_BYTES || discarded) return Promise.resolve('');
			const form = new FormData();
			form.append('file', blob, audioName(blob));
			form.append('lang', 'auto');
			form.append('draft', deaf ? '' : spoken);
			// A partner's chat is heard with the ear of that partner's own model.
			const session = currentSession();
			if (session) form.append('session', session);
			const abort = typeof AbortController !== 'undefined' ? new AbortController() : null;
			const deadline = abort
				? setTimeout(() => {
						try {
							abort.abort();
						} catch (e) {
							/* already settled */
						}
					}, STT_WAIT_MS)
				: 0;
			const request = {
				method: 'POST',
				body: form,
				credentials: 'same-origin',
				signal: abort ? abort.signal : undefined,
			};
			return fetch('/stt', request)
				.then((response) => response.json())
				.then(
					(reply) => {
						clearTimeout(deadline);
						return reply && reply.ok ? String(reply.text || '').trim() : '';
					},
					() => {
						clearTimeout(deadline);
						return '';
					},
				);
		}

		// Every segment heard in order, one at a time, the texts joined.
		function hearAll(blobs) {
			let joined = '';
			let chain = Promise.resolve();
			(blobs || []).forEach((blob) => {
				chain = chain
					.then(() => hear(blob))
					.then((heard) => {
						joined = joinText(joined, heard);
					});
			});
			return chain.then(() => joined);
		}

		function startRecorder(source) {
			const options = speechRecorderOptions();
			// A browser that rejects the options still records, at its own default.
			try {
				recorder = options ? new MediaRecorder(source, options) : new MediaRecorder(source);
			} catch (e) {
				recorder = new MediaRecorder(source);
			}
			mimeType = recorder.mimeType || mimeType;
			recorder.ondataavailable = (event) => {
				if (event.data && event.data.size) pending.push(event.data);
			};
			recorder.start();
		}

		// Opens the mic when the recorder (upload ear) or the caller's meter needs it.
		function openMicrophone(record, noMeter, quiet) {
			const devices = typeof navigator !== 'undefined' ? navigator.mediaDevices : null;
			if (!devices || !devices.getUserMedia) return Promise.resolve(false);
			const wantRecord = record && typeof MediaRecorder !== 'undefined';
			const wantMeter = !!opts.onStream && !noMeter;
			if (!wantRecord && !wantMeter) return Promise.resolve(false);
			return navigator.mediaDevices.getUserMedia({ audio: true }).then(
				(source) => {
					micStream = source;
					pending = [];
					if (wantMeter) opts.onStream(source);
					if (wantRecord) startRecorder(source);
					return true;
				},
				() => {
					if (wantRecord && !quiet) report('denied');
					return false;
				},
			);
		}

		// The recorder's chunks so far become one finished segment.
		function bankPending(from) {
			if (pending.length) {
				const type = (from && from.mimeType) || mimeType;
				segments.push(new Blob(pending, { type: type }));
			}
			pending = [];
		}

		function takeSegments() {
			const taken = segments;
			segments = [];
			return taken;
		}

		// Resolves to every segment of this run. A recorder the phone already stopped in the
		// background still gives up its audio.
		function stopRecording() {
			return new Promise((resolve) => {
				if (!recorder || recorder.state === 'inactive') {
					bankPending(recorder);
					recorder = null;
					releaseMic();
					resolve(takeSegments());
					return;
				}
				const stopping = recorder;
				let settled = false;
				const settle = () => {
					if (settled) return;
					settled = true;
					releaseMic();
					bankPending(stopping);
					resolve(takeSegments());
					recorder = null;
				};
				stopping.onstop = settle;
				// Some phones never send onstop: keep what was recorded instead of waiting forever.
				setTimeout(settle, END_WAIT_MS);
				try {
					stopping.stop();
				} catch (e) {
					settle();
				}
			});
		}

		// The model rewrites the sentence with the chat as context; `quick` when an ear heard it.
		function polish(sentence, quick) {
			if (!sentence || opts.polish === false) return Promise.resolve(sentence);
			let context = [];
			try {
				context = typeof opts.context === 'function' ? opts.context() || [] : [];
			} catch (e) {
				context = [];
			}
			return polishText(sentence, context, quick ? QUICK_POLISH_WAIT_MS : 0, quick);
		}

		function notifyHeard(kind) {
			try {
				if (opts.onHeard) opts.onHeard(kind);
			} catch (e) {
				/* a drawing error never stops the recording */
			}
		}

		function forgetVisibility() {
			if (typeof document !== 'undefined' && document.removeEventListener) {
				document.removeEventListener('visibilitychange', handleVisible);
			}
		}

		function conclude() {
			if (concluding) return;
			recognizerClosing = false;
			awaitingPage = false;
			forgetVisibility();
			const sent = earlyUpload;
			earlyUpload = null;
			const recorded = !!sent || recorderBusy();
			running = false;
			if (discarded || (!recorded && !spoken)) {
				stopRecording();
				// Nothing heard and nothing left to listen: say so rather than closing silently.
				if (!discarded && !spoken) report('nothing');
				setState('idle');
				return;
			}
			concluding = true;
			if (!toldBusy) setState('transcribing');
			toldBusy = true;
			if (!stoppedAt) stoppedAt = Date.now();
			// The upload stop() already started, else stop and upload now (a run that ended itself).
			let fromEar = sent;
			if (!fromEar) fromEar = recorded ? stopRecording().then(hearAll) : Promise.resolve('');
			fromEar
				.then((earText) => {
					debugLine('heard', stoppedAt);
					if (discarded) return '';
					// The ear's text when there is one (quick polish only), else the browser's words.
					const sentence = earText || spoken;
					return sentence ? polish(sentence, !!earText) : '';
				})
				.then((finalText) => {
					concluding = false;
					debugLine('ready', stoppedAt);
					if (discarded) return; // cancel() already reported idle
					if (!finalText) report('nothing');
					else if (opts.onText) opts.onText(finalText, true);
					setState('idle');
				});
		}

		function logResults(event) {
			if (!debugEnabled()) return;
			try {
				const shape = [];
				for (let i = 0; i < event.results.length; i++) {
					shape.push([event.results[i][0].transcript, !!event.results[i].isFinal]);
				}
				console.debug('[dictate] resultIndex=' + event.resultIndex, JSON.stringify(shape));
			} catch (x) {
				/* debug only */
			}
		}

		// One recognizer run. Browsers end runs on their own (silence, about a minute); until stop a
		// new run starts and carries on from the words heard so far.
		function listen(SpeechClass, carried, restarts) {
			const run = new SpeechClass();
			recognition = run;
			run.lang = recognitionLanguage();
			// iOS cannot hold a continuous session (it "records" forever with no text): one
			// utterance per run there.
			run.continuous = !isIOS();
			run.interimResults = true;
			const android = isAndroid();
			const startedAt = Date.now();
			let fatal = false;
			let interrupted = false;
			let quiet = false;
			const current = () => recognition === run && !discarded;
			run.onresult = (event) => {
				if (discarded || recognition !== run) return;
				logResults(event);
				// The whole list every time: earlier runs' words, then this run's text.
				spoken = joinText(carried, buildRun(event.results, android));
				notifyHeard('result');
				if (opts.onText) opts.onText(spoken, false);
			};
			// The recognizer's own sense of sound, for a wave when no mic stream can be measured.
			run.onsoundstart = run.onspeechstart = () => {
				if (current()) notifyHeard('sound');
			};
			run.onsoundend = run.onspeechend = () => {
				if (current()) notifyHeard('silence');
			};
			run.onerror = (event) => {
				const code = event && event.error;
				if (code === 'service-not-allowed') {
					fatal = true;
					report('service');
					return;
				}
				// Hidden page: the browser cut the run, the owner did nothing wrong.
				if (inBackground()) {
					interrupted = true;
					return;
				}
				if (code === 'not-allowed') {
					fatal = true;
					report('denied');
				} else if (event && code !== 'no-speech' && code !== 'aborted') {
					// A live recorder still hears everything: keep recording, without live text
					// and without a draft.
					fatal = true;
					deaf = !!(pressPlan && pressPlan.record && recorder);
					quiet = deaf;
					if (!quiet) report('failed');
				}
			};
			run.onend = () => {
				if (recognition !== run) return;
				recognition = null;
				const goingOn = running && !discarded;
				if (quiet && goingOn) return;
				if (goingOn && !fatal && !restartOrPark(SpeechClass, restarts, interrupted, startedAt)) {
					return;
				}
				conclude();
			};
			run.start();
		}

		// After a run ended on its own: false when it was restarted or parked, true to conclude.
		function restartOrPark(SpeechClass, restarts, interrupted, startedAt) {
			// Cut off in the background, or ended at once: wait for the page instead of looping.
			if (inBackground() && (interrupted || Date.now() - startedAt < 1000)) {
				awaitingPage = true;
				return false;
			}
			if (restarts >= MAX_RESTARTS) return true;
			try {
				listen(SpeechClass, spoken, restarts + 1);
				return false;
			} catch (x) {
				recognition = null;
				if (!inBackground()) return true;
				awaitingPage = true;
				return false;
			}
		}

		function watchVisibility() {
			if (typeof document !== 'undefined' && document.addEventListener) {
				document.removeEventListener('visibilitychange', handleVisible);
				document.addEventListener('visibilitychange', handleVisible);
			}
		}

		function speechOnlyFails() {
			recognition = null;
			running = false;
			report('failed');
			setState('idle');
		}

		function launch(ear, SpeechClass) {
			if (!running) return;
			const chosen = plan({
				phone: isPhone(),
				ear: ear,
				speech: !!SpeechClass,
				wantMeter: !!opts.onStream,
				mediaRecorder: typeof MediaRecorder !== 'undefined',
			});
			pressPlan = chosen;
			if (!chosen.speech && !chosen.record) {
				running = false;
				report('unsupported');
				setState('idle');
				return;
			}
			// Web Speech alone (a phone with no ear) starts right here, inside the tap.
			if (!chosen.record && !chosen.meter) {
				try {
					listen(SpeechClass, '', 0);
					setState('listening');
				} catch (x) {
					speechOnlyFails();
				}
				return;
			}
			openMicrophone(chosen.record, !chosen.meter).then(() => {
				if (!running) {
					stopRecording();
					return;
				}
				if (chosen.speech) {
					try {
						listen(SpeechClass, '', 0);
						setState('listening');
					} catch (x) {
						recognition = null;
						running = false;
						stopRecording();
						report('failed');
						setState('idle');
					}
				} else if (recorder) {
					setState('listening');
				} else {
					running = false;
					stopRecording();
					setState('idle');
				}
			});
		}

		function begin() {
			if (running || concluding || recognizerClosing) return;
			running = true;
			spoken = '';
			discarded = false;
			errorShown = false;
			deaf = false;
			segments = [];
			awaitingPage = false;
			pressPlan = null;
			earlyUpload = null;
			toldBusy = false;
			stoppedAt = 0;
			recognizerClosing = false;
			Recognizer = speechRecognizer();
			watchVisibility();
			// Use the known answer NOW, however old, so the mic opens inside the tap; the refresh is
			// for the next press. No answer yet means no ear: the browser's recognizer.
			launch(earKind || '', Recognizer);
			refreshEar();
		}

		function micAlive() {
			try {
				return !!micStream && micStream.getTracks().some((track) => track.readyState !== 'ended');
			} catch (e) {
				return false;
			}
		}

		function waitForStop(old) {
			return new Promise((released) => {
				if (!old || old.state === 'inactive') {
					released();
					return;
				}
				old.onstop = released;
				setTimeout(released, END_WAIT_MS);
				try {
					old.stop();
				} catch (e) {
					released();
				}
			});
		}

		// The phone stopped the recorder or cut the mic while away: bank that audio and go on
		// recording in a new segment.
		function reviveRecorder() {
			if (!pressPlan || !pressPlan.record || concluding) return;
			if (recorder && recorder.state !== 'inactive' && micAlive()) return;
			const old = recorder;
			recorder = null;
			// A recorder still running on a dead mic hands over its last audio before banking.
			waitForStop(old).then(() => {
				bankPending(old);
				if (!running || discarded || concluding) return;
				releaseMic();
				return openMicrophone(true, !pressPlan.meter, true).then(() => {
					if (!running || discarded) stopRecording();
				});
			});
		}

		// Back in front: carry on where the browser stopped, without a press.
		function handleVisible() {
			if (inBackground() || !running || discarded || concluding) return;
			reviveRecorder();
			if (!awaitingPage || !Recognizer || recognition) return;
			awaitingPage = false;
			try {
				listen(Recognizer, spoken, 0);
			} catch (x) {
				recognition = null;
				running = false;
				conclude();
			}
		}

		function abandon(run) {
			recognition = null;
			run.onend = null;
			try {
				run.abort();
			} catch (e) {
				/* already closed */
			}
		}

		function requestStop() {
			if (!running) {
				// A second press while the browser still owes onend forces the end.
				if (recognition && !concluding) {
					abandon(recognition);
					conclude();
				}
				return;
			}
			running = false;
			stoppedAt = Date.now();
			if (!recognition) {
				conclude();
				return;
			}
			const run = recognition;
			try {
				run.stop();
			} catch (e) {
				recognition = null;
				conclude();
				return;
			}
			// Closing the recognizer can take up to END_WAIT_MS. Meanwhile the bar already says
			// "transcribing" and the audio is already on its way; conclude() picks both up.
			toldBusy = true;
			recognizerClosing = true;
			setState('transcribing');
			if (recorderBusy()) earlyUpload = stopRecording().then(hearAll);
			// iOS sometimes never answers stop() with onend: end the run here, keeping its words.
			setTimeout(() => {
				if (recognition !== run) return;
				abandon(run);
				conclude();
			}, END_WAIT_MS);
		}

		// Throws everything away: onText gets nothing more and no audio is uploaded.
		function discard() {
			// A stopped run still waiting for its last result counts as live.
			if (!running && !concluding && !recognition) return;
			discarded = true;
			running = false;
			// The pending upload sees `discarded` and drops its text; the bar closes right away.
			if (concluding) {
				setState('idle');
				return;
			}
			if (recognition) abandon(recognition);
			conclude();
		}

		return {
			start: begin,
			stop: requestStop,
			cancel: discard,
			active: () => running,
			busy: () => concluding || recognizerClosing,
		};
	}

	const settleWith = (raw) => Promise.resolve(raw);

	// The whole recording rewritten by the server (POST /stt/fix with `final`, see
	// server/transcript_fix.py): what the owner meant, in context. `context` holds a few recent chat
	// messages. Failure, an odd answer or no answer in time returns the words unchanged. Shared by
	// every chat screen's mic.
	function polishText(textIn, context, waitMs, quick) {
		const raw = text(textIn);
		if (!raw.trim() || typeof fetch !== 'function') return settleWith(raw);
		const abort = typeof AbortController !== 'undefined' ? new AbortController() : null;
		let timer = 0;
		let timedOut = false;
		const fallback = new Promise((resolve) => {
			timer = setTimeout(() => {
				timedOut = true;
				try {
					if (abort) abort.abort();
				} catch (e) {
					/* already settled */
				}
				resolve(raw);
			}, waitMs || POLISH_WAIT_MS);
		});
		const body = {
			text: raw,
			final: true,
			quick: !!quick,
			context: (context || []).slice(-CONTEXT_MESSAGES),
		};
		let request;
		try {
			request = fetch('/stt/fix', {
				method: 'POST',
				credentials: 'same-origin',
				signal: abort ? abort.signal : undefined,
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify(body),
			});
		} catch (e) {
			clearTimeout(timer);
			return settleWith(raw);
		}
		const rewritten = Promise.resolve(request)
			.then((response) => response.json())
			.then(
				(reply) => {
					clearTimeout(timer);
					const usable = !timedOut && reply && reply.ok && reply.text;
					return usable ? String(reply.text) : raw;
				},
				() => {
					clearTimeout(timer);
					return raw;
				},
			);
		return Promise.race([rewritten, fallback]);
	}

	// The last `count` (default 4) messages of a chat as plain text, oldest first, each cut to 300
	// characters, for the rewrite's context. `root` is the message list, `selector` matches one
	// message's text. Pure apart from DOM reads.
	function recentMessages(root, selector, count) {
		const messages = [];
		try {
			if (!root || !root.querySelectorAll) return messages;
			const nodes = root.querySelectorAll(selector);
			const from = Math.max(0, nodes.length - (count || 4));
			for (let i = from; i < nodes.length; i++) {
				const content = String(nodes[i].innerText || nodes[i].textContent || '')
					.replace(/\s+/g, ' ')
					.trim();
				if (!content) continue;
				messages.push(content.length > 300 ? content.slice(0, 300) + '...' : content);
			}
		} catch (e) {
			return messages;
		}
		return messages;
	}

	// The i18n key of the "nothing heard" note. A phone with no ear ran the browser's recognizer,
	// which an iPhone app often cannot use, so its note explains how to get a listening model.
	// `nav` and `ear` are injectable for tests.
	const nothingKey = (nav, ear) => {
		const kind = ear === undefined ? earKind : ear;
		return isPhone(nav) && kind !== 'upload' ? 'dict.nothing_phone' : 'dict.nothing';
	};

	const api = {
		create: create,
		joinText: joinText,
		buildRun: buildRun,
		polishText: polishText,
		recentMessages: recentMessages,
		isPhoneUA: isPhoneUA,
		plan: plan,
		isPhone: isPhone,
		isIOS: isIOS,
		isAndroid: isAndroid,
		recorderOptions: speechRecorderOptions,
		nothingKey: nothingKey,
		// The ear the last press found: "upload", "" (browser text only) or null.
		ear: () => earKind,
		warm: fetchEar,
	};
	if (typeof window !== 'undefined') window.NaotaDictate = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
