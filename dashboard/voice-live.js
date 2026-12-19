/* voice-live.js: the browser half of a Live voice call (Voice V2, Live tier, voice-call-spec appendix A5).

   A WebSocket to /ws/voice-live carries the mic up as PCM16 mono 16 kHz and brings Naota's voice back as
   PCM16 mono 24 kHz, played back to back. The server is the one talking to the provider (Gemini Live,
   OpenAI Realtime), so nothing here knows or cares which provider it is: that choice lives in Settings.

   JSON frames in: ready | interrupted (drop the playback queue at once: the owner cut in) | transcript
   (role, text, final) | tool (name, status) | tool_result | turn_done | reconnected | error. Binary frames
   are audio. JSON frames out: text | ask | context (the page context, only when it changes) | played (how
   many ms were heard before a cut, so the server trims its context to what was really heard) | stop.

   Mic capture runs in an AudioWorklet (voice-live-worklet.js) on the audio thread, so a busy page cannot
   stall the stream. Without AudioWorklet it falls back to a ScriptProcessorNode. Either way the frames are
   the same: PCM16 16 kHz, one per 4096 input frames.

   ChatGPT Live (voice-call-spec 3.4): a `ready` frame with transport "webrtc" means no PCM at all. The
   browser builds an RTCPeerConnection carrying the mic track plus the "oai-events" data channel (an offer
   without it is refused), sends the offer in a webrtc_offer frame, takes the webrtc_answer and then talks
   to OpenAI directly; Naota's voice is the remote track. onReady fires only once that handshake is done,
   because text sent earlier (the wake phrase) would reach no session.

   One call keeps one set of audio parts. After 30 quiet seconds the call closes the provider and waits
   (app.js tickVoiceFocus) until the next real sentence reopens it. That reopening happens outside any
   press, and an iPhone only lets audio run when a press started it: brand new AudioContexts stayed
   suspended, the model heard nothing and Naota made no sound. So stop() only suspends the two contexts and
   keeps the remote <audio> element (all unlocked by the press that started the call) for the next session
   to reuse. unlock() belongs inside a press; release() closes everything at hang-up.

   The mic and speaker come from Settings > Voice (audio-devices.js): openMic() opens the chosen mic, and
   the chosen speaker is applied to the playback context (PCM path) and to the remote <audio> element
   (WebRTC path), again whenever the choice changes. No em dash characters in this file. */
(function () {
	'use strict';

	var IN_RATE = 16000,
		OUT_RATE = 24000;
	var CAPTURE_MODULE = '/static/voice-live-worklet.js?v=1';
	// The same 10 ms silent WAV that voice.js plays to unlockAudio its own element (_moKhoaAudioIOS).
	var SILENT_WAV =
		'data:audio/wav;base64,UklGRsQAAABXQVZFZm10IBAAAAABAAEAQB8AAIA+AAACABAAZGF0Ya' +
		'A'.repeat(218);
	var MIC_OPTIONS = {
		echoCancellation: true,
		noiseSuppression: true,
		autoGainControl: true,
		channelCount: 1,
	};
	// On WebRTC "Naota is speaking" is read from the remote track's level, sampled every
	// LEVEL_POLL_MS: above this RMS is speech, and speech ends after this long below it.
	var PEER_LOUD_RMS = 0.01,
		PEER_QUIET_AFTER_MS = 400,
		LEVEL_POLL_MS = 50;

	// Callbacks and settings handed to start().
	var cfg = {};
	// Kept for the whole call (made inside a press when possible), until hangUp().
	var micCtx = null,
		speakerCtx = null,
		remoteEl = null,
		workletLoading = null; // addModule of the CURRENT micCtx: a processor registers once per context
	// One session of the call.
	var liveSocket = null,
		pcmWs = null,
		micStream = null,
		micSource = null,
		captureNode = null,
		workletUsable = null; // Promise<boolean>: the capture worklet is loaded
	var sessionNo = 0,
		pendingStart = null,
		abortOpen = null,
		live = false,
		micMuted = false,
		lastCtx = '';
	// PCM playback: the scheduled buffers, where the next one starts, and the current utterance.
	var queued = [],
		queueEnd = 0,
		scheduledMs = 0,
		utteranceStart = 0,
		utterChunks = [],
		freshUtterance = true,
		reportedSpeaking = false,
		speakPoll = null;
	// WebRTC (ChatGPT Live). With cfg.deferMic the handshake finishes before the mic is held: the
	// browser's recognizer is still hearing the end of the wake phrase and a phone lets only one side hold
	// the mic, so joinMic() adds it later through micSender.
	var peer = null,
		onWebRtc = false,
		micSender = null,
		remotePlaying = null,
		remoteNode = null,
		levelPoll = null,
		peerSpeaking = false,
		lastLoudAt = 0,
		onAnswer = null;

	// Runs a step whose failure must never break the call (a closed context, a gone element...).
	function quietly(step, onFailure) {
		try {
			return step();
		} catch (e) {
			return onFailure ? onFailure(e) : undefined;
		}
	}

	function notify(name, ...args) {
		var handler = cfg[name];
		if (typeof handler === 'function') quietly(() => handler(...args));
	}

	function micError(e) {
		return 'mic:' + ((e && e.name) || 'error');
	}

	function stopTracks(media) {
		media.getTracks().forEach((track) => track.stop());
	}

	// A mic that arrived for a session already gone: let it go. Always false.
	function discardStream(media) {
		stopTracks(media);
		return false;
	}

	function socketOpen() {
		return !!liveSocket && liveSocket.readyState === WebSocket.OPEN;
	}

	function sendJson(frame) {
		if (socketOpen()) quietly(() => liveSocket.send(JSON.stringify(frame)));
	}

	// Sample conversion ---------------------------------------------------------------------------

	function toPcm16(f32) {
		var pcm = new Int16Array(f32.length);
		f32.forEach((sample, at) => {
			var clipped = Math.max(-1, Math.min(1, sample));
			pcm[at] = clipped < 0 ? clipped * 0x8000 : clipped * 0x7fff;
		});
		return pcm;
	}

	// Safari may refuse a 16 kHz context: keep every n-th sample to get down to 16 kHz.
	function resampleTo(samples, fromRate, toRate) {
		if (fromRate === toRate) return samples;
		var step = fromRate / toRate;
		var picked = new Float32Array(Math.floor(samples.length / step));
		for (var k = 0; k < picked.length; k++) picked[k] = samples[Math.floor(k * step)];
		return picked;
	}

	// PCM playback ---------------------------------------------------------------------------------

	function dropFromQueue(voice) {
		var spot = queued.indexOf(voice);
		if (spot >= 0) queued.splice(spot, 1);
		refreshSpeaking();
	}

	function schedulePcm(raw) {
		var pcm = new Int16Array(raw);
		if (!speakerCtx || !pcm.length) return;
		var chunkBuffer = speakerCtx.createBuffer(1, pcm.length, OUT_RATE);
		chunkBuffer.getChannelData(0).set(Float32Array.from(pcm, (value) => value / 0x8000));
		var voice = speakerCtx.createBufferSource();
		voice.buffer = chunkBuffer;
		voice.connect(speakerCtx.destination);
		var startAt = Math.max(speakerCtx.currentTime + 0.02, queueEnd);
		if (freshUtterance) {
			utteranceStart = startAt;
			utterChunks = [];
			freshUtterance = false;
		}
		utterChunks.push({ at: startAt, duration: chunkBuffer.duration });
		voice.start(startAt);
		queueEnd = startAt + chunkBuffer.duration;
		scheduledMs += chunkBuffer.duration * 1000;
		queued.push(voice);
		voice.onended = () => dropFromQueue(voice);
		refreshSpeaking();
	}

	// V3: playback progress since the last resetProgress (app.js calls it after drawing a bubble): the ms
	// scheduled so far and the ms that really came out of the speaker. The bubble reveals its text at that
	// pace, since the provider's transcript runs well ahead of the voice.
	function playbackProgress() {
		// On WebRTC the words arrive together with the voice, so everything that came is shown.
		if (onWebRtc) return { played: 1, total: 1 };
		var waiting = speakerCtx && queued.length;
		var ahead = waiting ? Math.max(0, (queueEnd - speakerCtx.currentTime) * 1000) : 0;
		return { played: Math.max(0, Math.round(scheduledMs - ahead)), total: Math.round(scheduledMs) };
	}

	function restartProgress() {
		scheduledMs = 0;
	}

	// Milliseconds of the current utterance that really played (0 before any). Gaps while buffering and
	// time after the audio ended do not count: only the scheduled chunks do, each up to its own length.
	function heardSoFarMs() {
		if (!speakerCtx || !utteranceStart) return 0;
		var clock = speakerCtx.currentTime;
		var heard = (chunk) => Math.max(0, Math.min(chunk.duration, clock - chunk.at));
		return Math.round(utterChunks.reduce((sum, chunk) => sum + heard(chunk), 0) * 1000);
	}

	function dropPlayback() {
		queued.splice(0).forEach((voice) => quietly(() => voice.stop()));
		queueEnd = 0;
		utteranceStart = 0;
		scheduledMs = 0;
		utterChunks = [];
		freshUtterance = true;
		refreshSpeaking();
	}

	// "Naota is speaking" follows the real playback queue; no other signal can be trusted for it.
	function refreshSpeaking() {
		clearTimeout(speakPoll);
		var busy = queued.length > 0;
		if (busy !== reportedSpeaking) {
			reportedSpeaking = busy;
			notify(busy ? 'onSpeakStart' : 'onSpeakEnd');
		}
		if (busy) speakPoll = setTimeout(refreshSpeaking, 250);
	}

	// Audio parts of the call --------------------------------------------------------------------

	function makeContexts() {
		var Ctx = window.AudioContext || window.webkitAudioContext;
		if (!micCtx || micCtx.state === 'closed') {
			// Some browsers reject a fixed rate; their default rate is resampled on capture.
			micCtx = quietly(() => new Ctx({ sampleRate: IN_RATE })) || new Ctx();
			workletLoading = null;
		}
		if (!speakerCtx || speakerCtx.state === 'closed') {
			speakerCtx = new Ctx({ sampleRate: OUT_RATE });
			routeToSpeaker(speakerCtx);
		}
		return speakerCtx;
	}

	function wake(ctx) {
		ctx.resume().catch(() => {});
	}

	function suspendQuietly(ctx) {
		quietly(() => ctx && ctx.suspend && ctx.suspend().catch(() => {}));
	}

	function closeQuietly(ctx) {
		quietly(() => ctx && ctx.close().catch(() => {}));
	}

	// The speaker chosen in Settings > Voice (audio-devices.js), or the default when none is chosen or it
	// is gone.
	function routeToSpeaker(target) {
		quietly(() => {
			var devices = window.NaotaAudioDevices;
			if (devices && devices.applySpeaker) devices.applySpeaker(target);
		});
	}

	function onDevicesChanged(e) {
		var detail = (e && e.detail) || null;
		if (detail && detail.kind !== 'speaker') return;
		if (speakerCtx && speakerCtx.state !== 'closed') routeToSpeaker(speakerCtx);
		if (remoteEl) routeToSpeaker(remoteEl);
	}
	quietly(() => window.addEventListener('naota:audio-devices', onDevicesChanged));

	function remoteElement() {
		if (remoteEl) return remoteEl;
		remoteEl = new Audio();
		remoteEl.autoplay = true;
		quietly(() => remoteEl.setAttribute('playsinline', ''));
		routeToSpeaker(remoteEl);
		return remoteEl;
	}

	// Call INSIDE the press that starts or resumes a call: it makes and wakes both contexts and plays a
	// silent sound on the remote <audio> element, so a session opened later without a press (resuming
	// after the wait) can still make sound.
	function unlockAudio() {
		quietly(() => {
			makeContexts();
			wake(micCtx);
			wake(speakerCtx);
		});
		quietly(() => {
			var el = remoteElement();
			if (el.srcObject) return;
			el.src = SILENT_WAV;
			var playing = el.play();
			if (playing && playing.catch) playing.catch(() => {});
		});
	}

	function openMic() {
		// The mic chosen in Settings > Voice, or the default when it is gone.
		var devices = window.NaotaAudioDevices;
		if (devices && devices.getMic) return devices.getMic(MIC_OPTIONS);
		var media = navigator.mediaDevices;
		return media.getUserMedia({ audio: MIC_OPTIONS });
	}

	function loadWorklet(ctx) {
		if (!ctx.audioWorklet || !window.AudioWorkletNode) return Promise.resolve(false);
		return ctx.audioWorklet.addModule(CAPTURE_MODULE).then(
			() => true,
			() => false,
		);
	}

	// WebRTC path ----------------------------------------------------------------------------------

	function markPeerSpeaking(speaking) {
		if (speaking === peerSpeaking) return;
		peerSpeaking = speaking;
		notify(speaking ? 'onSpeakStart' : 'onSpeakEnd');
	}

	function watchPeerLevel(remote, id) {
		remoteNode = speakerCtx.createMediaStreamSource(remote);
		var meter = speakerCtx.createAnalyser();
		meter.fftSize = 512;
		remoteNode.connect(meter);
		var frame = new Float32Array(meter.fftSize);
		clearInterval(levelPoll);
		levelPoll = setInterval(() => {
			if (id !== sessionNo) return;
			meter.getFloatTimeDomainData(frame);
			var energy = 0;
			frame.forEach((value) => {
				energy += value * value;
			});
			var stamp = Date.now();
			if (Math.sqrt(energy / frame.length) > PEER_LOUD_RMS) {
				lastLoudAt = stamp;
				markPeerSpeaking(true);
			} else if (peerSpeaking && stamp - lastLoudAt > PEER_QUIET_AFTER_MS) {
				markPeerSpeaking(false);
			}
		}, LEVEL_POLL_MS);
	}

	// iOS may block playback outside a press: route the remote voice through the playback context the
	// mic press unlocked instead.
	function playThroughContext() {
		quietly(() => remoteNode && speakerCtx && remoteNode.connect(speakerCtx.destination));
	}

	function hookRemoteStream(remote, id) {
		if (id !== sessionNo) return;
		quietly(() => {
			remotePlaying = remoteElement();
			remotePlaying.srcObject = remote;
			var playing = remotePlaying.play();
			if (playing && playing.catch) playing.catch(playThroughContext);
		});
		quietly(() => watchPeerLevel(remote, id));
	}

	function iceGathered(conn, limitMs) {
		return new Promise((resolve) => {
			if (conn.iceGatheringState === 'complete') return resolve();
			var guard = setTimeout(resolve, limitMs);
			conn.onicegatheringstatechange = function onGatheringChange() {
				if (conn.iceGatheringState !== 'complete') return;
				clearTimeout(guard);
				resolve();
			};
		});
	}

	function awaitAnswer(offerSdp) {
		return new Promise((resolve) => {
			var settle = (sdp) => {
				clearTimeout(guard);
				onAnswer = null;
				resolve(sdp);
			};
			var guard = setTimeout(() => settle(null), 35000);
			onAnswer = settle;
			sendJson({ type: 'webrtc_offer', sdp: offerSdp });
		});
	}

	async function negotiatePeer(id) {
		try {
			var conn = (peer = new RTCPeerConnection());
			var lane = conn.addTransceiver('audio', { direction: 'sendrecv' });
			micSender = lane.sender;
			if (micStream) await lane.sender.replaceTrack(micStream.getAudioTracks()[0]);
			conn.createDataChannel('oai-events');
			conn.ontrack = onRemoteTrack;
			conn.onconnectionstatechange = onStateChange;
			await conn.setLocalDescription(await conn.createOffer());
			await iceGathered(conn, 3000);
			if (id !== sessionNo) return false;
			var answerSdp = await awaitAnswer(conn.localDescription.sdp);
			if (id !== sessionNo || !answerSdp) return false;
			return await conn.setRemoteDescription({ type: 'answer', sdp: answerSdp }).then(() => true);
		} catch (e) {
			return false;
		}
		function onRemoteTrack(e) {
			var remote = e.streams && e.streams[0] ? e.streams[0] : new MediaStream([e.track]);
			hookRemoteStream(remote, id);
		}
		function onStateChange() {
			if (id === sessionNo && peer === conn && conn.connectionState === 'failed') {
				failSession('webrtc', false);
			}
		}
	}

	function closePeer() {
		if (onAnswer) onAnswer(null);
		clearInterval(levelPoll);
		levelPoll = null;
		var closing = peer;
		peer = null;
		micSender = null;
		quietly(() => {
			if (!closing) return;
			closing.ontrack = closing.onconnectionstatechange = null;
			closing.close();
		});
		// remoteEl itself stays: a press unlocked it and the next session plays through it.
		var element = remotePlaying;
		remotePlaying = null;
		quietly(() => {
			if (!element) return;
			element.pause();
			element.srcObject = null;
		});
		var node = remoteNode;
		remoteNode = null;
		quietly(() => node && node.disconnect());
		if (peerSpeaking) markPeerSpeaking(false);
		onWebRtc = false;
	}

	// PCM path: the mic goes up through the server's WebSocket --------------------------------------

	function sendCapture(payload, canSend, socket) {
		if (canSend())
			quietly(
				() => liveSocket.send(payload),
				(e) => socket.onerror(e),
			);
	}

	function captureWithWorklet(canSend, socket) {
		var built = quietly(() => {
			micSource = micCtx.createMediaStreamSource(micStream);
			captureNode = new window.AudioWorkletNode(micCtx, 'naota-mic', {
				numberOfInputs: 1,
				numberOfOutputs: 0,
				channelCount: 1,
			});
			captureNode.port.onmessage = (ev) => sendCapture(ev.data, canSend, socket);
			micSource.connect(captureNode);
			return captureNode;
		});
		if (built) return built;
		// The ScriptProcessor path takes over.
		var source = micSource;
		micSource = captureNode = null;
		quietly(() => source && source.disconnect());
		return null;
	}

	function captureWithScriptProcessor(canSend, socket) {
		micSource = micCtx.createMediaStreamSource(micStream);
		captureNode = micCtx.createScriptProcessor(4096, 1, 1);
		captureNode.onaudioprocess = onMicBlock;
		micSource.connect(captureNode);
		captureNode.connect(micCtx.destination); // Chrome only runs onaudioprocess on a wired node
		return captureNode;
		function onMicBlock(ev) {
			if (!canSend()) return;
			var f32 = resampleTo(ev.inputBuffer.getChannelData(0), micCtx.sampleRate, IN_RATE);
			sendCapture(toPcm16(f32).buffer, canSend, socket);
		}
	}

	async function streamPcm(id) {
		var socket = pcmWs;
		// workletUsable never rejects: loadWorklet turns a failed load into false.
		var useWorklet = await (workletUsable || Promise.resolve(false));
		if (id !== sessionNo || !micCtx || !micStream) return false;
		var canSend = () =>
			id === sessionNo && liveSocket === socket && socket.readyState === WebSocket.OPEN;
		var capturing = useWorklet && captureWithWorklet(canSend, socket);
		return Boolean(capturing || quietly(() => captureWithScriptProcessor(canSend, socket)));
	}

	function releaseCapture() {
		var node = captureNode,
			source = micSource,
			media = micStream;
		captureNode = micSource = micStream = pcmWs = workletUsable = null;
		quietly(() => {
			if (node) {
				if (node.port) {
					node.port.onmessage = null;
					node.port.postMessage('stop');
				}
				node.disconnect();
				node.onaudioprocess = null;
			}
			if (source) source.disconnect();
		});
		quietly(() => media && stopTracks(media));
	}

	// One session --------------------------------------------------------------------------------

	function liveSocketUrl() {
		var sid = '',
			brain = 'brain',
			language = 'vi-VN';
		quietly(() => {
			sid = (cfg.sessionId && cfg.sessionId()) || '';
			brain = (cfg.brain && cfg.brain()) || 'brain';
		});
		quietly(() => {
			var chosen = typeof cfg.language === 'function' ? cfg.language() : cfg.language;
			language = chosen || 'vi-VN';
		});
		var query = [
			'session_id=' + encodeURIComponent(sid),
			'brain=' + encodeURIComponent(brain),
			'lang=' + encodeURIComponent(language),
		].join('&');
		var scheme = location.protocol === 'https:' ? 'wss://' : 'ws://';
		return scheme + location.host + '/ws/voice-live?' + query;
	}

	// Frames that only pass something on, by type.
	var FORWARDED = Object.assign(Object.create(null), {
		webrtc_answer: (d) => onAnswer && onAnswer(String(d.sdp || '')),
		tool_result: (d) => notify('onToolResult', d.name || '', d.text || ''),
		transcript: (d) => notify('onTranscript', d.role, d.text || '', !!d.final),
		tool: (d) => notify('onTool', d.name, d.status),
		turn_done: () => {
			freshUtterance = true;
			notify('onTurnDone');
		},
		reconnected: () => notify('onReconnected'),
	});

	// An error while the answer is awaited (old Codex, a plan without realtime...) is reported once and
	// ends that wait. One before `ready` (the server refused this path) ends that wait now instead of
	// after 25 seconds. `code` "quota" (the ChatGPT plan ran out) or "use_basic" (no Live path now) makes
	// the page switch path.
	function onServerError(d, handshake) {
		if (onAnswer) {
			handshake.errorShown = true;
			onAnswer(null);
		}
		if (handshake.waiter) {
			handshake.errorShown = true;
			handshake.waiter(null);
		}
		notify('onError', d.message || 'error', d.code || '');
	}

	// handshake: {ready, waiter, errorShown} of the session this socket belongs to.
	function onFrame(data, handshake) {
		if (data instanceof ArrayBuffer) return schedulePcm(data);
		var d = quietly(() => JSON.parse(data));
		if (!d) return;
		if (d.type === 'interrupted') {
			var heardMs = heardSoFarMs(); // measured before the flush wipes the marker
			dropPlayback();
			sendJson({ type: 'played', ms: heardMs });
			notify('onInterrupted', heardMs);
		} else if (d.type === 'ready') {
			// The first ready frame picks the audio path; on WebRTC onReady waits for the handshake.
			if (!handshake.ready) {
				handshake.ready = d;
				if (handshake.waiter) handshake.waiter(d);
			}
			if (d.transport !== 'webrtc' || live) notify('onReady', d);
		} else if (d.type === 'error') {
			onServerError(d, handshake);
		} else if (FORWARDED[d.type]) {
			FORWARDED[d.type](d);
		}
	}

	// Ends the session, then tells the page each of `events` (name, or [name, ...args]). Always false.
	function endWith(...events) {
		endSession();
		events.forEach((event) => (Array.isArray(event) ? notify(...event) : notify(event)));
		return false;
	}

	function abandon(code) {
		return endWith(['onError', code]);
	}

	function failSession(code, alreadyShown) {
		return alreadyShown ? endWith('onClosed') : endWith(['onError', code], 'onClosed');
	}

	function resumeWithin(limitMs) {
		var both = Promise.all([micCtx.resume(), speakerCtx.resume()]);
		return Promise.race([both, new Promise((resolve) => setTimeout(resolve, limitMs))]);
	}

	function waitForOpen(socket, current) {
		return new Promise((resolve) => {
			var guard;
			var settle = (ok) => {
				clearTimeout(guard);
				abortOpen = null;
				resolve(ok);
			};
			abortOpen = () => settle(false);
			socket.onopen = () => current() && settle(true);
			guard = setTimeout(() => settle(false), 4000);
		});
	}

	// Waits for ready: the server is bringing the provider up (the first ChatGPT Live call also has to
	// boot the Codex app-server).
	function waitForReady(handshake) {
		return new Promise((resolve) => {
			var settle = (frame) => {
				clearTimeout(guard);
				handshake.waiter = null;
				resolve(frame);
			};
			var guard = setTimeout(() => settle(null), 25000);
			handshake.waiter = settle;
		});
	}

	function becameLive(ready) {
		live = true;
		notify('onStarted');
		if (ready) notify('onReady', ready);
		return live;
	}

	async function openSession(id) {
		// Make the contexts while still inside the mic press, before awaiting the mic permission.
		if (!quietly(makeContexts)) return abandon('audio');
		wake(micCtx);
		wake(speakerCtx);
		// Load the capture worklet while the permission prompt is open; a failure means the fallback. Only
		// once per context: adding it again to a reused context registers the processor twice and fails.
		workletUsable =
			quietly(() => (workletLoading = workletLoading || loadWorklet(micCtx))) ||
			Promise.resolve(false);
		if (!cfg.deferMic) {
			try {
				var acquired = await openMic();
				if (id !== sessionNo) return discardStream(acquired);
				micStream = acquired;
			} catch (e) {
				return id === sessionNo && abandon(micError(e));
			}
		}
		// An automatic reopen (the owner started talking) is in no press, and on an iPhone resume() can
		// then hang forever. Wait at most a second: WebRTC plays through the <audio> element anyway.
		try {
			await resumeWithin(1000);
		} catch (e) {}
		if (id !== sessionNo) return false;
		var socket = quietly(() => (liveSocket = new WebSocket(liveSocketUrl())));
		if (!socket) return abandon('liveSocket');
		var handshake = { ready: null, waiter: null, errorShown: false };
		var current = () => id === sessionNo && liveSocket === socket;
		socket.binaryType = 'arraybuffer';
		socket.onmessage = (e) => current() && onFrame(e.data, handshake);
		socket.onclose = () => current() && endWith('onClosed');
		socket.onerror = () => current() && failSession('liveSocket', false);
		var opened = await waitForOpen(socket, current);
		if (id !== sessionNo) return false;
		if (!opened || socket.readyState !== WebSocket.OPEN) return failSession('liveSocket', false);
		var ready = handshake.ready || (await waitForReady(handshake));
		if (id !== sessionNo) return false;
		if (!ready) return failSession('liveSocket', handshake.errorShown);
		if (ready.transport === 'webrtc') {
			onWebRtc = true;
			var shook = await negotiatePeer(id);
			if (id !== sessionNo) return false;
			return shook ? becameLive(ready) : failSession('webrtc', handshake.errorShown);
		}
		pcmWs = socket;
		if (!micStream || (await streamPcm(id))) return becameLive(null);
		return id === sessionNo && abandon('audio');
	}

	// Public controls ------------------------------------------------------------------------------

	function beginCall(options) {
		if (live) return Promise.resolve(true);
		if (pendingStart) return pendingStart;
		cfg = options || {};
		var attempt = openSession(++sessionNo);
		pendingStart = attempt;
		attempt.then(() => {
			if (pendingStart === attempt) pendingStart = null;
		});
		return attempt;
	}

	// Adds the mic to a session opened early (cfg.deferMic), once the browser's recognizer let it go.
	async function joinMic() {
		if (micStream) return true;
		var id = sessionNo;
		try {
			var acquired = await openMic();
			if (id !== sessionNo) return discardStream(acquired);
			micStream = acquired;
			if (micMuted) setTracksEnabled(false);
			if (onWebRtc) {
				var track = micStream.getAudioTracks()[0];
				return Boolean(micSender) && (await micSender.replaceTrack(track).then(() => true));
			}
			if (await streamPcm(id)) return true;
			return id === sessionNo && abandon('audio');
		} catch (e) {
			return id === sessionNo && endWith(['onError', micError(e)], 'onClosed');
		}
	}

	function sendTypedText(text) {
		if (!text) return;
		sendJson({ type: 'text', text: String(text) });
	}

	// A message with files typed during the call: the route runs ONE brain turn on it and the Live model
	// only reads the answer aloud, so the dashboard opens no chat turn of its own (or two voices would
	// answer). False when the socket is not open, so the caller sends it the ordinary way.
	function askWithFiles(text, display, files) {
		if (!text || !socketOpen()) return false;
		var frame = {
			type: 'ask',
			text: String(text),
			display: String(display || ''),
			files: (files || []).map(String),
		};
		var sent = false;
		quietly(() => {
			liveSocket.send(JSON.stringify(frame));
			sent = true;
		});
		return sent;
	}

	// The page context (open page, selected text) goes only when it CHANGES; empty is a state too.
	function sendPageContext(text) {
		var latest = String(text || '');
		if (latest === lastCtx || !socketOpen()) return false;
		lastCtx = latest;
		sendJson({ type: 'context', text: latest });
		return true;
	}

	function setTracksEnabled(enabled) {
		micStream.getAudioTracks().forEach((track) => {
			track.enabled = enabled;
		});
	}

	// Mute in the middle of a call: the track stays alive (unmuting is instant), it just sends silence.
	// Works on both paths.
	function setMicMuted(value) {
		micMuted = Boolean(value);
		quietly(() => micStream && setTracksEnabled(!micMuted));
		return micMuted;
	}

	function closeSocket() {
		var old = liveSocket;
		liveSocket = null;
		quietly(() => {
			if (!old) return;
			old.onopen = old.onmessage = old.onclose = old.onerror = null;
			old.close();
		});
	}

	function endSession() {
		sessionNo++;
		pendingStart = null;
		if (abortOpen) abortOpen();
		live = false;
		closePeer();
		micMuted = false;
		dropPlayback();
		sendJson({ type: 'stop' });
		closeSocket();
		lastCtx = '';
		utteranceStart = 0;
		releaseCapture();
		// Suspend, never close: a context a press made can resume later without one, a new one cannot
		// (iPhone).
		suspendQuietly(micCtx);
		suspendQuietly(speakerCtx);
		notify('onStopped');
	}

	// Hang-up: end the session and let go of the contexts and the remote element.
	function hangUp() {
		if (live || pendingStart || liveSocket) endSession(); // tatLive usually stopped it already: one onStopped is enough
		closeQuietly(micCtx);
		closeQuietly(speakerCtx);
		micCtx = speakerCtx = workletLoading = null;
		var element = remoteEl;
		remoteEl = null;
		quietly(() => {
			if (!element) return;
			element.pause();
			element.srcObject = null;
			element.removeAttribute('src');
		});
	}

	window.NaotaVoiceLive = {
		start: beginCall,
		stop: endSession,
		unlock: unlockAudio,
		release: hangUp,
		sendText: sendTypedText,
		sendContext: sendPageContext,
		ask: askWithFiles,
		attachMic: joinMic,
		hasMic: () => !!micStream,
		playedMs: heardSoFarMs,
		progress: playbackProgress,
		resetProgress: restartProgress,
		setMuted: setMicMuted,
		isMuted: () => micMuted,
		isOn: () => live,
		transport: () => (onWebRtc ? 'webrtc' : 'pcm'),
		isSpeaking: () => (onWebRtc ? peerSpeaking : queued.length > 0),
	};
})();
