// Build the socket host from the page location so another device or a changed
// port still works; localhost is never hardcoded.
const SOCKET_ORIGIN = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}`;
const SOCKET_URL = `${SOCKET_ORIGIN}/ws`;
let chatSocket = null;
// Shared no-op for promises whose failure does not matter.
const ignoreError = () => {};
let isBusyTurn = false; // true when the chat on screen has a turn running (from turns[activeSid])
let turnWasCancelled = false; // kept only for compatibility, unused now
// Several chats can stream at once: each session keeps its own stream state,
// routed by session_id. Starting a new chat leaves a running one alive in the
// background, saving itself; reopen it from History to keep watching.
const turns = {}; // sid -> { text, bubble, spoke, running }
if (!window.NaotaRunning) window.NaotaRunning = new Set(); // sids generating now; sidebar shows a running icon
function newSid() {
	try {
		return crypto.randomUUID().replace(/-/g, '');
	} catch (err) {
		return Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
	}
}
function markSessionRunning(chatId, enabled) {
	if (!chatId) return;
	if (enabled) window.NaotaRunning.add(chatId);
	else window.NaotaRunning.delete(chatId);
	try {
		if (window.NaotaChatSide && window.NaotaChatSide.refresh) window.NaotaChatSide.refresh();
	} catch (err) {}
	announceTurn(chatId);
}
// Fires when a chat turn starts, takes a step or finishes. agent-jobs.js (Jobs
// tab on the Partners page) listens so it can list the running chat turn and its
// plan; such a turn is not a queued job, so without this the tab sat empty while
// work was visibly going on.
function announceTurn(chatId) {
	try {
		window.dispatchEvent(new CustomEvent('naota:chat-turn', { detail: { sid: chatId } }));
	} catch (err) {}
}
// Returns { sid, running, steps, buoc } for one chat's turn (the chat on screen
// if `sid` is blank), or null if no turn ran in this page.
window.NaotaChatLive = {
	turn: function (chatId) {
		const sessId = chatId || activeSid;
		const run = sessId ? turns[sessId] : null;
		if (!run) return null;
		return {
			sid: sessId,
			running: !!run.running,
			steps: (run.buoc && run.buoc.so) || 0,
			buoc: run.buoc || null,
		};
	},
};

// Persist and restore the latest session: messages, figures and the Claude
// session.
const LAST_SESSION_KEY = 'naota.session.v1';
let chatLog = []; // [{role:"user"|"naota", text, atts}]
let activeSid = null; // Claude session_id, used to resume after F5
// localStorage copy of typed messages still lacking a chat_ack, so that a page
// the phone killed in the background resends them once it reloads. See
// rememberUnacked.
const PENDING_KEY = 'naota.unacked.v1';
let unackedList = [];
try {
	const item = JSON.parse(localStorage.getItem(PENDING_KEY) || '[]');
	if (Array.isArray(item)) unackedList = item;
} catch (err) {}
const stopBtn = document.getElementById('stopBtn');
let stopToken = null; // server tag from hello; Stop only ends our own chat

function refreshStopBtn() {
	const busyNow = isBusyTurn || voice.isSpeaking();
	// Typed text may still be sent while Naota is working, as an add-on to the turn
	// in progress. To save room, Stop and the add-on send occupy a single slot:
	// anything in the box (text or an attachment) turns Stop into send, and clearing
	// the box restores Stop.
	const canAddon = canSendAddon();
	stopBtn.style.display = busyNow && !canAddon ? 'flex' : 'none';
	// Since send now sits where Stop was, it has to be clickable. Input that arrives
	// without a keypress (dictation, an attachment) reaches only this function and
	// not syncBusyUi, so the lock gets recomputed here as well.
	if (isBusyTurn) sendBtn.disabled = !canAddon || (sendBtn.dataset || {}).wsLock === '1';
	// Two buttons. With the box empty, the voice chat button shows; text or an
	// attachment swaps it for send. During a call the button remains the red hang-up
	// and the dictation mic moves out of the way.
	const inCall = handsFreeActive();
	const hasContent = composerHasContent();
	sendBtn.style.display = (busyNow ? canAddon : hasContent) ? 'flex' : 'none';
	sendBtn.title = canAddon ? window.t('app.steer_send') : window.t('bar.send');
	voiceBtn.style.display = inCall || (!busyNow && !hasContent) ? '' : 'none';
	const dictateBtn = document.getElementById('dictBtn');
	if (dictateBtn) dictateBtn.style.display = inCall ? 'none' : '';
}
function composerHasContent() {
	try {
		return !!(chatInput.value.trim() || queuedFiles.some((item) => item.path));
	} catch (err) {
		return false;
	}
}
function canSendAddon() {
	try {
		return (
			isBusyTurn &&
			!handsFreeActive() &&
			!!(chatInput.value.trim() || queuedFiles.some((item) => item.path))
		);
	} catch (err) {
		return false;
	}
}

// Match the send/stop button and the isBusyTurn flag to the turn of the chat
// being viewed (activeSid).
function syncBusyUi() {
	const run = activeSid ? turns[activeSid] : null;
	isBusyTurn = !!(run && run.running);
	// Workspace can also block send until its session is ready (dataset.wsLock);
	// either cause disables it.
	sendBtn.disabled = (isBusyTurn && !canSendAddon()) || sendBtn.dataset.wsLock === '1';
	// While an answer is in progress, disable the resend button on every message
	// (CSS .transcript.busy) so turns cannot pile up.
	try {
		chatArea.classList.toggle('busy', isBusyTurn);
	} catch (err) {}
	refreshStopBtn();
}

function stopTurn() {
	try {
		endFollow(false);
	} catch (err) {}
	voice.stopSpeaking();
	const chatId = activeSid;
	try {
		if (window.NaotaLenh) window.NaotaLenh.tamDungVi(chatId);
	} catch (err) {} // Stop also pauses /goal without deleting it
	if (chatId && adaptiveLive.has(chatId)) adaptiveDropped.add(adaptiveLive.get(chatId));
	// Stop only the chat on screen; other background chats keep going. The server
	// cancels the turn and sends turn_done back.
	if (chatId && chatSocket && chatSocket.readyState === WebSocket.OPEN) {
		try {
			chatSocket.send(JSON.stringify({ action: 'stop', session_id: chatId }));
		} catch (err) {}
	}
	// Once stopped, any message of this chat still awaiting its ack must not be
	// resent over the next socket.
	if (chatId && unackedList.some((entry) => entry.sid === chatId)) {
		unackedList = unackedList.filter((entry) => entry.sid !== chatId);
		persistUnacked();
	}
	if (chatId) {
		// Always send over HTTP too: a socket can report OPEN yet be dead (sleeping
		// device, Wi-Fi switch), and a Stop pushed into it vanishes. A double Stop is
		// harmless since the server cancels per session, and because jobs do not depend
		// on the connection, HTTP always hits the right turn.
		fetch('/stop', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify({ session_id: chatId }),
		}).catch(ignoreError);
	}
	clearActivity();
	// Remember the turn just stopped: its turn_done may arrive after a newer turn
	// has already started (see stoppedTurns).
	if (chatId && turns[chatId] && turns[chatId].running && turns[chatId].id)
		stoppedTurns[chatId] = turns[chatId].id;
	if (chatId && turns[chatId]) turns[chatId].running = false;
	markSessionRunning(chatId, false);
	try {
		applyActions(turnTaker.turnDone());
	} catch (err) {} // Stop pressed: turn over, orb follows the director
	syncBusyUi();
}
function handsFreeActive() {
	return typeof talkMode !== 'undefined' && talkMode;
}
// Naota Core spec 9: a single chat line noting that the open chat belongs to a
// different brain, plus a button that switches the dashboard over. The server
// already answers on that brain; this just makes it visible.
function drawBrainLabel(nameKey, uiValue) {
	try {
		const chatBox = document.getElementById('chatArea');
		if (!chatBox || !nameKey) return;
		const existing = chatBox.querySelector('.nt-brain-note');
		if (existing) existing.remove();
		const obj = document.createElement('div');
		obj.className = 'nt-brain-note';
		obj.setAttribute('role', 'status');
		const spanEl = document.createElement('span');
		spanEl.textContent = window.t('app.brain_of_chat', { name: nameKey });
		obj.appendChild(spanEl);
		const sourceSel = document.getElementById('graphSource');
		if (sourceSel && uiValue && [...sourceSel.options].some((opt2) => opt2.value === uiValue)) {
			const node = document.createElement('button');
			node.type = 'button';
			node.className = 'nt-brain-note-btn';
			node.textContent = window.t('app.brain_switch_to', { name: nameKey });
			node.onclick = () => {
				sourceSel.value = uiValue;
				sourceSel.dispatchEvent(new Event('change'));
				obj.remove();
			};
			obj.appendChild(node);
		}
		chatBox.insertBefore(obj, chatBox.firstChild);
	} catch (err) {}
}
function currentBrainPath() {
	const val2 = document.getElementById('graphSource').value;
	return val2.startsWith('path:') ? val2.slice(5) : 'brain';
}

// == Elements ==
const chatArea = document.getElementById('chatArea');
const chatInput = document.getElementById('chatInput');
const sendBtn = document.getElementById('sendBtn');
const voiceBtn = document.getElementById('voiceBtn');
const voiceInterim = document.getElementById('voiceInterim');

// Voice: words being heard now appear inside the chat column as a draft bubble
// at the bottom, where the real message lands once sent (like ChatGPT Voice),
// instead of over the brain block (#voiceInterim), far from the conversation.
// Empty text removes the bubble. The draft is never added to convo or saved;
// appendUserMessage replaces it on send.
let dictationBubble = null;
function nhapGiong(txt) {
	txt = String(txt || '').trim();
	if (voiceInterim) voiceInterim.textContent = '';
	if (!txt) {
		if (dictationBubble) {
			try {
				dictationBubble.remove();
			} catch (err) {}
			dictationBubble = null;
		}
		return;
	}
	if (!dictationBubble || !dictationBubble.isConnected) {
		const elem = document.createElement('div');
		elem.className = 'msg msg-user msg-nhap-giong';
		elem.innerHTML = '<div class="bubble"><div class="utext"></div></div>';
		appendToChat(elem);
		dictationBubble = elem;
	}
	dictationBubble.querySelector('.utext').textContent = txt;
	stickToBottom();
}
const orbState = document.getElementById('orbState');

// The status bar no longer shows the workspace name or date, so its element may
// be missing; guard every access so the page never goes blank when it is absent.
fetch('/config')
	.then((resp2) => resp2.json())
	.then((config) => {
		const wsNameEl = document.getElementById('workspaceName');
		if (wsNameEl) wsNameEl.textContent = config.workspace_name || 'NAOTA';
	})
	.catch(ignoreError);

// == Orb state ==
function setOrbState(orbMode, labelText, petMood) {
	orbState.className = 'orb-state ' + orbMode;
	orbState.textContent = labelText;
	const isThinking = orbMode === 'thinking';
	thinkingOn = isThinking;
	if (graphInstance) graphInstance.setThinking(isThinking);
	// The edge-of-screen mascot acts out exactly this state and has no source of its
	// own: an orb saying "thinking" next to a pet idly blinking means one of them is
	// wrong. The orb's empty class "" is the idle state. `petMood` differs from
	// `state` only where the orb has no separate look: "hearing" (the mic picked up
	// a voice while the orb still shows the waiting listening class).
	try {
		if (window.NaotaPet) window.NaotaPet.setState(petMood || orbMode || 'idle');
	} catch (err) {}
	try {
		if (window.NaotaWorkspace) window.NaotaWorkspace.onChatState(orbMode || 'idle');
	} catch (err) {}
}

// == Voice ==
const listenGate = new window.NaotaVoiceAttention.Attention();
const voice = new NaotaVoice({
	lang: 'vi-VN',
	// Leave preserveTranscript off. With it on, the Groq Whisper text was only a
	// hint and the message sent was always Chrome's, so users who had chosen Groq
	// still got Chrome's Vietnamese transcript turning English words into "clash" or
	// "cloud Play". Chrome's text shows temporarily while speaking; the final
	// sentence sent is Groq's, falling back to Chrome's if Groq fails.
	onPlaybackError: () => flashNote(window.t('app.voice_playback_failed')),
	acceptTranscript: (txt) => !talkMode || listenGate.accept(txt),
	// An utterance blocked by the attention gate but starting close to the name
	// ("Nau ta oi"): let the ear re-listen, then judge it again on the ear's text
	// (voice.js onTranscript).
	wakeCandidate: (txt) => talkMode && listenGate.wakeCandidate(txt),
	onStart() {
		voiceBtn.classList.add('recording');
		if (!adaptUi.running()) nhapGiong('');
		adaptUi.start();
		applyActions(turnTaker.micOn());
	},
	onInterim: (txt) => {
		if (talkMode && !listenGate.preview(txt)) {
			nhapGiong('');
			return;
		}
		if (adaptUi.input(txt)) return;
		nhapGiong(txt);
		if (txt) petReaction('nghe'); // mascot nods a little on each new chunk of words
		// Paused on a suspected barge-in and now words arrive: the barge-in is real, so
		// the director returns stop_tts. Record how much Naota had said aloud before
		// stopping so the next message carries the interruption point.
		if (turnTaker.interrupted && txt) turnTaker.setInterruptedAt(voice.lastSpokenPrefix());
		applyActions(turnTaker.interim(txt));
	},
	onTranscript: (txt) => {
		voiceBtn.classList.remove('recording');
		if (adaptUi.manual(txt)) return;
		nhapGiong('');
		txt = drawVoiceMsg(txt); // director's WAIT/STOP rule: "" means do not send
		if (txt) sendMessage(txt);
	},
	onEnd() {
		voiceBtn.classList.remove('recording');
		// Hands-free: stay in the waiting-to-listen state rather than flicking back to
		// READY. A listening session that ends with no words (noise, then silence) must
		// still drop the "speaking" flag: endpoint("") sends nothing and only returns
		// the director to listening so background messages can be read out.
		if (adaptUi.holding() || adaptUi.blocked()) return;
		if (!talkMode) applyActions(turnTaker.micOff());
		else applyActions(turnTaker.endpoint(''));
	},
	onTranscribing: () => refreshOrb(),
	onError: (failure) => {
		adaptUi.save('capture_error');
		voiceBtn.classList.remove('recording');
		// If the mic is fully broken, switch hands-free off. Otherwise the 500ms
		// mic-keeping loop below keeps reopening it, each time with a blocking dialog
		// that pops back half a second after OK, leaving the page impossible to use. A
		// user hit exactly that.
		if (voice.micHong && voice.micHong()) {
			stopHandsFree();
			applyActions(turnTaker.errorMic(failure));
		} else applyActions(turnTaker.micOff());
		warnMicError(failure);
	},
	// Voice: hooks into the turn director (voice-turn.js)
	endpointDelay: (txt) => turnTaker.delayFor(txt),
	onBargeStart: () => applyActions(turnTaker.bargeStart()),
	// After a short sound it is surely a real person: stop fully and open the ear at
	// once, skipping the wait-for-words window.
	onBargeConfirm: () => applyActions(turnTaker.bargeConfirmed(voice.lastSpokenPrefix())),
	onSpeakStart: () => applyActions(turnTaker.ttsStart()),
	onSpeakEnd: () => {
		applyActions(turnTaker.ttsEnd());
		setTimeout(sendQueuedFiller, 0);
	}, // speaker is silent: send the pending sentence
	onSlow: (isSlow) => applyActions(turnTaker.setSlow(isSlow)),
});

// == Voice: conversation director (voice-call-spec appendix A1) == voice-turn.js
// owns every rule (how long to wait before sending, what "khoan" means, real vs
// false barge-in); app.js only carries out the action list it returns and draws
// the orb from the actual state.
const turnTaker = new window.NaotaVoiceTurn.VoiceTurn({
	minDelay: parseInt(localStorage.getItem('naota.endpoint') || '1200', 10) || 1200,
});
let supportsAdaptive = false;
const adaptivePending = new Map(),
	adaptiveLive = new Map(),
	adaptiveDropped = new Set();
let adaptiveCarry = '';
const adaptUi = window.NaotaAdaptiveUI({
	browserMode: () => callMode !== 'live',
	capable: () => supportsAdaptive,
	handsFree: () => talkMode,
	connected: () => !!chatSocket && chatSocket.readyState === WebSocket.OPEN,
	speaking: () => voice.isSpeaking(),
	managed: (enabled) => {
		voice.managedEndpoint = enabled && !listenGate.waiting() && !adaptUi.blocked();
	},
	cancelCapture: () => voice.cancelListening(),
	draft: nhapGiong,
	preserve: (txt) => {
		chatInput.value = [chatInput.value, txt].filter(Boolean).join('\n');
	},
	accept: (txt) => !talkMode || listenGate.accept(txt),
	state: (isHolding) => {
		turnTaker.userSpeaking = isHolding;
		turnTaker.waiting = isHolding;
		applyActions(turnTaker._recompute());
	},
	expireAttention: () => {
		listenGate.until = 0;
		listenGate.candidateUntil = 0;
	},
	keepAttention: () => listenGate.keepActive(),
	openAttention: () => listenGate.start(),
	listen: () => voice.startListening(true),
	stop: () => stopTurn(),
	interrupt: () => {
		if ((isBusyTurn || voice._awaitingFirstAudio) && activeSid) {
			adaptiveCarry = adaptiveLive.get(activeSid) || '';
			if (adaptiveCarry) adaptiveDropped.add(adaptiveCarry);
			stopTurn();
			voiceChunker.reset();
		}
	},
	send: (txt) => {
		fromVoice = true;
		sendMessage(txt, {
			adaptive: {
				utterance_id: newSid(),
				response_policy: 'ack_only',
				continuation_of: adaptiveCarry,
			},
		});
		adaptiveCarry = '';
	},
	// Natural mode finalizes a sentence: split the recording off for the ear to
	// re-listen before cancelling recognition, then send. Without an ear,
	// commitWithEar returns the draft text right away.
	commit(txt) {
		const obj = this;
		voice.commitWithEar(txt).then((run) => obj.send(run || txt));
	},
});
function drawVoiceReceipt(elm, pkt) {
	if (elm) {
		const node = document.createElement('button');
		node.type = 'button';
		node.className = 'js-btn';
		node.textContent = window.t('app.adaptive_answer');
		node.onclick = () => {
			if (!chatSocket || chatSocket.readyState !== WebSocket.OPEN || isBusyTurn) return;
			adaptiveDropped.delete(pkt.utterance_id);
			adaptiveLive.set(pkt.session_id, pkt.utterance_id);
			turns[pkt.session_id] = { text: '', bubble: null, spoke: false, running: true };
			chatSocket.send(
				JSON.stringify({
					action: 'voice_answer',
					session_id: pkt.session_id,
					message_id: pkt.message_id,
					brain: currentBrainPath(),
				}),
			);
			node.disabled = true;
			syncBusyUi();
			applyActions(turnTaker.turnStart());
		};
		const labelText = document.createElement('span');
		labelText.textContent = window.t('app.adaptive_ack') + ' ';
		elm.append(labelText, node);
	}
}
function onAdaptiveReceipt(pkt) {
	const waiting = adaptivePending.get(pkt.utterance_id);
	if (waiting) {
		adaptivePending.delete(pkt.utterance_id);
		if (waiting.retryButton) waiting.retryButton.remove();
	}
	if (pkt.session_id !== activeSid) return;
	if (
		adaptiveDropped.has(pkt.utterance_id) ||
		(adaptiveLive.has(pkt.session_id) && adaptiveLive.get(pkt.session_id) !== pkt.utterance_id)
	)
		return;
	if (pkt.type === 'voice_commit_error') {
		addErrorMessage(pkt.content);
		applyActions(turnTaker.turnDone());
		return;
	}
	if (pkt.response_policy === 'ack_only' && !pkt.answer_requested) {
		const elm = waiting && waiting.element;
		drawVoiceReceipt(elm, pkt);
		delete turns[pkt.session_id];
		markSessionRunning(pkt.session_id, false);
		clearActivity();
		syncBusyUi();
		applyActions(turnTaker.turnDone());
	} else if (pkt.created === false && !pkt.answer_requested && !pkt.running) {
		// A retry only retrieves a receipt; an action that may already have run is never
		// generated again.
		delete turns[pkt.session_id];
		markSessionRunning(pkt.session_id, false);
		clearActivity();
		syncBusyUi();
		applyActions(turnTaker.turnDone());
		flashNote(window.t('app.adaptive_received'));
	}
}
let bargeTimer = null; // no words 2s after pausing -> false barge-in
let fillerHoldTimer = null; // "khoan" then a long silence -> stop waiting
let cutSpeechText = ''; // Naota sentence cut while reading; sent next, then cleared

// Voice: speaker chunking plus progress lines (voice-call-spec appendix A2).
// Streamed text from every lane passes through voice-chunker.js before the
// speaker, so it is read in natural chunks (end of sentence, a comma or
// conjunction for the first chunk, or a long pause while the speaker is quiet)
// instead of a few words at a time.
const voiceChunker = new window.NaotaVoiceChunker.Chunker();
let chunkTimer = null;
function speakChunks(pieces, run) {
	if (run && run.imLoa) return; // user cut this turn off: show the rest, do not read it
	(pieces || []).forEach((each) => {
		if (!each || !each.trim()) return;
		voice.enqueueSpeak(each);
		if (run) run.spoke = true;
		turnTaker.noteSpoke();
	});
}
// A 150 ms clock runs for the whole turn: it flushes a partial chunk after a
// long pause while the speaker is quiet, and speaks a progress line when
// processing drags with no text yet (only during a voice conversation, i.e.
// hands-free).
function startChunkClock() {
	if (chunkTimer) return;
	chunkTimer = setInterval(() => {
		const run = activeSid ? turns[activeSid] : null;
		if (!run || !run.running) {
			clearInterval(chunkTimer);
			chunkTimer = null;
			return;
		}
		if (!voice.ttsEnabled || adaptUi.holding()) return;
		speakChunks(voiceChunker.tick(Date.now(), !voice.isSpeaking()), run);
		if (talkMode) applyActions(turnTaker.fillerCheck(Date.now()));
	}, 150);
}
function speakProgress() {
	const options = String(window.t('app.voice_filler') || '')
		.split('|')
		.map((str) => str.trim())
		.filter(Boolean);
	// uncounted: progress lines are not part of the answer and do not count toward
	// words read (text-follows-speech).
	if (options.length)
		voice.enqueueSpeak(options[Math.floor(Math.random() * options.length)], { uncounted: true });
}

// Voice: text appears in step with speech (karaoke), like ChatGPT Voice. In a
// voice conversation the whole chunk being read is shown so text never lags the
// speaker (voice.visibleWords); in Live it follows played ms over scheduled ms
// (NaotaVoiceLive.progress). On interruption the bubble freezes where speech
// stopped and adds "...". Full markdown (images, links, tables, ask chips) is
// drawn only after everything is read. Text received from the model but not yet
// due to play stays hidden.
let followState = null; // { el, text, ask, live, shown, chuaXong }
function followActive() {
	return talkMode && voice.ttsEnabled;
}
function startFollow(elm, txt, askBlock, isLive) {
	if (!elm) return;
	if (followState && followState.el !== elm) endFollow(false);
	const existing = followState && followState.el === elm ? followState : null;
	followState = {
		el: elm,
		text: String(txt || ''),
		ask: askBlock || (existing && existing.ask) || null,
		live: !!isLive,
		shown: existing ? existing.shown : -1,
		chuaXong: existing ? existing.chuaXong : true,
	};
	drawFollow();
}
function followText(str) {
	return str.live ? str.text : voice._cleanForTTS(str.text);
}
function drawFollow() {
	const str = followState;
	if (!str) return;
	const chunker = window.NaotaVoiceChunker;
	const fullText = followText(str),
		totalBytes = chunker.countWords(fullText);
	let num;
	if (str.live) {
		const prog = window.NaotaVoiceLive ? window.NaotaVoiceLive.progress() : null;
		num =
			prog && prog.total > 0
				? Math.round(totalBytes * Math.min(1, prog.played / prog.total))
				: Math.max(0, str.shown);
	} else num = voice.visibleWords();
	num = Math.max(str.shown, Math.min(num, totalBytes));
	if (num === str.shown) return;
	str.shown = num;
	str.el.querySelector('.bubble').innerHTML =
		num > 0 ? escapeHtml(chunker.takeWords(fullText, num)) : '<span class="theo-loi-cho">…</span>';
	stickToBottom();
}
// Finish: render fully (reading done or turn changed), or freeze at the point
// reached (interrupted).
function endFollow(interrupted) {
	const str = followState;
	if (!str) return;
	followState = null;
	const hostEl = str.el.querySelector('.bubble');
	const fullText = followText(str),
		totalBytes = window.NaotaVoiceChunker.countWords(fullText);
	if (interrupted && str.shown > 0 && str.shown < totalBytes) {
		hostEl.innerHTML = escapeHtml(window.NaotaVoiceChunker.takeWords(fullText, str.shown)) + ' …';
	} else {
		hostEl.innerHTML = markdownToHtml(str.text, undefined, str.el.dataset.anhV);
	}
	if (str.ask) window.NaotaAsk.render(str.el, str.ask, true);
	if (str.live && window.NaotaVoiceLive) window.NaotaVoiceLive.resetProgress();
}
// Called about 20 times a second from the orb draw loop: updates the text, and
// renders fully once the turn is done and the speaker silent.
function followTick() {
	const str = followState;
	if (!str) return;
	drawFollow();
	let isRunning, speakerQuiet;
	if (str.live) {
		isRunning = str.chuaXong;
		speakerQuiet = !(window.NaotaVoiceLive && window.NaotaVoiceLive.isSpeaking());
	} else {
		const run = activeSid ? turns[activeSid] : null;
		isRunning = !!(run && run.running);
		speakerQuiet =
			!voice.isSpeaking() &&
			!voice.isPaused() &&
			!(voice.speechQueue && voice.speechQueue.length);
	}
	if (!isRunning && speakerQuiet) endFollow(false);
}

const ORB_TEXT = {
	idle: ['', 'orb.ready'],
	listening: ['listening', null],
	user_speaking: ['listening', null],
	waiting_for_user: ['waiting', 'app.orb_waiting'],
	processing: ['thinking', 'app.orb_thinking'],
	speaking: ['speaking', 'app.orb_speaking'],
	interrupted: ['paused', 'app.orb_paused'],
	reconnecting: ['reconnecting', 'app.orb_reconnecting'],
	error: ['error', 'app.orb_mic_error'],
};
function refreshOrb() {
	let [cssClass, labelKey] = ORB_TEXT[turnTaker.state] || ORB_TEXT.idle;
	let labelText;
	if (talkMode && listenGate.waiting()) {
		cssClass = 'waiting';
		labelText = window.t('app.voice_focus_waiting');
	} else if (voice.isTranscribing && !voice.isListening && !voice.isSpeaking()) {
		cssClass = 'thinking';
		labelText = window.t('app.orb_transcribing');
	} else if (turnTaker.state === 'listening' || turnTaker.state === 'user_speaking') {
		labelText = talkMode ? window.t('app.orb_listening_always') : window.t('app.orb_listening');
	} else if (turnTaker.state === 'processing' && turnTaker.tool) {
		labelText = window.t('app.orb_tool', { tool: shortToolLabel(turnTaker.tool).label });
	} else {
		labelText = window.t(labelKey);
	}
	if (turnTaker.slow) labelText += ' · ' + window.t('app.orb_slow');
	if (turnTaker.background > 0 && (turnTaker.state === 'idle' || turnTaker.state === 'listening')) {
		labelText += ' · ' + window.t('app.orb_background', { n: turnTaker.background });
	}
	// The mascot tells "waiting to hear" apart from "voice caught" (user_speaking);
	// the orb uses one class for both, so the pet used to show no sign of having
	// heard a finished sentence.
	setOrbState(
		cssClass,
		labelText,
		cssClass === 'listening' && turnTaker.state === 'user_speaking' ? 'hearing' : cssClass,
	);
	if (typeof refreshCallBar === 'function') refreshCallBar();
}
// Tell the mascot about events that are not orb states (see NaotaPet.react in
// pet.js).
function petReaction(nameKey) {
	try {
		if (window.NaotaPet && window.NaotaPet.react) window.NaotaPet.react(nameKey);
	} catch (err) {}
}

function applyActions(actionList) {
	(actionList || []).forEach((item) => {
		switch (item.type) {
			case 'state':
				refreshOrb();
				break;
			case 'arm_endpoint':
				break; // voice.js sets its own timer via endpointDelay()
			case 'commit':
				cutSpeechText = item.interruptedAt || cutSpeechText;
				break; // sendMessage reads then clears it
			case 'hold':
				clearTimeout(fillerHoldTimer);
				fillerHoldTimer = setTimeout(
					() => applyActions(turnTaker.waitTimeout()),
					turnTaker.opts.waitTimeoutMs,
				);
				break;
			case 'stop_tts': {
				if (item.interrupted) {
					clearTimeout(bargeTimer);
					bargeTimer = null;
					endFollow(true);
				} // freeze where speech stopped
				voice.stopSpeaking();
				// The turn keeps running to the end without stopping, but the remainder is only
				// shown, not read aloud; otherwise Naota would talk over what the user just
				// interjected.
				const openTurn = activeSid ? turns[activeSid] : null;
				if (openTurn && openTurn.running) {
					openTurn.imLoa = true;
					voiceChunker.reset();
				}
				break;
			}
			case 'pause_tts':
				voice.pauseSpeaking();
				clearTimeout(bargeTimer);
				bargeTimer = setTimeout(() => {
					bargeTimer = null;
					applyActions(turnTaker.bargeTimeout());
				}, turnTaker.opts.falseInterruptMs);
				break;
			case 'resume_tts':
				voice.resumeSpeaking();
				break;
			case 'listen':
				voice.startListening(true, true);
				break; // hold the paused audio
			case 'abort_listen':
				voice._muteRecognition();
				break; // close recognition; mic reopens after reading
			case 'stop_turn':
				stopTurn();
				break;
			case 'flush_deferred':
				(item.texts || []).forEach((run) => {
					if (voice.ttsEnabled) voice.enqueueSpeak(run, { uncounted: true });
				});
				break;
			case 'speak_filler':
				speakProgress();
				break; // "let me check" when the job is slow
			default:
				break;
		}
	});
}

// Finished hearing -> the director decides: send (returns text), wait, or stop
// (returns "").
function drawVoiceMsg(txt) {
	const actionList = turnTaker.endpoint(txt || '');
	applyActions(actionList);
	const each = actionList.find((item) => item.type === 'commit');
	if (each) fromVoice = true; // next sendMessage comes from the mic
	return each ? each.text : '';
}
let fromVoice = false;

// == Voice settings: modes, Groq listening, Live tier ==
let callMode = 'standard'; // standard | fast | live (from /voice/call, napCaiDatGiong)
// The long-silence gate is on only for the Live path (the Focus toggle is gone):
// after 30 seconds of silence the provider is disconnected to save quota, and
// the first real utterance reconnects. The Basic path has nothing to disconnect,
// so it listens for the whole call. Every callMode change goes through this
// function so the two never drift apart.
listenGate.enabled = false;
function setVoiceMode(modeName) {
	callMode = modeName;
	listenGate.enabled = modeName === 'live';
}

// == Calling (voice-call-spec section 4) == Pressing the mic calls Naota. The
// call bar (call-bar.js) above the chat shows where the call stands, with mute
// and hang-up buttons, its state taken from the orb's real sources (turn
// director, attention gate, Live session). Declared with `var` rather than
// let/const because refreshOrb can run before this line, and the temporal dead
// zone would throw.
var callState = {
	engine: 'basic',
	voice_mode: 'standard',
	basic_mode: 'standard',
	live_provider: '',
};
var callMicMuted = false;
// Which conversation a call belongs to. Opening a different one (Partners page,
// history, the bell) does not hang up any more, since the mascot has its own
// hang-up button, so a ChatGPT Live call sticks to the chat it began in:
// reconnects reuse it and its bubbles render only while that chat is visible
// (the server stores every turn there regardless). Reset on hang-up.
var callSessionId = null;
function callOnScreen() {
	return !callSessionId || callSessionId === activeSid;
}
// Switching conversation mid-call: discard anything still bound for the old one
// (half-heard words, a queued barge-in, a reconnect resend) while keeping the
// call alive. These are the lines stopHandsFree runs before hanging up.
function dropOldSessionWork() {
	sendGeneration++;
	clearTimeout(fillerTimer);
	fillerTimer = null;
	queuedFiller = null;
	fillerQueue = [];
	fillerOpts = null;
	clearTimeout(offlineQueueTimer);
	offlineQueueTimer = null;
	offlineQueue = [];
	if (callMode !== 'live') voice.cancelListening(); // hands-free loop reopens the mic
}
var callStrip = window.NaotaCallBar
	? window.NaotaCallBar.create({
			el: document.getElementById('callBar'),
			t: (keyName, prog) => window.t(keyName, prog),
			onMute: (wantMute) => setMicMuted(wantMute),
			onHangup: () => hangUp(),
		})
	: null;
const LIVE_ENGINE_LABELS = { gemini: 'Gemini', openai: 'OpenAI', 'gpt-live': 'GPT-Live' };
function callRouteName() {
	if (callMode !== 'live') return window.t('call.engine_basic');
	if (callState.engine === 'chatgpt') return 'ChatGPT Live';
	return window.t('call.engine_api', {
		provider: LIVE_ENGINE_LABELS[callState.live_provider] || 'API',
	});
}
function refreshCallBar() {
	if (!callStrip || !talkMode) return;
	const isLive = window.NaotaVoiceLive;
	let snap = 'listening',
		detail = '';
	if (earlyLiveSession)
		snap = 'reconnecting'; // hearing the rest of the wake phrase; line pre-connected
	else if (liveAwaitingWake || listenGate.waiting()) snap = 'waiting_wake';
	else if (turnTaker.state === 'reconnecting') snap = 'reconnecting';
	else if (callMode === 'live' && !(isLive && isLive.isOn())) snap = 'connecting';
	else if (turnTaker.state === 'speaking' || (callMode === 'live' && isLive && isLive.isSpeaking()))
		snap = 'speaking';
	else if (turnTaker.state === 'processing' || liveToolCalls > 0) {
		snap = 'working';
		// ask_naota means "hand off to the main brain", not a tool name users know, so
		// keep "Working".
		if (turnTaker.tool && turnTaker.tool !== 'ask_naota')
			detail = shortToolLabel(turnTaker.tool).label;
	}
	callStrip.setState(snap, detail);
}
// Muting mid-call: Naota can still talk, it just stops listening. Live disables
// the track; on the Basic path listening stops and the mic-keeping loop below
// leaves it closed until unmuted.
function setMicMuted(isMuted) {
	callMicMuted = !!isMuted;
	// The flag lives on voice (voice.muted) and startListening refuses on its own,
	// so the mic-keeping loop needs no knowledge of it.
	voice.muted = callMicMuted && callMode !== 'live';
	if (callMode === 'live') {
		try {
			window.NaotaVoiceLive.setMuted(callMicMuted);
		} catch (err) {}
	} else if (callMicMuted) voice.cancelListening();
	if (callStrip) callStrip.setMuted(callMicMuted);
}
function hangUp() {
	stopHandsFree();
	try {
		if (window.NaotaTts) window.NaotaTts.set(false);
	} catch (err) {}
}
// If Live (ChatGPT Live or Live API) fails to open before it is ready, the call
// moves to the Basic path rather than hanging up, with one notice line (spec
// section 4). The next call still tries the main path first.
function fallBackToStandard(spokenSoFar = '', noteKey = 'call.fallback') {
	if (!voice.isSupported()) {
		stopHandsFree();
		return false;
	}
	setVoiceMode(callState.basic_mode || 'standard');
	flashNote(window.t(noteKey));
	if (callStrip) callStrip.setEngine(window.t('call.engine_basic'));
	voice.handsFree = true;
	adaptUi.start();
	// What was about to go to Live is kept: the main model receives it as an
	// ordinary turn.
	if (spokenSoFar) sendMessage(spokenSoFar);
	else voice.startListening();
	return true;
}
// ChatGPT Live running out mid-call: the server has rested that account until it
// reopens, so ask for the call route again and switch at once to the next one (a
// second ChatGPT account, Live via API key, or Basic answering with the main
// model) instead of reconnecting to the exhausted one and erroring forever.
// Switches per call are capped so two broken routes cannot bounce back and forth
// endlessly.
const ROUTE_SWITCH_LIMIT = 3;
let routeSwitchCount = 0;
async function switchCallRoute(spokenSoFar) {
	if (!talkMode) return false;
	routeSwitchCount++;
	let callInfo = null;
	try {
		callInfo = await fetch('/voice/call', { cache: 'no-store' }).then((resp2) => resp2.json());
	} catch (err) {
		callInfo = null;
	}
	if (!talkMode) return false;
	if (callInfo && callInfo.voice_mode) callState = callInfo;
	if (routeSwitchCount <= ROUTE_SWITCH_LIMIT && callInfo && callInfo.voice_mode === 'live') {
		liveAwaitingWake = false;
		if (callStrip) callStrip.setEngine(callRouteName());
		return startLive(spokenSoFar || '');
	}
	stopLive();
	return fallBackToStandard(
		spokenSoFar || '',
		callInfo && callInfo.detail === 'quota' ? 'call.quota_basic' : 'call.fallback',
	);
}
async function loadVoiceSettings() {
	try {
		// Ear: the server picks it (voice_ear.select_ear) from settings, keys and the
		// main brain, so the browser stops guessing from stt_provider. If /voice/ear
		// fails, treat it as no ear and send the browser's own text as before. Route:
		// the server chooses ChatGPT Live / Live API / Basic (voice_call.py), so the mic
		// button's mode is no longer read straight from voice.mode. If /voice/call
		// fails, keep the previous key.
		const [str, earInfo, callInfo] = await Promise.all([
			fetch('/settings').then((resp2) => resp2.json()),
			fetch('/voice/ear')
				.then((resp2) => resp2.json())
				.catch(() => ({})),
			fetch('/voice/call')
				.then((resp2) => resp2.json())
				.catch(() => null),
		]);
		const val2 = (str && str.voice) || {};
		// The Edge voice stored on the server overrides the one this browser remembers.
		// It used to be kept only in localStorage, so a voice chosen on the laptop never
		// reached the phone, which kept its old voice no matter how often the owner
		// saved.
		const voiceSelect = document.getElementById('voiceSel');
		if (
			voiceSelect &&
			val2.edge_voice &&
			val2.edge_voice !== voiceSelect.value &&
			Array.from(voiceSelect.options).some((opt2) => opt2.value === val2.edge_voice)
		) {
			voiceSelect.value = val2.edge_voice;
			voiceSelect.dispatchEvent(new Event('change'));
		}
		const isUpload = !!(earInfo && earInfo.kind === 'upload');
		if (callInfo && callInfo.voice_mode) callState = callInfo;
		const modeName = (callInfo && callInfo.voice_mode) || val2.mode || 'standard';
		if (callMode !== modeName || voice.sttUpload !== isUpload) stopHandsFree();
		setVoiceMode(modeName);
		voice.sttUpload = isUpload;
	} catch (err) {}
}
// A call or dictation in a partner's chat is heard by the ear of that partner's
// own model.
voice.sttSession = () => activeSid || '';
loadVoiceSettings();
window.NaotaVoiceMode = { refresh: loadVoiceSettings, get: () => callMode, voice: voice };

// Live tier: pressing the mic opens a direct speech session instead of Web
// Speech. Both sides are transcribed into the chat as normal messages, and the
// orb follows the same director (speaking / listening / calling a tool).
let liveUserMsg = null,
	liveReplyText = '',
	liveReplyBubble = null,
	liveContextTimer = null;
let liveStartCounter = 0;
let liveAwaitingWake = false,
	liveBusyTill = 0;
// Fast reconnect. Measured on a test server, about 5 s passed between the user
// stopping and hearing Naota, about 2.6 s of it spent opening the mic, reaching
// the server, OpenAI building the session and linking audio. So the handshake
// starts as soon as the first words are heard (connectEarly), in parallel with the
// user still talking; once the sentence is final only the mic is attached and
// the sentence sent (resumeEarlySession). That early handshake does not take the
// mic yet (deferMic), because the browser listener is still hearing the end of
// the sentence and a phone lets only one side hold the mic.
let earlyLiveSession = null;
const EARLY_CONNECT_TIMEOUT_MS = 12000; // early connect with no final sentence (noise): close it
// Set once this call has reached Live at least once. After that a failed
// reconnect does not fall back to Basic: ChatGPT Live handles the whole call,
// and Basic speaks with a quite different Edge voice, so Naota would seem to
// switch from a female to a male voice mid-call.
let callConnected = false;
let liveToolCalls = 0;
// Only one capture runs at a time: Live is closed before this free browser
// listener starts. After Live dropped for silence, the first real utterance
// reconnects (attention.wakes); saying "Naota" is no longer required because the
// browser often transcribes it as "Nau ta" and the call could not reconnect.
// That utterance becomes the opening words of the new session (startLive), so
// nothing is lost.
const wakeVoice = new NaotaVoice({
	lang: 'vi-VN',
	inputOnly: true,
	endpointDelay: (txt) => settleFillerLater(txt),
	onInterim: (txt) => {
		if (!liveAwaitingWake || !talkMode) return;
		nhapGiong(txt);
		if (callMode === 'live' && listenGate.wakes(txt)) connectEarly();
	},
	onTranscript: (txt) => {
		const passed = liveAwaitingWake && talkMode && callMode === 'live' && listenGate.wakes(txt);
		try {
			console.debug(
				'[naota] heard while waiting:',
				JSON.stringify(txt),
				passed ? '-> resume' : '-> ignore',
			);
		} catch (err) {}
		nhapGiong('');
		if (passed) continueVoiceFocus(txt);
		else cancelEarlyConnect();
	},
	onError: () => refreshVoiceFocus(),
});

// While waiting, a complete sentence is finalized after 0.7 s of silence instead
// of 1.2 s; the line is already up, so anything said afterwards still reaches
// the model through the mic. An unfinished sentence (ending in "and", a
// comma...) keeps the director's longer wait so the speaker is not cut off.
const FILLER_SETTLE_MS = 700;
function settleFillerLater(txt) {
	const obj = turnTaker.delayFor(txt);
	return obj > turnTaker.opts.minDelay ? obj : Math.min(obj, FILLER_SETTLE_MS);
}
// A reconnect failing mid-call: retry once with the very sentence just spoken
// (so it is not lost); if that fails too, show one line and go back to waiting,
// and speaking again tries again. The reason is already shown in onError's error
// line.
const RECONNECT_RETRY_MS = 800;
function reconnectBroken(txt, tryNo) {
	if (!talkMode) return false;
	if (tryNo < 1) {
		setTimeout(() => {
			if (talkMode && callMode === 'live' && !liveAwaitingWake && !earlyLiveSession)
				startLive(txt, { lanThu: tryNo + 1 });
		}, RECONNECT_RETRY_MS);
		return false;
	}
	flashNote(window.t('call.reconnect_failed'));
	liveAwaitingWake = true; // listener waits for the next sentence (voiceFocusTick)
	refreshCallBar();
	return false;
}
function connectEarly() {
	if (
		earlyLiveSession ||
		!liveAwaitingWake ||
		!talkMode ||
		callMode !== 'live' ||
		!window.NaotaVoiceLive
	)
		return;
	startLive('', { som: true });
}
function cancelEarlyConnect() {
	const liveSession = earlyLiveSession;
	if (!liveSession) return;
	earlyLiveSession = null;
	clearTimeout(liveSession.henHuy);
	if (liveAwaitingWake) stopLive(); // still waiting: close early line, listen for next
	refreshCallBar();
}
// Wake sentence finalized and the line already pre-connected: release the
// listener's mic, attach it to the session, send the sentence.
async function resumeEarlySession(liveSession, wakePhrase) {
	earlyLiveSession = null;
	clearTimeout(liveSession.henHuy);
	const wasReleased = await wakeVoice.waitForCaptureEnd();
	if (liveSession.ticket !== liveStartCounter || !talkMode) return false;
	if (!wasReleased) {
		stopHandsFree();
		addErrorMessage(window.t('app.voice_focus_mic_busy'));
		return false;
	}
	liveSession.pendingWake = wakePhrase;
	const passed = await liveSession.promise; // handshake still in progress: wait for it
	if (liveSession.ticket !== liveStartCounter) return false;
	if (!passed) {
		if (talkMode) return callConnected ? reconnectBroken(wakePhrase, 0) : fallBackToStandard();
		return false;
	}
	if (!(await window.NaotaVoiceLive.attachMic())) return false; // mic error: attachMic reports and closes itself
	liveSession.guiCauDanhThuc();
	return true;
}

// Fallback when the device lacks a browser speech recognizer (or it is blocked):
// watch mic volume and reconnect once someone talks. The first sentence's words
// are lost since nothing transcribed them, but the call no longer sticks on
// "Waiting".
let levelWatcher = null,
	levelWatcherFailed = false;
async function startLevelWatch() {
	if (levelWatcher || levelWatcherFailed) return;
	let stopped = false;
	levelWatcher = {
		stop: () => {
			stopped = true;
		},
	}; // placeholder so the 500 ms loop won't open twice
	try {
		const micConstraints = { echoCancellation: true, noiseSuppression: true }; // mic chosen in Settings > Voice
		const micStream = await (window.NaotaAudioDevices
			? window.NaotaAudioDevices.getMic(micConstraints)
			: navigator.mediaDevices.getUserMedia({ audio: micConstraints }));
		const audioCtx = new (window.AudioContext || window.webkitAudioContext)();
		const analyser = audioCtx.createAnalyser();
		analyser.fftSize = 1024;
		audioCtx.createMediaStreamSource(micStream).connect(analyser);
		const samples = new Float32Array(analyser.fftSize),
			levelDetector = new window.NaotaVoiceAttention.SpeechLevel();
		const stopListening = () => {
			clearInterval(pollTimer);
			micStream.getTracks().forEach((run) => run.stop());
			try {
				audioCtx.close();
			} catch (err) {}
		};
		const pollTimer = setInterval(() => {
			analyser.getFloatTimeDomainData(samples);
			let total2 = 0;
			for (let idx = 0; idx < samples.length; idx++) total2 += samples[idx] * samples[idx];
			if (levelDetector.feed(Math.sqrt(total2 / samples.length))) {
				try {
					console.debug('[naota] heard while waiting: speech detected (volume meter) -> resume');
				} catch (err) {}
				stopLevelWatch();
				continueVoiceFocus('');
			}
		}, 100);
		if (stopped) {
			stopListening();
			return;
		}
		levelWatcher = { stop: stopListening };
	} catch (err) {
		levelWatcher = null;
		levelWatcherFailed = true; // mic failed: "tap to continue" button remains
		refreshVoiceFocus();
	}
}
function stopLevelWatch() {
	const watcher = levelWatcher;
	levelWatcher = null;
	levelWatcherFailed = false;
	if (watcher) {
		try {
			watcher.stop();
		} catch (err) {}
	}
}

function refreshVoiceFocus() {
	const btnEl = document.getElementById('voiceFocusResume');
	if (!btnEl) return;
	btnEl.hidden = !talkMode || !listenGate.waiting();
	const canWake =
		callMode !== 'live' || (wakeVoice.isSupported() && !wakeVoice.micHong()) || !levelWatcherFailed;
	btnEl.textContent = window.t(canWake ? 'app.voice_focus_waiting' : 'app.voice_focus_click');
	voiceBtn.classList.toggle('focus-waiting', !btnEl.hidden);
}

function continueVoiceFocus(txt = '') {
	if (!talkMode) return;
	// A click must not finalize the ambient speech already buffered during the wait.
	if (adaptUi.blocked()) {
		adaptUi.resume();
		return;
	}
	if (callMode !== 'live') voice.cancelListening();
	listenGate.start();
	if (liveAwaitingWake) {
		liveAwaitingWake = false;
		stopLevelWatch();
		wakeVoice.cancelListening();
		startLive(txt);
	} else if (callMode !== 'live') {
		voice.startListening();
	}
	refreshVoiceFocus();
	refreshOrb();
}

function voiceFocusTick() {
	if (!talkMode) return;
	// Only foreground replies extend a conversation that is already open. Background
	// notifications cannot reopen it, and stale processing is time-limited for Live
	// providers that never send turn_done.
	const isBusy =
		callMode === 'live'
			? !liveAwaitingWake &&
				(Date.now() < liveBusyTill ||
					liveToolCalls > 0 ||
					(window.NaotaVoiceLive && window.NaotaVoiceLive.isSpeaking()))
			: isBusyTurn || voice.isSpeaking() || voice.isTranscribing;
	if (isBusy) listenGate.keepActive();
	if (listenGate.waiting() && callMode === 'live' && !liveAwaitingWake) {
		liveAwaitingWake = true;
		stopLive(); // shut provider BEFORE listening for a wake word
		wakeVoice.setRecognitionLang(voice.lang);
	}
	if (liveAwaitingWake) {
		const canListen = wakeVoice.isSupported() && !wakeVoice.micHong();
		if (canListen && !wakeVoice.isListening && !wakeVoice.isTranscribing)
			wakeVoice.startListening(true);
		else if (!canListen) startLevelWatch();
	}
	refreshVoiceFocus();
	refreshOrb();
}
// UI context for the Live session (GPT-Live calls it "share UI context"): the
// same V1 block the main brain gets, pushed on change (sendContext drops
// duplicates), polled every 1.5 s while the mic is open.
function pushLiveContext() {
	try {
		if (!window.NaotaVoiceLive || !window.NaotaVoiceLive.isOn()) return;
		const audioCtx = window.NaotaUiContext
			? window.NaotaUiContext.build({ page: pageContext(), selection: selectionContext() })
			: '';
		window.NaotaVoiceLive.sendContext(audioCtx);
	} catch (err) {}
}
async function startLive(wakePhrase = '', { som: early = false, lanThu: tryNo = 0 } = {}) {
	if (!window.NaotaVoiceLive) {
		alert(window.t('app.live_missing'));
		return false;
	}
	if (!early && earlyLiveSession) return resumeEarlySession(earlyLiveSession, wakePhrase);
	const token = ++liveStartCounter;
	// Web Speech abort completes asynchronously, so on phones wait for it to really
	// release capture. With early connect, skip the wait: the listener is still
	// hearing the sentence out and the session has not taken the mic (deferMic).
	if (!early) {
		const wasReleased = await wakeVoice.waitForCaptureEnd();
		if (token !== liveStartCounter || !talkMode) return false;
		if (!wasReleased) {
			stopHandsFree();
			addErrorMessage(window.t('app.voice_focus_mic_busy'));
			return false;
		}
	}
	const liveSession = {
		ticket: token,
		pendingWake: wakePhrase,
		readySeen: false,
		promise: null,
		henHuy: 0,
		doiDuong: false,
	};
	let sawReady = false;
	// The wake sentence becomes the opening words, but only once the session is
	// ready; with early connect it arrives after ready.
	liveSession.guiCauDanhThuc = () => {
		if (!liveSession.pendingWake || !liveSession.readySeen || token !== liveStartCounter) return;
		const txt = liveSession.pendingWake;
		liveSession.pendingWake = ''; // some providers fire ready twice
		window.NaotaVoiceLive.sendText(txt);
		if (callOnScreen()) {
			appendUserMessage(txt, []);
			logTurn('user', txt, []);
		}
		liveBusyTill = Date.now() + 120000;
	};
	if (early) {
		earlyLiveSession = liveSession;
		liveSession.henHuy = setTimeout(() => {
			if (earlyLiveSession === liveSession) cancelEarlyConnect();
		}, EARLY_CONNECT_TIMEOUT_MS);
		refreshCallBar();
	}
	liveToolCalls = 0;
	liveBusyTill = Date.now() + 120000; // setup time limit, cleared by the first ready
	liveReplyText = '';
	liveReplyBubble = null;
	const liveStart = window.NaotaVoiceLive.start({
		deferMic: early,
		sessionId: () => callSessionId || activeSid,
		brain() {
			return currentBrainPath();
		},
		language: () => (voice.langAuto ? 'auto' : voice.lang),
		onStarted() {
			voiceBtn.classList.add('recording');
			applyActions(turnTaker.micOn());
			clearInterval(liveContextTimer);
			liveContextTimer = setInterval(pushLiveContext, 1500);
			pushLiveContext();
		},
		onStopped() {
			clearInterval(liveContextTimer);
			liveContextTimer = null;
			nhapGiong('');
			if (liveReplyText.trim() && callOnScreen())
				logTurn('naota', liveReplyText.trim(), null, null);
			if (followState && followState.live) endFollow(true);
			liveReplyText = '';
			liveReplyBubble = null;
			voiceBtn.classList.remove('recording');
			applyActions(turnTaker.micOff());
		},
		onReady: (obj) => {
			if (token !== liveStartCounter || !talkMode) return;
			if (!sawReady) {
				sawReady = liveSession.readySeen = true;
				callConnected = true;
				routeSwitchCount = 0;
				liveBusyTill = 0;
				listenGate.keepActive();
			}
			if (obj && obj.session_id && !activeSid) {
				activeSid = obj.session_id;
				saveSession();
			}
			if (obj && obj.session_id && !callSessionId) callSessionId = obj.session_id;
			// Early connect: with the mic not yet attached, the wake sentence waits for
			// resumeEarlySession to send it after attaching.
			if (earlyLiveSession !== liveSession) liveSession.guiCauDanhThuc();
		},
		onSpeakStart: () => applyActions(turnTaker.ttsStart()),
		onSpeakEnd: () => {
			liveBusyTill = 0;
			listenGate.keepActive();
			applyActions(turnTaker.ttsEnd());
		},
		onInterrupted: () => {
			endFollow(true);
			listenGate.keepActive();
			liveBusyTill = Date.now() + 120000;
			liveReplyText = '';
			liveReplyBubble = null;
		},
		// The main brain's complete result (tables, links, files) gets its own bubble:
		// the conversation model reads only a summary aloud, so without it the detailed
		// figures would disappear.
		onToolResult: (tname, txt) => {
			if (!String(txt || '').trim() || !callOnScreen()) return;
			addAssistantMessage(txt, Date.now(), currentBrainPath());
			logTurn('naota', txt, null, null);
		},
		onTool: (tname, toolStatus) => {
			// A running tool means real work, not idleness: only done, connection close or a
			// user stop may release it, and no arbitrary idle timeout may cancel a
			// legitimate long job.
			if (toolStatus === 'running') liveToolCalls++;
			else {
				liveToolCalls = Math.max(0, liveToolCalls - 1);
				listenGate.keepActive();
			}
			if (toolStatus === 'running') applyActions(turnTaker.toolCall(tname));
			else applyActions(turnTaker.turnDone());
		},
		onTranscript: (speaker, txt, isFinal) => {
			const onScreen = callOnScreen();
			if (speaker === 'user') {
				if (txt.trim()) {
					listenGate.keepActive();
					liveBusyTill = Date.now() + 120000;
				}
				if (!onScreen) return;
				if (isFinal && txt.trim()) {
					nhapGiong('');
					appendUserMessage(txt.trim(), []);
					logTurn('user', txt.trim(), []);
				} else nhapGiong(txt);
				return;
			}
			liveReplyText += txt;
			if (!onScreen) return;
			if (!liveReplyBubble) liveReplyBubble = makeStreamBubble();
			liveReplyBubble.dataset.md = liveReplyText; // copy yields source markdown, voice chats included
			if (followActive())
				startFollow(liveReplyBubble, liveReplyText, null, true); // text follows speech
			else {
				liveReplyBubble.querySelector('.bubble').innerHTML = markdownToHtml(
					liveReplyText,
					undefined,
					liveReplyBubble.dataset.anhV,
				);
				stickToBottom();
			}
		},
		onTurnDone() {
			liveBusyTill = 0;
			listenGate.keepActive();
			if (liveReplyText.trim() && callOnScreen())
				logTurn('naota', liveReplyText.trim(), null, null);
			if (followState && followState.live && followState.el === liveReplyBubble)
				followState.chuaXong = false; // render fully once speaker is silent
			liveReplyText = '';
			liveReplyBubble = null;
			applyActions(turnTaker.turnDone());
		},
		onError: (note, errCode) => {
			liveBusyTill = 0;
			if (errCode === 'quota' || errCode === 'use_basic') {
				// Not an error worth retrying: this route is exhausted (ChatGPT plan out of
				// quota). Show one quiet line and move to the next route.
				liveSession.doiDuong = true;
				if (earlyLiveSession !== liveSession) flashNote(String(note || ''));
				applyActions(turnTaker.turnDone());
				// Mid-call with the line up, the provider may leave the dead session open, so
				// close it and move on right away. Before the line is up, the failed-handshake
				// branch below does the same.
				if (sawReady && token === liveStartCounter && talkMode) {
					stopLive();
					switchCallRoute('');
				}
				return;
			}
			if (earlyLiveSession === liveSession) return; // early connect failed: stay silent, final reopens
			addErrorMessage(
				String(note || '').startsWith('mic:')
					? window.t('app.mic_denied')
					: window.t('app.live_error') + ' ' + note,
			);
			applyActions(turnTaker.turnDone());
		},
		// Closing before ready means it could not open: let the branch below switch to
		// the Basic path.
		onClosed() {
			if (earlyLiveSession === liveSession) {
				earlyLiveSession = null;
				clearTimeout(liveSession.henHuy);
				refreshCallBar();
				return;
			}
			if (!sawReady || token !== liveStartCounter) return;
			if (liveSession.doiDuong && talkMode) {
				switchCallRoute('');
				return;
			} // quota ran out mid-call: next route now
			// A Live link dropping mid-call (network, provider, browser) used to hang up the
			// whole call. Now the call waits as it does after a silence, and speaking
			// reopens Live. Only the Hang up button, the mascot or Esc ends the call.
			if (!talkMode) return;
			flashNote(window.t('call.dropped'));
			liveAwaitingWake = true; // voiceFocusTick opens the wake listener
			refreshCallBar();
			refreshVoiceFocus();
		},
	});
	liveSession.promise = liveStart;
	const passed = await liveStart;
	if (token !== liveStartCounter) return false;
	if (early) {
		// A failed early connect is dropped and waiting continues: the final sentence
		// opens a fresh session (normal startLive).
		if (!passed && earlyLiveSession === liveSession) {
			earlyLiveSession = null;
			clearTimeout(liveSession.henHuy);
			refreshCallBar();
		}
		return passed;
	}
	if (!passed && liveSession.doiDuong && talkMode)
		return switchCallRoute(liveSession.pendingWake || wakePhrase);
	if (!passed) {
		// Failed to open before ready. At the start of a call, switch to Basic as
		// before. Mid-call, stay on ChatGPT Live, retry and then wait (reconnectBroken),
		// without changing voice.
		if (talkMode && !sawReady)
			return callConnected ? reconnectBroken(wakePhrase, tryNo) : fallBackToStandard();
		stopHandsFree();
	}
	return passed;
}
function stopLive() {
	liveStartCounter++;
	try {
		if (window.NaotaVoiceLive) window.NaotaVoiceLive.stop();
	} catch (err) {}
}

// The background strip (background-strip.js) reports how many jobs are running
// so the orb can show an accurate suffix.
window.NaotaOrb = {
	setBackground: (num) => applyActions(turnTaker.setBackground(num)),
	setVoiceJobs: (num) => setVoiceJobCount(num),
};

// Voice check-ins while background work runs long, so a hands-free user is not
// left wondering whether anything is happening. Rules: the gap grows (25 s, 60,
// 120, then every 180 s); Naota speaks only when the director allows it (nobody
// talking, speaker quiet); only in hands-free with the speaker on, since typing
// users see the background strip. Job counts come from /background, the server's
// own ledger.
let voiceJobCount = 0,
	voiceJobMark = 0,
	checkInCount = 0,
	checkInTimer = null;
const CHECKIN_STEPS = [25000, 60000, 120000]; // then repeat every 180 seconds
function setVoiceJobCount(num) {
	const tally = Math.max(0, parseInt(num, 10) || 0);
	if (tally === voiceJobCount) return;
	const prevCount = voiceJobCount;
	voiceJobCount = tally;
	if (tally > 0 && prevCount === 0) {
		voiceJobMark = Date.now();
		checkInCount = 0;
	}
	if (tally === 0) {
		voiceJobMark = 0;
		checkInCount = 0;
	}
}
function scheduleCheckIn() {
	return checkInCount < CHECKIN_STEPS.length ? CHECKIN_STEPS[checkInCount] : 180000;
}
function checkBackgroundJobs() {
	if (!voiceJobCount || !voiceJobMark) return;
	if (!talkMode || !voice.ttsEnabled) return;
	if (!turnTaker.canSpeakNow()) return; // user is speaking or the speaker is busy
	if (Date.now() - voiceJobMark < scheduleCheckIn()) return;
	// After two minutes, change tone: admit it is taking a while instead of
	// repeating "almost done".
	const labelKey =
		Date.now() - voiceJobMark > 120000 ? 'app.voice_cho_viec_lau' : 'app.voice_cho_viec';
	const options = String(window.t(labelKey) || '')
		.split('|')
		.map((str) => str.trim())
		.filter(Boolean);
	if (!options.length) return;
	checkInCount++;
	voiceJobMark = Date.now();
	// uncounted: a check-in belongs to no answer and is excluded from
	// text-follows-speech counting.
	voice.enqueueSpeak(options[Math.floor(Math.random() * options.length)], { uncounted: true });
}
checkInTimer = setInterval(checkBackgroundJobs, 2000);

// == WebSocket ==
function dialSocket() {
	// Guard against a duplicate connection: connect() has two callers now (the 3 s
	// retry chain from onclose, and the revival after iOS froze the home-screen app
	// in the background). Without this guard both could run, giving two parallel
	// sockets and every message arriving twice.
	if (
		chatSocket &&
		(chatSocket.readyState === WebSocket.OPEN || chatSocket.readyState === WebSocket.CONNECTING)
	)
		return;
	chatSocket = new WebSocket(SOCKET_URL);
	lastFrameAt = Date.now();
	lastPingAt = 0;
	// A stalled handshake (busy server, a proxy holding the request) used to leave
	// the page "reconnecting" for minutes because nothing retried a socket stuck in
	// CONNECTING. Allow it SOCKET_OPEN_MS, then close it so onclose retries.
	const openSocket = chatSocket;
	setTimeout(() => {
		if (openSocket === chatSocket && openSocket.readyState === WebSocket.CONNECTING) {
			logDisconnect('connect_timeout', false, 0);
			try {
				openSocket.close();
			} catch (err) {}
		}
	}, SOCKET_OPEN_MS);
	chatSocket.onopen = () => {
		socketOpenedAt = Date.now();
	};
	// A lost socket is a real state the user must see ("RECONNECTING"), not a guess.
	chatSocket.onclose = (ev) => {
		logDisconnect(ev && ev.code, !!(ev && ev.wasClean), socketOpenedAt);
		if (!socketOpenedAt) recheckLoginAfterRefusal();
		socketOpenedAt = 0;
		try {
			applyActions(turnTaker.wsDown());
		} catch (err2) {}
		showOffline(true);
		setTimeout(dialSocket, 3000);
	};
	chatSocket.onmessage = (ev) => {
		lastFrameAt = Date.now();
		lastPingAt = 0;
		const pkt = JSON.parse(ev.data);
		if (pkt.type !== 'pong') onServerMessage(pkt);
	};
}

// Sockets that die without closing. A sleeping device, a Wi-Fi change or a
// router drop leaves the browser holding an OPEN socket that never fires
// onclose. The turn still completes on the server but the answer never arrives,
// so "Naota is thinking..." counts forever and the user must resend. After
// SOCKET_QUIET_MS of silence, ping the server; no reply within SOCKET_PONG_MS means the
// socket is truly dead, so drop it and open a new one, whose "hello" resyncs
// running turns and answers completed during the gap. The pong wait is 20 s
// rather than 10 s: a server busy for a few seconds replies late, and dropping a
// healthy socket then just adds a reconnect on top of the wait.
const SOCKET_QUIET_MS = 30000,
	SOCKET_PONG_MS = 20000,
	SOCKET_OPEN_MS = 10000;
let lastFrameAt = 0,
	lastPingAt = 0;

// Disconnect trail. Safari was once seen losing its connection for up to 10
// minutes while Chrome alongside kept working, and without data every case was
// guesswork. Each drop records the close code (1006 = dropped without a close
// frame, "ping" = silent socket with no reply, "connect_timeout" = stalled
// handshake), how long the socket lived and when the drop began; after
// reconnecting, the record is sent once to the server (POST /diag/ws-drops,
// visible at /health/loop). Only the latest 10 are kept, and a failed send is
// discarded.
let socketOpenedAt = 0,
	socketDrops = [],
	socketDropsSince = 0;
function logDisconnect(errCode, cleanClose, openedAt) {
	const nowTs = Date.now();
	if (!socketDropsSince) socketDropsSince = nowTs;
	socketDrops.push({
		code: String(errCode == null ? '' : errCode),
		clean: !!cleanClose,
		open_s: openedAt ? (nowTs - openedAt) / 1000 : 0,
		at: nowTs / 1000,
	});
	if (socketDrops.length > 10) socketDrops.shift();
}
// A socket rejected at the handshake can mean the login, not the network. The
// server refuses /ws once the session cookie is invalid (expired after 30 days,
// a password change, or a reset that signed out every browser). The browser just
// sees a socket that never opened, so the page showed "Mat ket noi toi may chu",
// retried every 3 seconds indefinitely, every list read 0, and restarting the
// server did nothing. Query /auth/status (public, cheap) no more than once per
// 15 s; signed out means the sign-in screen, not "reconnecting".
let loginCheckedAt = 0;
// Becomes true once this page has seen a valid session. A browser never signed
// in (first visit, another person's device) also gets its socket refused and
// must see a plain sign-in screen rather than "your sign-in has expired".
let signedInHere = false;
async function recheckLoginAfterRefusal() {
	if (Date.now() - loginCheckedAt < 15000) return;
	loginCheckedAt = Date.now();
	const str = await fetchAuthState(1, 0);
	if (!(str && str.auth_required && !str.authed)) return;
	showOffline(false);
	await setupAuthGate();
	const failure = document.getElementById('authErr');
	if (signedInHere && failure && authOverlay && authOverlay.classList.contains('open'))
		failure.textContent = window.t('app.ws_login_lost');
}
// Run the same check when an HTTP call returns 401 while the socket is still
// open (fetch-gop.js fires the event): the session expired during use, so chat
// kept answering while images and lists failed without a word.
window.addEventListener('naota:unauthorized', () => {
	recheckLoginAfterRefusal();
});
function reportDropToServer() {
	if (!socketDrops.length) return;
	const payload = {
		ua: navigator.userAgent,
		down_s: socketDropsSince ? (Date.now() - socketDropsSince) / 1000 : 0,
		drops: socketDrops,
	};
	socketDrops = [];
	socketDropsSince = 0;
	try {
		fetch('/diag/ws-drops', {
			method: 'POST',
			headers: { 'Content-Type': 'application/json' },
			body: JSON.stringify(payload),
		}).catch(ignoreError);
	} catch (err) {}
}
function discardDeadSocket(cause) {
	logDisconnect(cause || 'ping', false, socketOpenedAt);
	socketOpenedAt = 0;
	const existing = chatSocket;
	chatSocket = null;
	if (existing) {
		existing.onclose = null;
		existing.onmessage = null;
		try {
			existing.close();
		} catch (err) {}
	}
	try {
		applyActions(turnTaker.wsDown());
	} catch (err) {}
	showOffline(true);
	dialSocket();
}
function probeSocket() {
	if (!chatSocket || chatSocket.readyState !== WebSocket.OPEN || document.hidden) return;
	const nowTs = Date.now();
	if (lastPingAt) {
		if (nowTs - lastPingAt > SOCKET_PONG_MS) discardDeadSocket();
		return;
	}
	if (nowTs - lastFrameAt < SOCKET_QUIET_MS) return;
	pingServer();
}
// Ping the server now; probeSocket drops the socket if no pong arrives within
// SOCKET_PONG_MS.
function pingServer() {
	if (!chatSocket || chatSocket.readyState !== WebSocket.OPEN || lastPingAt) return;
	lastPingAt = Date.now();
	try {
		chatSocket.send(JSON.stringify({ action: 'ping' }));
	} catch (err) {
		discardDeadSocket();
	}
}
setInterval(probeSocket, 5000);

// Revival after background sleep (iPhone "Add to Home Screen" app). iOS freezes
// all JS when such an app goes to the background: the socket dies and messages
// sent meanwhile never reach the live stream. A normal Safari tab can be
// refreshed by the user, but a standalone app has no reload button at all, so it
// must revive itself: reconnect the socket immediately (not waiting for the 3 s
// retry chain) and reload the open conversation from the server to fill in
// missed messages.
let pageHiddenAt = 0;
let greetedOnce = false; // seen "hello" before: next one is a reconnect
document.addEventListener('visibilitychange', () => {
	if (document.hidden) {
		pageHiddenAt = Date.now();
		adaptUi.save('hidden');
		return;
	}
	resumeAfterSleep(false);
});
// bfcache restored the page from memory (persisted): its state is an old
// snapshot, so always revive.
window.addEventListener('pageshow', (ev) => {
	if (ev.persisted) resumeAfterSleep(true);
});
function resumeAfterSleep(forced) {
	// A message sent before the app went to the background is still unconfirmed,
	// meaning the socket died beneath it. Reconnect now regardless of sleep length;
	// `hello` sends it again.
	if (chatSocket && chatSocket.readyState === WebSocket.OPEN && unackedLate()) {
		pageHiddenAt = 0;
		discardDeadSocket();
		return;
	}
	// Under 20 seconds asleep (switching apps) the socket usually survives, so skip
	// a noisy conversation reload, unless bfcache forced it, since then the sleep
	// length is unknown.
	if (!forced && (!pageHiddenAt || Date.now() - pageHiddenAt < 20000)) return;
	pageHiddenAt = 0;
	const socketAlive = !!(chatSocket && chatSocket.readyState === WebSocket.OPEN);
	try {
		dialSocket();
	} catch (err) {} // duplicate guard exists, extra call is harmless
	// A live socket means messages already reached the current view: keep the DOM,
	// scroll position and the text being typed. Sync from the server only when the
	// socket dropped or the page came back from bfcache.
	if (activeSid && (forced || !socketAlive)) {
		try {
			loadSession(activeSid);
		} catch (err) {}
	} else if (activeSid && turns[activeSid] && turns[activeSid].running) {
		// Customer report: asked something on the phone, locked the screen, returned,
		// and the answer never appeared, with no reload button in the home-screen app.
		// The page still believed the turn was running, so the last-message check below
		// stayed out of it, and a frozen socket was only dropped after the pong wait (up
		// to 20 s more). The turn may have ended while the phone slept, its `turn_done`
		// lost along with the socket: reconnect now, and `hello` returns the turns truly
		// running plus answers finished in the meantime.
		discardDeadSocket('resume');
	} else if (activeSid) {
		// A socket "alive" only on paper: iOS often hands back a socket with readyState
		// OPEN that actually died while the app slept, and messages sent then are lost
		// (a question once got no answer in the chat and had to be asked again). Cheaply
		// ask the server for the last message and reload only if it differs from what is
		// shown; otherwise leave things alone.
		syncIfDrifted();
		// Such a socket used to be caught only after SOCKET_QUIET_MS of silence plus the pong
		// wait, up to 50 s of a chat that seemed stalled while its turn ran on the
		// server. Ask the server immediately instead.
		pingServer();
	}
}

// Compare the server's last message with the last one on screen, and reload the
// conversation from the server if they differ. Hidden <!-- ... --> blocks and
// whitespace are stripped first, since the live and stored copies may differ in
// just those places.
function normalizeNumberText(str) {
	return String(str || '')
		.replace(/<!--[\s\S]*?-->/g, '')
		.replace(/\s+/g, ' ')
		.trim()
		.slice(0, 80);
}
async function syncIfDrifted(retrying) {
	const chatId = activeSid;
	if (!chatId || (turns[chatId] && turns[chatId].running)) return;
	// If a chat is being opened in the meantime (the Partners page reopening its
	// chat after a reload), it takes priority: never redraw on top of it.
	const openSeq = openCounter;
	try {
		const str = await (await fetch(`/sessions/${encodeURIComponent(chatId)}?limit=1`)).json();
		if (
			chatId !== activeSid ||
			openSeq !== openCounter ||
			!str ||
			str.error ||
			(turns[chatId] && turns[chatId].running)
		)
			return;
		const msg = (str.messages || []).slice(-1)[0];
		if (!msg) return;
		const each = chatLog.length ? chatLog[chatLog.length - 1] : null;
		const sameRole = !!each && (msg.role === 'assistant') === (each.role === 'naota');
		const serverText = msg.role === 'user' ? chuNguoiGo(msg.content || '') : msg.content || '';
		if (!sameRole || normalizeNumberText(serverText) !== normalizeNumberText(each.text))
			loadSession(chatId);
		else clearOpenNotice(); // the screen was up to date after all
	} catch (err) {
		// A phone just woken often lacks network for a second or two: try once more
		// rather than giving up.
		if (!retrying) setTimeout(() => syncIfDrifted(true), 2000);
		// Customer report: giving up used to happen silently, so the copy this browser
		// held looked current.
		else if (chatId === activeSid && openSeq === openCounter && chatLog.length)
			showOpenNoticeLine(chatId, 'stale');
	}
}

function onServerMessage(pkt) {
	// Server greeting on connect: resync jobs still running. Jobs belong to the
	// server rather than the WebSocket, so after closing or refreshing the tab they
	// can still be watched and stopped.
	if (pkt.type === 'hello') {
		// On a reconnect, messages sent during the gap may be lost, e.g. the answer of a
		// turn that finished while the phone screen was off, so do a light sync. The
		// first hello checks as well: a home-screen app that iOS closed in the
		// background restarts from this browser's own chat copy (reloadSession), so an
		// answer completed while closed never appeared when only reconnects asked the
		// server. One cheap last-message read, reloading only on a difference.
		setTimeout(syncIfDrifted, 300);
		reportDropToServer();
		// Team chat: team_message/team_replies packets missed while disconnected are
		// never resent, so on reconnect the Teams page reloads the messages and the
		// reply outcome of the open team.
		if (greetedOnce) {
			try {
				window.dispatchEvent(
					new CustomEvent('naota:team-event', { detail: { type: 'team_resync' } }),
				);
			} catch (err) {}
		}
		// T2: chat_reaction packets (host state changes) missed while disconnected:
		// fetch the open chat's reactions again.
		if (greetedOnce) {
			try {
				if (window.NaotaChatReactions && activeSid) window.NaotaChatReactions.refresh(activeSid);
			} catch (err) {}
		}
		// Live inbox: a customer chat that changed while the socket was down sent its
		// event nowhere, so the open inbox reloads.
		if (greetedOnce) {
			try {
				window.dispatchEvent(
					new CustomEvent('naota:conversations-changed', { detail: { ids: [], all: true } }),
				);
			} catch (err) {}
		}
		greetedOnce = true;
		supportsAdaptive = (pkt.capabilities || []).includes('adaptive_voice_v1');
		stopToken = pkt.stop_tag || null;
		if (window.NaotaRunning) window.NaotaRunning.clear();
		Object.keys(turns).forEach((chatId) => {
			if (turns[chatId]) turns[chatId].running = false;
		});
		stoppedTurns = {}; // new socket: old socket's stopped turn_done won't come

		(pkt.running || []).forEach((jobInfo) => {
			const chatId = jobInfo.session_id;
			if (!chatId) return;
			const prevTurn = turns[chatId] || {};
			turns[chatId] = {
				text: jobInfo.text || prevTurn.text || '',
				bubble: prevTurn.bubble || null,
				spoke: !!prevTurn.spoke,
				running: true,
			};
			markSessionRunning(chatId, true);
		});
		// Resend typed messages the previous socket may have swallowed (the server
		// ignores a copy it already holds).
		resendPending();
		// The viewed chat's turn ended during the outage (error or no text means nothing
		// to reload): remove any leftover "thinking" chip, or it keeps counting while
		// Send is already enabled again.
		if (activeSid && !(turns[activeSid] && turns[activeSid].running)) clearActivity();
		syncBusyUi();
		announceSessions();
		// A turn waiting for the subscription to restore quota: rebuild the "auto rerun"
		// card for the chat on screen.
		try {
			if (window.NaotaResume) window.NaotaResume.fromHello(pkt.resumes || [], activeSid);
		} catch (err) {}
		applyActions(turnTaker.wsUp()); // socket up: orb drops "RECONNECTING"
		showOffline(false);
		repaintRunningTurn(); // after showOffline, which removes the shared chip too
		if (supportsAdaptive)
			adaptivePending.forEach((prog) => chatSocket.send(JSON.stringify(prog.payload)));
		flushOffline(); // utterances made while offline get sent, not lost
		return;
	}
	if (['voice_receipt', 'voice_commit_error'].includes(pkt.type)) {
		onAdaptiveReceipt(pkt);
		return;
	}
	if (pkt.type === 'voice_busy' && pkt.utterance_id) {
		const waiting = adaptivePending.get(pkt.utterance_id);
		if (waiting) {
			// Never retry an outdated utterance into a new session or on top of a newer
			// request.
			const tryAgain = () => {
				if (
					adaptivePending.get(pkt.utterance_id) === waiting &&
					!adaptiveDropped.has(pkt.utterance_id) &&
					chatSocket &&
					chatSocket.readyState === WebSocket.OPEN
				)
					chatSocket.send(JSON.stringify(waiting.payload));
			};
			if (performance.now() - waiting.since < 30000) setTimeout(tryAgain, 1000);
			else if (!waiting.retryButton && waiting.element) {
				const node = document.createElement('button');
				node.className = 'js-btn';
				node.type = 'button';
				node.textContent = window.t('app.adaptive_retry');
				node.onclick = () => {
					waiting.since = performance.now();
					tryAgain();
				};
				waiting.element.appendChild(node);
				waiting.retryButton = node;
				if (pkt.session_id === activeSid) {
					delete turns[pkt.session_id];
					clearActivity();
					syncBusyUi();
					applyActions(turnTaker.turnDone());
					flashNote(window.t('app.adaptive_not_sent'));
				}
			}
		}
		return;
	}
	if (['voice_busy', 'voice_answer_unavailable'].includes(pkt.type)) {
		if (pkt.session_id === activeSid) {
			flashNote(window.t('app.adaptive_received'));
			delete turns[pkt.session_id];
			syncBusyUi();
			applyActions(turnTaker.turnDone());
		}
		return;
	}
	if (
		pkt.utterance_id &&
		(adaptiveDropped.has(pkt.utterance_id) ||
			(adaptiveLive.has(pkt.session_id) && adaptiveLive.get(pkt.session_id) !== pkt.utterance_id))
	) {
		if (pkt.type === 'turn_done' && pkt.session_id === activeSid && queuedFiller) flushFiller();
		return;
	}
	if (pkt.type === 'chat_ack') {
		handleChatAck(pkt);
		return;
	}
	if (pkt.type === 'ui_action') {
		// The server tool naota_ui asks the dashboard to open a page, file or task.
		// ui-actions.js validates and performs it, then sends ui_result back so the tool
		// can answer the model within the same turn.
		try {
			if (window.NaotaUiActions) window.NaotaUiActions.handle(pkt);
		} catch (err) {}
		return;
	}

	// Route by session_id: events for the chat on screen render immediately;
	// background chats only accumulate in a buffer and get marked "running" in
	// History (the server already saved them to the DB).
	const chatId = pkt.session_id || null;
	const isViewed = !!chatId && chatId === activeSid;
	// Only frames belonging to a turn may create a buffer and mark the chat as
	// running. Frames outside a turn (background job pushes, inbox...) must never do
	// so: `turn_done` deleted turns[sid] when the turn ended, so rebuilding it here
	// would revive a dead turn with running=true and no turn_done left to clear it.
	// The knock-on effects: syncBusyUi locks send, sendMessage silently swallows
	// every later message, and the mic loop never reopens because it thinks work is
	// in progress, so the chat freezes on "thinking" right after a background job
	// reports. Users saw exactly this: no more speaking or typing after a background
	// run.
	const TURN_FRAMES = [
		'status',
		'tool_call',
		'tool_result',
		'stream',
		'response',
		'error',
		'turn_done',
	];
	const run = !chatId
		? null
		: turns[chatId] ||
			(TURN_FRAMES.includes(pkt.type)
				? (turns[chatId] = { text: '', bubble: null, spoke: false, running: true })
				: null);
	// A frame of a new turn has arrived. The server accepts a new message only after
	// the old job ended, and that job's turn_done travels first on the same socket,
	// so it can no longer come: stop waiting (see stoppedTurns).
	if (
		chatId &&
		stoppedTurns[chatId] != null &&
		pkt.type !== 'turn_done' &&
		TURN_FRAMES.includes(pkt.type) &&
		run &&
		run.id &&
		run.id !== stoppedTurns[chatId]
	)
		delete stoppedTurns[chatId];

	if (pkt.type === 'turn_saved' || pkt.type === 'chat_unread') {
		// An answer got saved somewhere, so the red dots on the rail (rail-unread.js)
		// refresh their counts.
		try {
			window.dispatchEvent(new CustomEvent('naota:chat-activity', { detail: pkt }));
		} catch (err) {}
		if (pkt.type === 'chat_unread') return;
	}
	if (pkt.type === 'chat_agent_reaction') {
		// The chat's assistant reacted with an emoji to the owner's message: chips under
		// that bubble, stored in convo to survive F5.
		try {
			if (window.NaotaChatReactions && window.NaotaChatReactions.onAgentFrame) {
				window.NaotaChatReactions.onAgentFrame(pkt, {
					isOpen: isViewed,
					entryFor: isViewed ? userEntryOf : null,
				});
			}
			// A chat held in the cache but not displayed: reload it so returning to it shows
			// the chip.
			if (chatId && chatId !== activeSid && sessionCache.has(chatId))
				fetchSession(chatId).catch(ignoreError);
		} catch (err) {}
		return;
	}
	if (pkt.type === 'turn_saved' || pkt.type === 'chat_reaction') {
		// T2: turn_saved carries the message id of the answer just stored (the finalized
		// bubble gets data-mid and shows the reaction button); chat_reaction redraws
		// that message's reactions in every open bubble, even when changed from another
		// tab. Running turns are untouched, since both packets sit outside TURN_FRAMES
		// and never rebuild turns[sid].
		try {
			if (window.NaotaChatReactions)
				window.NaotaChatReactions.onFrame(pkt, { bubble: run && run.bubble });
		} catch (err) {}
		// A chat got its answer while another was on screen (the owner switched away
		// mid-turn): refresh its stored copy now so switching back shows the answer
		// immediately.
		try {
			if (pkt.type === 'turn_saved' && chatId && chatId !== activeSid && sessionCache.has(chatId))
				fetchSession(chatId).catch(ignoreError);
		} catch (err) {}
		return;
	}
	if (pkt.type === 'route') {
		// Each turn reports the model actually answering. The model chip follows it
		// (amber dot on a fallback card), and the chat gets a single quiet line when the
		// turn moves to a fallback card or back. Kept outside TURN_FRAMES because it
		// precedes "status" and must not open a turn itself.
		let pendingLine = '';
		try {
			if (window.NaotaModelBar && window.NaotaModelBar.noteRoute)
				pendingLine = window.NaotaModelBar.noteRoute(chatId, pkt);
		} catch (err) {}
		if (isViewed && pendingLine) noteRouteSwitch(pendingLine);
		return;
	}
	if (pkt.type === 'external_message') {
		// An outside AI posted into this chat via Naota Gate (server/chat_bridge.py).
		// The server already stored it; the tab viewing the chat draws the bubble now,
		// and the reply then streams in like any other turn.
		if (isViewed) {
			appendUserMessage(pkt.content || '', [], Date.now());
			logTurn('user', chuNguoiGo(pkt.content || ''), null, null);
			stickToBottom(true);
		}
		announceSessions();
		return;
	}
	if (pkt.type === 'push') {
		// A message pushed by background work (a finished Kanban task, loop or
		// reminder), unrelated to any question-answer turn. turns[sid] is left alone: a
		// running turn keeps streaming normally and this only inserts an extra bubble.
		// The server saved it in the session store, so F5 keeps it. A "call me" reminder
		// rings in whichever chat is open: its message normally lands in the brain's
		// Naota Core chat (reminders made without a chat id), so ringing only when that
		// chat was open meant it hardly ever called.
		const wasCalled = incomingFromReminder(pkt.content || '');
		if (isViewed) {
			const elm = addAssistantMessage(pkt.content || '');
			logTurn('naota', pkt.content || '', null, null);
			// A reminder created with "call me" rings like an incoming call; otherwise a
			// read-aloud reminder plays its voice note right away.
			if (!wasCalled) playReminder(elm, pkt.content || '');
			// The memory receipt line is not a real message: no reactions and never spoken.
			if (elm && elm.classList.contains('msg-nho')) {
				stickToBottom();
				announceSessions();
				return;
			}
			// A pushed message with a message id gets the six-reaction row immediately, goal
			// notices included (no separate A3 row any more).
			if (
				elm &&
				pkt.message_id != null &&
				window.NaotaChatReactions &&
				window.NaotaChatReactions.attach
			) {
				window.NaotaChatReactions.attach(elm, {
					sid: pkt.session_id,
					mid: pkt.message_id,
					sha: pkt.content_sha || '',
					reaction: null,
					entry: null,
				});
			}
			stickToBottom();
			// Read background messages aloud only when the user is neither speaking nor
			// mid-way through hearing Naota (Voice V1): dropping a bulletin into the user's
			// sentence interrupts them, so defer until free. The goal card block (Resonance
			// M4, chat-resonance.js) was already drawn in the bubble above, so strip it from
			// the text that gets spoken.
			if (window.NaotaResonance) pkt.content = window.NaotaResonance.tach(pkt.content || '').clean;
			if (voice.ttsEnabled) {
				// Speak the text only, not the hidden NAOTA_VIEC block.
				const taskCard = window.NaotaViec
					? window.NaotaViec.tach(pkt.content || '').clean
					: pkt.content || '';
				if (turnTaker.canSpeakNow()) voice.enqueueSpeak(taskCard, { uncounted: true });
				else turnTaker.defer(taskCard);
			}
			try {
				if (elm) elm.scrollIntoView({ block: 'nearest' });
			} catch (err) {}
		}
		// If another chat is on screen, the message is still in the session store (the
		// server writes before broadcasting), just not in the open view. Refresh History
		// so that chat rises to the top; otherwise the result would sit in the DB with
		// no way for the user to notice it.
		announceSessions();
		// A background job reporting completion means the queue changed. Query now
		// rather than waiting out the 6-second cycle so the status strip stops showing a
		// job that already ended.
		try {
			if (window.NaotaBackground) window.NaotaBackground.refresh();
		} catch (err) {}
		return;
	}
	if (
		pkt.type === 'steer_ack' ||
		pkt.type === 'steer_read' ||
		pkt.type === 'steer_turn' ||
		pkt.type === 'steer_dropped'
	) {
		// A message sent while Naota works was received, read by the running turn, or
		// became a turn of its own. steer_dropped: Stop ended the turn it was waiting
		// on, so it will not run by itself (server _start_steer_turn).
		try {
			addonStatus(pkt);
		} catch (err) {}
		// The running turn absorbed the message, so its answer now addresses it: move
		// that answer underneath it.
		if (pkt.type === 'steer_read' && isViewed && run) {
			try {
				placeTurnLast(run);
			} catch (err) {}
		}
		return;
	}
	if (pkt.type === 'session_read') {
		// A chat was read (here or in another tab): remove its red unread dot from every
		// history list.
		try {
			window.dispatchEvent(new CustomEvent('naota:session-read', { detail: pkt }));
		} catch (err) {}
		return;
	}
	if (pkt.type === 'agent_read') {
		// A partner chat was read or muted (here or in another tab): the Partners list
		// refetches its counts.
		try {
			window.dispatchEvent(new CustomEvent('naota:agent-read', { detail: pkt }));
		} catch (err) {}
		return;
	}
	if (pkt.type === 'conversations_changed') {
		// Live inbox (server/inbox_live.py): these customer chats changed. The
		// Conversations page reloads its list and open chat on this signal rather than
		// polling every 5 seconds; other pages ignore it.
		try {
			window.dispatchEvent(new CustomEvent('naota:conversations-changed', { detail: pkt }));
		} catch (err) {}
		return;
	}
	if (
		pkt.type === 'team_message' ||
		pkt.type === 'team_state' ||
		pkt.type === 'team_replies' ||
		pkt.type === 'team_typing' ||
		pkt.type === 'team_read'
	) {
		// Team chat (T1): new member message or queue change. The Teams page (teams.js)
		// listens and redraws; other pages ignore it. The main chat is not touched.
		try {
			window.dispatchEvent(new CustomEvent('naota:team-event', { detail: pkt }));
		} catch (err) {}
		return;
	}
	if (pkt.type === 'resonance_agents') {
		// Team chat T0: an assistant had Resonance switched on or off (this tab or
		// another). The Partners page, right panel and Settings page reload the real
		// state.
		try {
			window.dispatchEvent(new CustomEvent('naota:resonance-agents-changed'));
		} catch (err) {}
		return;
	}
	if (pkt.type === 'brain_follow') {
		// The turn ran on the brain this chat belongs to rather than the one selected on
		// screen; note that in the chat.
		if (isViewed) drawBrainLabel(pkt.brain_name || '', pkt.brain_ui || '');
		return;
	}
	if (pkt.type === 'inbox') {
		// A background job just left an inbox item, so the bell's red dot updates
		// immediately without a page reload. If the item belongs to the conversation
		// already open, mark it read straight away: the user is looking right at it, and
		// requiring another click in the inbox would count it twice.
		try {
			if (window.NaotaInbox) {
				if (chatId && chatId === activeSid) window.NaotaInbox.docPhien(chatId);
				else window.NaotaInbox.refresh();
			}
		} catch (err) {}
		// `cleared`: a notice became read (approval answered), not new work.
		if (!pkt.cleared) {
			try {
				if (window.NaotaStar) window.NaotaStar.moment('work');
			} catch (err) {}
		}
		return;
	}
	if (pkt.type === 'status') {
		if (run) run.running = true;
		markSessionRunning(chatId, true);
		if (isViewed) {
			applyActions(turnTaker.turnStart());
			showActivity(escapeHtml(pkt.content || ''));
			syncBusyUi();
		}
	} else if (pkt.type === 'tool_call') {
		if (run && window.NaotaSteps) run.buoc = window.NaotaSteps.nhan(run.buoc, pkt);
		announceTurn(chatId);
		if (isViewed) {
			applyActions(turnTaker.toolCall(pkt.tool || ''));
			drawSteps(run, true);
			// The chip is the running line plus a clock, always below the block. It shows
			// the same concrete label as the block ("Chay lenh: git status") instead of
			// "Dang goi: Bash".
			const stepLabel = window.NaotaSteps ? window.NaotaSteps.nhanDong(pkt) : pkt.content || '';
			// A fresh plan arrived from the engine; the chip shows the current position in
			// it, e.g. "Plan 2/5: Write the tests".
			const planText =
				pkt.plan && window.NaotaSteps && window.NaotaSteps.planLine
					? window.NaotaSteps.planLine(run && run.buoc)
					: '';
			showActivity(escapeHtml(planText || stepLabel));
		}
	} else if (pkt.type === 'thinking') {
		// Antigravity (agy acp, server/agy_acp.py) sent a summary of its reasoning: add
		// a step to the block and let the chip show what the model is considering until
		// answer text begins.
		if (run && window.NaotaSteps) run.buoc = window.NaotaSteps.nhan(run.buoc, pkt);
		announceTurn(chatId);
		if (isViewed) {
			drawSteps(run, true);
			if (run && !run.bubble && window.NaotaSteps)
				showActivity(Icons.msg('brain', window.NaotaSteps.nhanDong(pkt)));
		}
	} else if (pkt.type === 'tool_result') {
		if (run && window.NaotaSteps) run.buoc = window.NaotaSteps.nhan(run.buoc, pkt);
		announceTurn(chatId);
		if (isViewed) {
			drawSteps(run, true);
			showActivity(Icons.msg('check', window.t('app.act_analyzing'), { cls: 'ic-ok' }));
		}
	} else if (pkt.type === 'stream') {
		if (!run) return;
		run.text += pkt.content || '';
		if (isViewed) {
			petReaction('viet'); // answer text is arriving: mascot switches from thinking to writing
			if (!run.bubble) {
				run.bubble = makeStreamBubble();
				showActivity(Icons.msg('pen-line', window.t('app.act_writing')));
			}
			run.bubble.dataset.md = run.text; // a mid-stream copy still yields the source markdown, even in voice mode
			// During a voice conversation, reveal text in step with the spoken audio instead
			// of ahead of the speaker.
			if (followActive() && pkt.tts !== false && !run.imLoa)
				startFollow(run.bubble, run.text, null, false);
			else scheduleStreamPaint(run); // batch fragments instead of re-rendering every few chars
			// Speak intermediate text right away, only for the session on screen. Stream
			// text is grouped into speakable chunks by voice-chunker.js rather than voicing
			// each fragment: the main brain's stream frames carry only a few words each, and
			// one TTS request per frame sounded choppy. The fast lane sends whole sentences,
			// which still play immediately here. OpenRouter sends tts:false, so it is spoken
			// once at the end.
			if (voice.ttsEnabled && pkt.tts !== false) {
				speakChunks(voiceChunker.push(pkt.content || '', Date.now()), run);
				startChunkClock();
			}
		}
	} else if (pkt.type === 'response') {
		// A turn that hit the subscription plan limit already has its message in the
		// error bubble (with the auto-retry card) and the server sends no answer, so
		// skip the extra "(không có nội dung)" bubble. The same goes for every engine
		// error (bad key, model 404, CLI exiting with 1): the red bubble explains it,
		// and a grey empty bubble right below makes it look like two failures.
		if (
			run &&
			(run.limit || (run.errored && !(run.text || '').trim())) &&
			!(pkt.content || '').trim()
		) {
			if (isViewed) {
				clearActivity();
				drawSteps(run, false);
				applyActions(turnTaker.turnDone());
			}
			updateUsage();
			return;
		}
		// /goal: the hidden NAOTA_GOAL line is extracted before the ask-back block, and
		// is also searched in the streamed text when the response frame carries no
		// content. This only records it; whether to continue is decided in turn_done.
		const commandInfo = window.NaotaLenh
			? window.NaotaLenh.tachMucTieu(pkt.content || '')
			: { clean: pkt.content || '', goal: null };
		const { clean: askStripped, ask: askBlock } = window.NaotaAsk.extract(commandInfo.clean);
		try {
			if (window.NaotaLenh) {
				const goalText =
					commandInfo.goal || window.NaotaLenh.tachMucTieu((run && run.text) || '').goal;
				window.NaotaLenh.ghiNhan(chatId, goalText, !!askBlock);
			}
		} catch (err) {}
		cancelStreamPaint(run); // final render goes right below; a pending paint must not overwrite it
		// `replace` carries the server's cleaned-up answer for this turn, with assistant
		// marker lines removed. If it is empty there is nothing to display (say, a bare
		// emoji), so remove the bubble and its stored copy rather than falling back to
		// raw text.
		if (pkt.replace && run && !(pkt.content || '').trim()) {
			if (run.rec) {
				const convoIndex = chatLog.indexOf(run.rec);
				if (convoIndex >= 0) {
					chatLog.splice(convoIndex, 1);
					saveSession();
				}
				run.rec = null;
			}
			run.text = '';
			if (isViewed) {
				clearActivity();
				drawSteps(run, false);
				if (run.bubble && run.bubble.parentNode) run.bubble.parentNode.removeChild(run.bubble);
			}
			run.bubble = null;
			updateUsage();
			return;
		}
		const answerText = askStripped || (run && run.text) || '';
		const displayText = answerText || window.t('app.no_content');
		if (run) run.text = displayText;
		if (isViewed) {
			clearActivity();
			drawSteps(run, false); // turn over: collapse the step block into "Da chay N buoc"
			let msgNode = run && run.bubble;
			if (!msgNode) msgNode = addAssistantMessage(displayText);
			if (run && run.bubble) msgNode.dataset.md = displayText; // copy yields source markdown, voice playback or not
			if (followActive() && run && answerText && !run.imLoa) {
				startFollow(msgNode, displayText, askBlock, false); // text follows speech until done, then full render + chips
			} else {
				if (run && run.bubble)
					msgNode.querySelector('.bubble').innerHTML = markdownToHtml(
						displayText,
						undefined,
						msgNode.dataset.anhV,
					);
				if (askBlock) window.NaotaAsk.render(msgNode, askBlock, true); // chips only appear once the turn completes
			}
			drawContextLine(msgNode, pkt); // which route this turn took and what it cost
			// The voice brain just handed off a background job, keeping talking separate
			// from doing. Mark it under the confirmation so the user knows it was accepted;
			// the outcome arrives later as a push frame and is read aloud when the speaker
			// is free. chat-viec.js draws it as a compact line with an icon, and the
			// NAOTA_VIEC block is saved into the local copy so the line survives F5. The
			// server keeps that block in the session store too.
			let persistText = answerText;
			if (pkt.background) {
				const voiceJob = {
					kind: 'voice',
					status: 'giao',
					title: String(pkt.background).slice(0, 160),
				};
				if (window.NaotaViec) window.NaotaViec.ve(msgNode, voiceJob);
				persistText = answerText + '\n\n<!-- NAOTA_VIEC: ' + JSON.stringify(voiceJob) + ' -->';
			}
			if (answerText.trim()) {
				// Apply the corrected answer (`replace`) to this turn's stored copy so the
				// answer is not kept twice.
				if (run && run.rec && pkt.replace) {
					run.rec.text = persistText;
					run.rec.ask = askBlock || null;
					saveSession();
				} else {
					logTurn('naota', persistText, null, askBlock, run && run.buoc);
					if (run) run.rec = chatLog[chatLog.length - 1];
				}
			}
			// The just-finished bubble waits for the turn_saved packet to bring its message
			// id; the reaction button only appears once that id exists.
			try {
				if (window.NaotaChatReactions)
					window.NaotaChatReactions.expect(
						chatId,
						msgNode,
						answerText.trim() ? (run && run.rec) || chatLog[chatLog.length - 1] : null,
					);
			} catch (err) {}
			// A real answer earns the mascot a short happy beat. If audio is still playing,
			// pet.js holds the choXong flag and waits for playback to end before jumping, so
			// calling it now is enough.
			if (answerText.trim()) petReaction('xong');
			// Naota just finished multi-step work for the user, a good moment to ask for a
			// GitHub star. star-nudge.js waits until the user is idle, and the server
			// decides whether to ask at all.
			try {
				if (answerText.trim() && run && ((run.buoc && run.buoc.so) || 0) >= 3 && window.NaotaStar)
					window.NaotaStar.moment('work');
			} catch (err) {}
			// After every turn Claude Code / Codex report fresh plan limits, so the ring
			// next to the Effort chip rereads them (plan-limit.js).
			try {
				if (window.NaotaPlanLimit) window.NaotaPlanLimit.refresh();
			} catch (err) {}
			// When data.tts is false this "response" frame must stay silent (for example the
			// rewrite after an assistant session's NAOTA_LESSON was stripped), mirroring how
			// the "stream" branch already honors data.tts.
			if (voice.ttsEnabled && run && pkt.tts !== false) {
				speakChunks(voiceChunker.flush(), run); // flush the trailing text that never closed a sentence
				// Set the spoken flag immediately after the call, not just test it: otherwise a
				// second "response" frame of the same turn (such as a correction) calls speak()
				// again, interrupting and restarting playback.
				if (!run.spoke && answerText) {
					voice.speak(answerText);
					run.spoke = true;
				} // engine sent tts:false: speak once at the end
			} else voiceChunker.reset();
			autoLearnIfDue();
		}
		updateUsage(); // refresh the Usage panel after each turn
	} else if (pkt.type === 'error') {
		if (run && pkt.limit) run.limit = pkt.limit;
		if (run) run.errored = true; // a trailing empty response adds no "(không có nội dung)"
		try {
			if (window.NaotaLenh) window.NaotaLenh.baoLoi(chatId);
		} catch (err) {} // /goal does not continue through an error round
		if (isViewed) {
			clearActivity();
			drawSteps(run, false);
			const errorEl = addErrorMessage(pkt.content);
			applyActions(turnTaker.turnDone()); // an error ends the turn too; the later turn_done is a repeat
			if (pkt.limit) {
				// Subscription plan exhausted: this notice is the turn's last message since the
				// server sends nothing more. Log it to convo so it survives F5, then attach the
				// auto-retry card beneath it (limit-resume.js).
				logTurn('naota', pkt.content || '', null, null);
				try {
					if (window.NaotaResume) window.NaotaResume.attach(errorEl, chatId, pkt.limit);
				} catch (err) {}
			}
		}
	} else if (pkt.type === 'resume') {
		// The auto-retry schedule state (scheduled / off / running / cancelled) redraws
		// its own card. "partial" means the limit hit mid-answer, so the "Chạy lại ngay"
		// card sits under that unfinished answer.
		try {
			if (window.NaotaResume && pkt.reason === 'partial' && isViewed) {
				const naotaBubbles = chatArea.querySelectorAll('.msg-naota');
				const lastBubble = (run && run.bubble) || naotaBubbles[naotaBubbles.length - 1];
				if (lastBubble) window.NaotaResume.attach(lastBubble, chatId, { engine: pkt.engine || '' });
			}
		} catch (err) {}
		try {
			if (window.NaotaResume) window.NaotaResume.onFrame(pkt);
		} catch (err) {}
	} else if (pkt.type === 'reroute') {
		// The active route ran out of quota before producing text or calling any tool,
		// so the server reruns this same turn on the next route. Remove whatever the
		// first attempt painted (a leaked "out of quota" line), leave one line
		// explaining the route change, then treat the new route's reply as a normal
		// turn.
		if (run) {
			run.text = '';
			run.limit = null;
			run.errored = false;
			run.spoke = false;
		}
		if (isViewed) {
			cancelStreamPaint(run);
			if (run && run.bubble) {
				try {
					run.bubble.remove();
				} catch (err) {}
				run.bubble = null;
			}
			voiceChunker.reset();
			noteRouteSwitch(pkt.content || '');
			showActivity(escapeHtml(pkt.content || ''));
		}
	} else if (pkt.type === 'wf_event') {
		// Per-step progress of a workflow run, drawn in the right column of the Partners
		// page. The chat draws nothing here, because the status chip travels in its own
		// status frame.
		try {
			if (window.NaotaWorkspace) window.NaotaWorkspace.onWfEvent(pkt);
		} catch (err) {}
	} else if (pkt.type === 'user_text') {
		if (pkt.voice_turn_id && (!run || String(run.id) !== String(pkt.voice_turn_id))) return;
		// Spoken turn reinterpreted by the server (the correction layer, or the voice
		// brain rewriting the NAOTA_NGHE line): show the interpreted sentence in the
		// bubble with the raw recognizer text small underneath, so "Nauta" heard as
		// "Naota" is visibly understood. NOISE GATE: the voice brain decided the whole
		// turn was TV or room chatter. Drop the bubble (the server already removed the
		// message, so F5 will not bring it back) and leave a short self-dismissing note,
		// because silent filtering would look like a broken mic.
		if (pkt.bo_qua) {
			if (isViewed && dropLastUserMsg(pkt.raw || '')) flashNote(window.t('app.tap_am_bo_qua'));
		} else if (isViewed) updateUserMsg(pkt.text || '', pkt.raw || '');
	} else if (pkt.type === 'system') {
		if (isViewed) addAssistantMessage(pkt.content);
	} else if (pkt.type === 'turn_done') {
		// This session's turn ended (finished, failed or stopped): clear the running
		// flag, empty the buffer, refresh History. A turn_done from a STOPPED turn that
		// arrives after a new turn was already sent (an interrupting utterance, or the
		// fallback timer firing first) is only an echo: ignore it and leave the new
		// turn's state alone.
		const stoppedTurnId = stoppedTurns[chatId];
		if (stoppedTurnId != null) {
			delete stoppedTurns[chatId];
			if (run && run.id && run.id !== stoppedTurnId) return;
		}
		try {
			if (window.NaotaResume) window.NaotaResume.turnDone(chatId);
		} catch (err) {}
		// The Partners page needs to learn the turn closed: a workflow left at "running"
		// keeps its icon spinning in the left column forever, even if the turn died
		// without emitting any event.
		try {
			if (window.NaotaWorkspace) window.NaotaWorkspace.onTurnDone(chatId);
		} catch (err) {}
		if (run) run.running = false;
		markSessionRunning(chatId, false);
		// The "Đang soạn câu trả lời..." chip must be switched OFF here, not only in the
		// `response` branch: a workflow session on the Partners page ends with `stream`
		// + `turn_done` and never sends a `response`, so the chip used to keep counting
		// after the result had printed. Calling it again for a normal turn is harmless
		// since clearActivity() does not accumulate.
		if (isViewed) {
			clearActivity();
			drawSteps(run, false);
			syncBusyUi();
			applyActions(turnTaker.turnDone());
			voiceChunker.reset();
		}
		// Any bubble or message id from this turn still waiting to be paired gets only a
		// short grace period (see chat-reactions.js).
		try {
			if (window.NaotaChatReactions) window.NaotaChatReactions.turnDone(chatId);
		} catch (err) {}
		// The finished turn may have created or installed a skill, agent or workflow, so
		// the "/" menu reloads next time rather than reusing the old list.
		try {
			if (window.NaotaSlash && window.NaotaSlash.boCache) window.NaotaSlash.boCache();
		} catch (err) {}
		if (chatId) delete turns[chatId];
		if (isViewed && queuedFiller) flushFiller(); // interrupting message: send once the old turn fully stops
		if (isViewed) sendQueuedFiller(); // message spoken mid-answer (call): send if speaker is silent
		// A completed turn may have altered what the console pages display (a skill, a
		// connection, a setting), so drop the cached copies they would paint first
		// (fetch-gop.js).
		try {
			if (window.NaotaFetchGop && window.NaotaFetchGop.forget) window.NaotaFetchGop.forget();
		} catch (err) {}
		announceSessions();
		// The finished turn may have dispatched background jobs. This is exactly when
		// the user reads "em đã giao 3 việc" and wonders if they really run, so the
		// strip must answer immediately.
		try {
			if (window.NaotaBackground) window.NaotaBackground.refresh();
		} catch (err) {}
		// /goal: the turn just closed, the only point where we decide whether to send
		// the next round automatically. Called for background chats too, so that chat's
		// goal records the round as done and resumes when the chat is reopened.
		try {
			if (window.NaotaLenh) window.NaotaLenh.hetLuot(chatId);
		} catch (err) {}
		// Suggest the probable next message in the empty input (chat-suggest.js).
		// Skipped during a voice call since nobody types then.
		try {
			if (
				isViewed &&
				suggestCtl &&
				!handsFreeActive() &&
				chatLog.length &&
				chatLog[chatLog.length - 1].role === 'naota'
			) {
				const wantedSid = chatId;
				suggestCtl
					.request(
						chatLog
							.slice(-6)
							.map((msg) => ({ role: msg.role === 'user' ? 'user' : 'assistant', text: msg.text })),
					)
					.then(() => {
						if (activeSid !== wantedSid) hideSuggest();
					});
			}
		} catch (err) {}
	}
}

// == Messages == An Enter press waiting for file uploads to finish. Only one is
// kept, so pressing Enter twice while waiting cannot produce two messages.
let uploadWait = null;
// A working-folder pin set on the empty chat: the first turn goes out once its
// /pin request resolves.
let pinPending = null;
let sendGeneration = 0; // callbacks from an old voice/chat context must not send

// -- Messages waiting for the previous turn to end -- The server refuses a new
// message while a job runs, and Stop cancels rather than halts instantly (a CLI
// engine may need a second or more). Sending right after stopTurn() would be
// refused and the words lost, so we wait for `turn_done`, with a 5 s fallback
// timer in case the old turn dies quietly. A shorter timer fired before slow
// engines stopped, and a late `turn_done` from the old turn could wipe the new
// one; the old turn is therefore marked (see stoppedTurns) so its late event is
// ignored.
let queuedFiller = null,
	fillerTimer = null;
let queuedFillerOpts = null;
function queueFiller(txt, options) {
	queuedFillerOpts = options;
	queuedFiller = String(txt || '');
	clearTimeout(fillerTimer);
	fillerTimer = setTimeout(flushFiller, 5000);
	// While waiting, the just-spoken words must stay visible as a draft bubble;
	// otherwise the text disappears for a few seconds and the user assumes it was
	// lost.
	try {
		nhapGiong(queuedFiller);
	} catch (err) {}
}
function flushFiller() {
	clearTimeout(fillerTimer);
	fillerTimer = null;
	const run = queuedFiller;
	queuedFiller = null;
	// Timer fired before turn_done: assume the old turn will report nothing more and
	// stop waiting on it.
	try {
		if (activeSid) delete stoppedTurns[activeSid];
	} catch (err) {}
	const options = queuedFillerOpts;
	queuedFillerOpts = null;
	if (run) sendMessage(run, options); // stopTurn() cleared running, so this won't loop back here
}
// -- Speech while Naota is answering, during a call -- The running turn is not
// stopped. The utterance is queued (several are merged), shown as a draft
// bubble, and sent only when the previous turn is done AND playback has
// finished, because sending cuts off the current audio. Triggered from turn_done
// and from playback end; whichever condition is still missing, the next call
// sends it.
let fillerQueue = [],
	fillerOpts = null;
function queueTurnFiller(txt, options) {
	const run = String(txt || '').trim();
	if (run) fillerQueue.push(run);
	if (options) fillerOpts = options;
	try {
		nhapGiong(fillerQueue.join(' '));
	} catch (err) {}
}
function sendQueuedFiller() {
	if (!fillerQueue.length || !talkMode) return;
	const chatId = activeSid;
	if (chatId && turns[chatId] && turns[chatId].running) return;
	if (
		voice.isSpeaking() ||
		voice.isPaused() ||
		(voice.speechQueue && voice.speechQueue.length)
	)
		return;
	const run = fillerQueue.join(' '),
		options = fillerOpts;
	fillerQueue = [];
	fillerOpts = null;
	sendMessage(run, options || undefined);
}
// Turns stopped by the Stop button (or by an interrupting utterance) that have
// not yet received turn_done: sid -> turn id. A turn_done arriving after a NEW
// turn started belongs to the old one and must not clear the new turn's state.
let stoppedTurns = {},
	turnCounter = 0;

// Show the connection loss INSIDE the chat. The orb already says "ĐANG KẾT NỐI
// LẠI", but it lives in .hud-body, which is hidden entirely on the Chat page, so
// where the user types there is no sign at all. The chat area is visible on
// every page. Wait 2.5 seconds before showing it: iOS closes the socket whenever
// the page is hidden and reconnects a beat later, so reporting instantly would
// flicker constantly over a problem that heals itself.
let offlineTimer = null,
	reportingDrop = false;
function showOffline(isOffline) {
	if (isOffline) {
		if (offlineTimer || reportingDrop) return;
		offlineTimer = setTimeout(() => {
			offlineTimer = null;
			if (!chatSocket || chatSocket.readyState !== WebSocket.OPEN) {
				reportingDrop = true;
				showActivity(Icons.warn(window.t('app.ws_mat_ket_noi')));
			}
		}, 2500);
		return;
	}
	clearTimeout(offlineTimer);
	offlineTimer = null;
	// Clear only our own line: the running turn shares activity, and wiping it
	// blindly loses the "thinking" indicator.
	if (reportingDrop) {
		reportingDrop = false;
		clearActivity();
	}
}

// -- Messages typed while the WebSocket is down -- Returning silently here used
// to lose the text, often on iPhone where Safari closes the socket whenever the
// page is hidden (see dialSocket()), and the reconnect state lives on the orb,
// which the Chat page hides. Now the message is held, the outage is shown inside
// the chat, and it is sent after reconnecting; if that takes too long the text
// goes back to the input so the user can resend rather than wait for nothing.
const RECONNECT_WAIT_MS = 25000;
let offlineQueue = [],
	offlineQueueTimer = null;
function holdWhileOffline(note) {
	const run = String(note || '').trim();
	if (!run) return;
	if (offlineQueue.length >= 5) offlineQueue.shift(); // cap: during a long outage keep the latest 5 messages
	offlineQueue.push(run);
	chatInput.value = '';
	chatInput.style.height = 'auto';
	clearTimeout(offlineTimer);
	offlineTimer = null;
	reportingDrop = true;
	showActivity(Icons.warn(window.t('app.ws_giu_tin')));
	clearTimeout(offlineQueueTimer);
	offlineQueueTimer = setTimeout(returnOffline, RECONNECT_WAIT_MS);
}
// Reconnected: send them in order. Triggered from the `hello` branch rather than
// onopen, since hello is when the server has finished setting up the session and
// accepts messages.
function flushOffline() {
	clearTimeout(offlineQueueTimer);
	offlineQueueTimer = null;
	const list = offlineQueue;
	offlineQueue = [];
	if (!list.length) return;
	clearActivity();
	const generation = sendGeneration;
	list.forEach((run, idx) =>
		setTimeout(() => {
			if (generation === sendGeneration) sendMessage(run);
		}, idx * 150),
	);
}
// Never reconnected: put the text back in the input box and say plainly it was
// not sent.
function returnOffline() {
	clearTimeout(offlineQueueTimer);
	offlineQueueTimer = null;
	const list = offlineQueue;
	offlineQueue = [];
	if (!list.length) return;
	const remaining = chatInput.value.trim();
	chatInput.value = list.concat(remaining ? [remaining] : []).join('\n');
	chatInput.style.height = 'auto';
	chatInput.style.height = Math.min(chatInput.scrollHeight, 200) + 'px';
	showActivity(Icons.warn(window.t('app.ws_tra_tin')));
}

// -- Sent messages awaiting the server's acknowledgement -- A phone can keep a
// dead socket looking OPEN in the background, so ws.send() fails silently and a
// typed message vanished, even from History. Each typed message now carries a
// `client_msg_id` and waits here for `chat_ack`. With no ack within ACK_TIMEOUT_MS
// the socket is treated as dead and dropped, and the next `hello` resends what
// is left. The server stores the id, so a duplicate only earns an ack and never
// runs twice.
const ACK_TIMEOUT_MS = 15000,
	PENDING_TTL_MS = 30 * 60 * 1000;
// How many sockets a message may be sent on without an ack before it returns to
// the input box. Without this cap, a message the server always fails on (a bug,
// a broken disk) would be resent on every reconnect indefinitely.
const RESEND_LIMIT = 3;
function persistUnacked() {
	try {
		if (unackedList.length)
			localStorage.setItem(PENDING_KEY, JSON.stringify(unackedList.slice(-10)));
		else localStorage.removeItem(PENDING_KEY);
	} catch (err) {}
}
function rememberUnacked(chatId, note, files, packet) {
	unackedList.push({
		id: packet.client_msg_id,
		sid: chatId,
		msg: note,
		atts: files,
		payload: packet,
		at: Date.now(),
		sentAt: 0,
	});
	if (unackedList.length > 10) unackedList.shift();
	persistUnacked();
}
function forgetUnacked(sessId) {
	const num = unackedList.length;
	unackedList = unackedList.filter((entry) => entry.id !== sessId);
	if (unackedList.length !== num) persistUnacked();
}
function transmitUnacked(entry) {
	entry.sentAt = Date.now();
	entry.tries = (entry.tries || 0) + 1;
	persistUnacked();
	const socket = chatSocket;
	try {
		socket.send(JSON.stringify(entry.payload));
	} catch (err) {}
	setTimeout(() => {
		if (!unackedList.some((other) => other.id === entry.id)) return;
		// Hidden page: timers are throttled and the phone may be asleep; resumeAfterSleep
		// rechecks when the page returns.
		if (socket === chatSocket && chatSocket.readyState === WebSocket.OPEN && !document.hidden)
			discardDeadSocket();
	}, ACK_TIMEOUT_MS);
}
// A message pending longer than ACK_TIMEOUT_MS on an open socket means that socket
// is dead, regardless of readyState.
function unackedLate() {
	const nowTs = Date.now();
	return unackedList.some((entry) => entry.sentAt && nowTs - entry.sentAt > ACK_TIMEOUT_MS);
}
// Called from `hello`: the new socket resends anything the old one may have
// dropped. Messages that are too old (the owner may have moved on) go back to
// the input box rather than running unattended.
function resendPending() {
	if (!unackedList.length || !(chatSocket && chatSocket.readyState === WebSocket.OPEN)) return; // held: the next hello will send them
	const nowTs = Date.now();
	const expired = unackedList.filter((entry) => nowTs - entry.at > PENDING_TTL_MS);
	if (expired.length) {
		unackedList = unackedList.filter((entry) => nowTs - entry.at <= PENDING_TTL_MS);
		persistUnacked();
		const ownMsgs = expired.filter((entry) => entry.sid === activeSid).map((entry) => entry.msg);
		if (ownMsgs.length && !chatInput.value.trim()) {
			chatInput.value = ownMsgs.join('\n');
			flashNote(window.t('app.ws_tra_tin'));
		}
	}
	const givenUp = unackedList.filter((entry) => entry.tries >= RESEND_LIMIT);
	if (givenUp.length) {
		unackedList = unackedList.filter((entry) => !(entry.tries >= RESEND_LIMIT));
		persistUnacked();
		const ownMsgs = givenUp.filter((entry) => entry.sid === activeSid).map((entry) => entry.msg);
		if (ownMsgs.length && !chatInput.value.trim()) chatInput.value = ownMsgs.join('\n');
		if (ownMsgs.length) flashNote(window.t('app.ws_tin_loi'));
	}
	unackedList.forEach((entry) => {
		if (!(turns[entry.sid] && turns[entry.sid].running)) {
			turns[entry.sid] = {
				text: '',
				bubble: null,
				spoke: false,
				running: true,
				id: Number(entry.payload.voice_turn_id) || ++turnCounter,
			};
		}
		markSessionRunning(entry.sid, true);
		transmitUnacked(entry);
	});
}
function handleChatAck(obj) {
	forgetUnacked(obj.client_msg_id);
	if (!obj.dup || obj.running) return;
	// The server already received this message and its turn finished while the
	// socket was down: close the turn locally and load the saved answer.
	const chatId = obj.session_id;
	if (!chatId || !(turns[chatId] && turns[chatId].running)) return;
	onServerMessage({ type: 'turn_done', session_id: chatId });
	if (chatId === activeSid) loadSession(chatId);
}
// Messages still pending for this chat, painted below the server's list so a
// resync during sending does not erase them. `ds`: the stored messages just
// painted.
function paintUnacked(sessId, list) {
	const latest = (list || [])
		.slice(-6)
		.filter((msg) => msg.role === 'user')
		.map((msg) => normalizeNumberText(chuNguoiGo(msg.content || '')));
	unackedList.forEach((entry) => {
		if (entry.sid !== sessId || latest.includes(normalizeNumberText(entry.msg))) return;
		appendUserMessage(entry.msg, entry.atts || [], entry.at);
		chatLog.push({ role: 'user', text: entry.msg, atts: entry.atts || [], ts: entry.at });
	});
}

// Partner session (agent:/workflow:) -> the Chat session that invoked it with a
// "/" command. Kept only in page memory: a reload forgets it, which is intended,
// since by then the user is no longer following that call.
const agentOriginals = {};
// Set while the "/" command list reloads before a message is sent (see
// sendMessage).
let commandLoadWait = null;
// The Partners page code (workspace.js, lazy-loaded) is being fetched for a
// "/agent" or "/workflow" command.
let partnerScriptLoad = null;

// `opts.wfRun`: this message came from the RUN button on the Partners page. The
// server uses the flag to skip re-guessing intent (see
// workflow_chat.quyet_dinh_luot): pressing Run means run, even if the input text
// sounds like it is discussing the workflow itself.
function sendMessage(txt, options) {
	if (window.NaotaWorkspace && !window.NaotaWorkspace.canSend()) return;
	try {
		hideSuggest();
	} catch (err) {} // a suggestion belongs to the reply it came after
	let note = (txt || chatInput.value).trim();
	// Slash commands: a session-command runs locally; a skill-command expands into a
	// skill call. `opts.prefix` marks a message sent by /plan, /goal (or a /goal
	// auto round): the instruction block is prebuilt, and `msg` is the user's text,
	// so it must NOT be routed again (it might happen to start with "/").
	const slashInfo =
		options && options.prefix
			? { type: 'prefix', prefix: options.prefix, message: note }
			: window.NaotaSlash && note
				? window.NaotaSlash.route(note)
				: { type: 'passthrough' };
	// A message containing "/name" mid-sentence that the page's cached
	// skill/agent/workflow list lacks (installed during the conversation): reload
	// the list ONCE and route again, instead of quietly sending it as plain chat.
	// The repo owner reported that something installed mid-chat could not be invoked
	// unless typed at the very start of a message.
	if (
		slashInfo.type === 'passthrough' &&
		!(options && (options.prefix || options._lenhMoi)) &&
		window.NaotaSlash &&
		window.NaotaSlash.lamMoi &&
		window.NaotaSlash.coLenhLa(note)
	) {
		if (commandLoadWait) return; // Enter again while loading: first message goes, no duplicate
		const opt2 = Object.assign({}, options || {}, { _lenhMoi: true });
		const proceed = () => {
			commandLoadWait = null;
			sendMessage(note, opt2);
		};
		commandLoadWait = Promise.resolve(window.NaotaSlash.lamMoi()).then(proceed, proceed);
		return;
	}
	if (slashInfo.type === 'system') {
		// System command (chat-lenh.js): handled locally, nothing goes to the model.
		// /plan and /goal fetch their instruction block from the server and then call
		// sendMessage again with `opts.prefix`.
		chatInput.value = '';
		chatInput.style.height = 'auto';
		if (window.NaotaLenh) window.NaotaLenh.chay(slashInfo.cmd, slashInfo.arg);
		return;
	}
	if (slashInfo.type === 'agent' || slashInfo.type === 'workflow') {
		// workspace.js is lazy-loaded. If it is missing, load its group first and then
		// open the partner below; a second Enter during loading does not open it twice.
		if (!window.NaotaWorkspace && (!window.NaotaNapCham || partnerScriptLoad)) return;
		// The chat the USER was in when typing the command. Typing "/quy-trinh" jumps to
		// the Partners page, where the job runs, and the Chat view just left would never
		// learn the outcome, which felt absurd to users. Remember the source and send it
		// with each message so the server pushes the result BACK here with a link to
		// reopen the conversation that did the work.
		const startSid = activeSid;
		const goPartner = () =>
			window.NaotaWorkspace
				? window.NaotaWorkspace.openCommand(slashInfo.type, slashInfo.slug)
				: false;
		const onLoaded = () => {
			partnerScriptLoad = null;
			return goPartner();
		};
		const openPromise = window.NaotaWorkspace
			? goPartner()
			: (partnerScriptLoad = window.NaotaNapCham.cho('congviec').then(onLoaded, onLoaded));
		Promise.resolve(openPromise).then(function (didOpen) {
			if (!didOpen) return;
			if (startSid && activeSid && activeSid !== startSid) agentOriginals[activeSid] = startSid;
			chatInput.value = slashInfo.message || '';
			if (slashInfo.message) sendMessage(slashInfo.message);
			else chatInput.focus();
		});
		return;
	}
	if (slashInfo.type === 'session') {
		chatInput.value = '';
		chatInput.style.height = 'auto';
		if (slashInfo.cmd === 'stop') {
			try {
				stopTurn();
			} catch (err) {}
		} else {
			try {
				startNewChat();
			} catch (err) {}
		} // new | reset -> new conversation on the web
		return;
	}
	if (!chatSocket || chatSocket.readyState !== WebSocket.OPEN) {
		if (options && options.adaptive) {
			chatInput.value = note;
			flashNote(window.t('app.ws_mat_ket_noi'));
			return;
		}
		holdWhileOffline(note);
		return;
	}
	// Files still UPLOADING: wait until they finish and then send, never send
	// without them. Previously the `a.path` filter below silently dropped unfinished
	// uploads: paste an image or a long text, type a question, hit Enter at once,
	// and the message left empty-handed, with no image in the bubble and no file for
	// Naota. The attachment bar chip still reads "đang tải..." so the user can see
	// why the message is held.
	const stillUploading = queuedFiles.filter((item) => item.uploading);
	if (stillUploading.length) {
		if (!uploadWait) {
			showActivity(escapeHtml(window.t('app.att_wait_send')));
			const generation = sendGeneration;
			uploadWait = Promise.all(stillUploading.map((item) => item.xong || Promise.resolve())).then(
				() => {
					if (generation !== sendGeneration) return;
					uploadWait = null;
					const viewedTurn = activeSid && turns[activeSid];
					if (!(viewedTurn && viewedTurn.running)) clearActivity();
					sendMessage(txt, options);
				},
			);
		}
		return;
	}
	// A FAILED upload must not be skipped silently either: the chip already states
	// the reason, so add a plain line telling the user to remove or retry the broken
	// file, then send.
	if (queuedFiles.some((item) => !item.uploading && !item.path)) {
		attachmentNote = window.t('app.att_failed_send');
		drawChips();
		return;
	}
	const files = queuedFiles.filter((item) => item.path);
	if (!note && files.length === 0) return;
	// Quote: the excerpt goes at the start of the message as "> ...", as part of the
	// message text. Attached only to ordinary messages, not to "/" commands or
	// automatic rounds, and the chip is cleared afterwards so the next message does
	// not carry it.
	if (
		quoteDraft &&
		window.NaotaQuote &&
		slashInfo.type === 'passthrough' &&
		!(options && options.adaptive)
	) {
		note = window.NaotaQuote.ghep(quoteDraft.text, note);
		quoteDraft = null;
		drawChips();
	}
	if (!activeSid) {
		activeSid = newSid(); // new conversation -> mint an id for routing
		// If a project is open in the History column, the new conversation goes straight
		// into it without manual assignment. Assigned right here because this is the
		// only place that knows the id was just created.
		let projectClaim = null;
		try {
			if (window.NaotaProjects) projectClaim = window.NaotaProjects.claim(activeSid) || null;
		} catch (err) {}
		// The first turn waits for that claim (below, along with the pin and repos), so
		// the project's instructions and GitHub repos reach this very first message
		// rather than the next. A model picked while the chat was still empty gets
		// pinned to the freshly minted session (model-picker.js).
		try {
			if (window.NaotaModelBar) window.NaotaModelBar.claimPending(activeSid);
		} catch (err) {}
		// A working folder pinned on the empty chat moves to the session just created.
		try {
			if (window.NaotaPinnedFolder) pinPending = window.NaotaPinnedFolder.claimPending(activeSid);
		} catch (err) {}
		// GitHub repos chosen on the empty chat are attached AFTER the pin, never in
		// parallel (both rewrite the session's folder list), and before the turn runs so
		// it starts inside them.
		try {
			if (window.NaotaGithubRepos) {
				const freshSid = activeSid;
				pinPending = (pinPending || Promise.resolve()).then(
					() => window.NaotaGithubRepos.claimPending(freshSid),
					() => window.NaotaGithubRepos.claimPending(freshSid),
				);
			}
		} catch (err) {}
		if (projectClaim && projectClaim.then) {
			const prevPinWait = pinPending || Promise.resolve();
			pinPending = Promise.all([prevPinWait.catch(ignoreError), projectClaim.catch(ignoreError)]);
		}
	}
	const chatId = activeSid;
	// Do not stack a turn on a session that is still answering. BUT a message from
	// the MIC (or typed while hands-free) is the user INTERRUPTING: they cut Naota
	// off and said something new, so the new message must win: stop the old turn,
	// then send. Silently dropping it, as before, deadlocked: the director had
	// already set `processing` in endpoint() before calling here, and a dropped turn
	// never yields a turn_done to clear it, so the orb stayed on "thinking" forever
	// and the user's message showed up nowhere.
	if (
		(turns[chatId] && turns[chatId].running) ||
		(options && options.adaptive && stoppedTurns[chatId] != null)
	) {
		// Behaves like Claude Code, where you can keep typing and sending while it
		// works: typed text joins the running turn, which reads it at its next step or
		// runs it right after (server steer_inbox.py). A /goal round is not stopped
		// either: the message steers the goal, the round picks it up at its next step,
		// and the goal keeps it for all later rounds (chat-lenh.js gopBoSung), so it
		// adapts and continues instead of pausing.
		if (!(fromVoice || talkMode)) {
			const hasGoal = !!(window.NaotaLenh && window.NaotaLenh.dangCoMucTieu());
			if (sendAddon(note, files, hasGoal) && hasGoal) {
				try {
					window.NaotaLenh.gopBoSung(chatId, note);
				} catch (err) {}
			}
			return;
		}
		// In a call: do NOT stop the running turn. The new utterance is queued and sent
		// after the old turn ends and playback finishes. Interrupting with one sentence
		// used to produce "Đã dừng lượt này", and the model kept getting cut off so
		// nothing flowed; a call should only stop when the mic button is pressed again.
		if (talkMode) {
			queueTurnFiller(note, options);
			return;
		}
		stopTurn();
		queueFiller(note, options); // send after old turn fully stops (see note at queueFiller)
		return;
	}
	// Sending while the brain view is EXPANDED full screen (mobile) collapses it: in
	// that state the chat is fully hidden, and without collapsing the user would
	// type and never see where the reply went. Click the real button so it follows
	// the same path (aria update + graph frame realignment).
	if (document.body.classList.contains('brain-max')) {
		try {
			document.getElementById('brainMaxBtn').click();
		} catch (err) {}
	}
	voice.stopSpeaking();
	voiceChunker.reset();
	endFollow(false); // previous bubble renders fully
	voice.resetSpokenWords(); // new turn restarts the spoken-word count at 0
	nhapGiong(''); // draft bubble (text being heard) gives way to real msg
	// In a Live session, TYPED text is pushed straight into the Live session (same
	// conversation, Naota answers by voice) instead of opening a separate chat turn.
	// With attachments, use the normal path.
	if (
		callMode === 'live' &&
		!files.length &&
		window.NaotaVoiceLive &&
		window.NaotaVoiceLive.isOn()
	) {
		chatInput.value = '';
		chatInput.style.height = 'auto';
		appendUserMessage(note, []);
		logTurn('user', note, []);
		window.NaotaVoiceLive.sendText(note);
		return;
	}
	// With files attached, still do NOT open a normal chat turn. Previously the chat
	// turn read the image and spoke via the Edge voice while the Live model, hearing
	// "xem ảnh này", passed the same image to ask_naota: two brain turns and two
	// overlapping voices. Now an "ask" frame is sent so the server runs ONE turn and
	// the Live model reads the result; only if the socket is not open does it fall
	// back to the normal path.
	if (
		callMode === 'live' &&
		files.length &&
		slashInfo.type === 'passthrough' &&
		window.NaotaVoiceLive &&
		window.NaotaVoiceLive.isOn() &&
		window.NaotaVoiceLive.ask
	) {
		const liveText = wrapContext(withFileNote(files, note), true);
		if (
			window.NaotaVoiceLive.ask(
				liveText,
				note,
				files.map((item) => item.name),
			)
		) {
			chatInput.value = '';
			chatInput.style.height = 'auto';
			appendUserMessage(note, files);
			logTurn(
				'user',
				note,
				files.map((item) => ({ name: item.name, kind: item.kind, url: item.url || '' })),
			);
			dropAttachments();
			return;
		}
	}
	window.NaotaAsk.freezeAll(); // answered: the previous turn's chips are no longer clickable
	// An automatic /goal round (its block contains NAOTA_GOAL_ROUND) is rendered as
	// a collapsible round line.
	const goalRoundInfo =
		slashInfo.type === 'prefix' && window.NaotaLenh && window.NaotaLenh.docVong
			? window.NaotaLenh.docVong(slashInfo.prefix)
			: null;
	const userMsgEl = goalRoundInfo
		? addGoalRound(goalRoundInfo, true)
		: appendUserMessage(note, files);
	// /goal is active: a message sent by the auto round is tied to this session; a
	// message the user typed is merged into the goal (no longer pausing it), and the
	// next round follows right after this message's turn.
	try {
		if (window.NaotaLenh) {
			if (slashInfo.type === 'prefix') window.NaotaLenh.daGui(chatId, options);
			else window.NaotaLenh.chenNgang(chatId, note);
		}
	} catch (err) {}
	// Also store `url` (the staged file's /upload/raw path): without it, after F5 an
	// image in an old message has nothing to point to and the bubble shows only a
	// bare filename.
	logTurn(
		'user',
		note,
		files.map((item) => ({ name: item.name, kind: item.kind, url: item.url || '' })),
	);
	if (goalRoundInfo) {
		chatLog[chatLog.length - 1].goalRound = goalRoundInfo;
		saveSession();
	}

	// Build the message for Naota (with file paths inside Sources).
	const slashIsSkill = slashInfo.type === 'skill';
	// For /plan and /goal the instruction block sits directly BEFORE the user's text
	// and AFTER all other context blocks (attachments, pinned file, UI context).
	// chuNguoiGo strips the blocks one by one in order, so the bubble still shows
	// only what was typed.
	const slashIsPrefix = slashInfo.type === 'prefix';
	const bodyText = slashIsPrefix ? slashInfo.prefix + slashInfo.message : note;
	let outgoing = slashIsSkill ? slashInfo.message : bodyText;
	if (files.length) {
		const pathLines = files.map((item) => `- ${item.path}`).join('\n');
		const source2 = (files.find((item) => item.sources) || {}).sources || '',
			attachDir = (files.find((item) => item.attachments) || {}).attachments || '';
		if (slashIsSkill) {
			// For a skill command (e.g. /notes), pass the path as data and let the skill
			// decide where to save.
			outgoing = `[File đính kèm (đường dẫn), Sources="${source2}", Attachments="${attachDir}":\n${pathLines}]\n\n${slashInfo.message}`;
		} else {
			outgoing = withFileNote(files, bodyText);
		}
	}
	// The pinned file comes FIRST: it is background context for the whole turn, not
	// a one-off attachment. It is resent every turn because API engines rebuild the
	// payload from SQLite each time and keep no "open file" state between turns. UI
	// context (spec section 5): the open page, the highlighted selection, the
	// sentence Naota was interrupted on. It goes AFTER the pinned-file block and
	// BEFORE the question; when empty nothing is inserted. `voice`: the conversation
	// is spoken (mic input, OR typing while hands-free mic is on), so the reply will
	// be read aloud and the model must keep it short like speech.
	outgoing = wrapContext(outgoing, fromVoice || talkMode);

	chatInput.value = '';
	chatInput.style.height = 'auto';
	dropAttachments();
	turns[chatId] = { text: '', bubble: null, spoke: false, running: true, id: ++turnCounter };
	markSessionRunning(chatId, true);
	applyActions(turnTaker.turnStart());
	showActivity(window.t('app.act_thinking')); // show it right away in chat, without waiting for server
	syncBusyUi();
	// The server stamps the running model on the session from the very first
	// message, so the bar shows "pinned" in place.
	try {
		if (window.NaotaModelBar) window.NaotaModelBar.noteStamped(chatId);
	} catch (err) {}
	// A message from the MIC carries the `voice` flag so the server routes it
	// through the fast lane (the voice brain) when that setting is on. Typing while
	// hands-free also takes the fast lane, since it is still the spoken conversation
	// (talking and typing additions in one stream). With the mic off it goes to the
	// main brain as before. `origin_chat` is attached to EXACTLY ONE message: the
	// one created by typing "/" in the Chat view. After that the user is on the
	// Partners page and knows where the result is, so copying every later turn back
	// to the old chat would flood it with someone else's conversation.
	const originalAgentText = agentOriginals[chatId] || '';
	delete agentOriginals[chatId];
	const adaptiveOpts = supportsAdaptive && options && options.adaptive;
	const packet = {
		message: outgoing,
		voice_text: adaptiveOpts ? note : undefined,
		brain: currentBrainPath(),
		session_id: chatId,
		voice: fromVoice || talkMode,
		origin_chat: originalAgentText,
		voice_input: fromVoice,
		voice_turn_id: String(turns[chatId].id),
		wf_run: !!(options && options.wfRun),
		...(adaptiveOpts || {}),
	};
	if (adaptiveOpts) {
		adaptiveLive.set(chatId, adaptiveOpts.utterance_id);
		adaptivePending.set(adaptiveOpts.utterance_id, {
			payload: packet,
			element: userMsgEl,
			since: performance.now(),
		});
	}
	// Kept until the server acknowledges it (chat_ack), otherwise resent on the next
	// socket (see rememberUnacked). Adaptive voice has its own receipt mechanism
	// (adaptivePending).
	let heldText = null;
	if (!adaptiveOpts) {
		packet.client_msg_id = newSid();
		rememberUnacked(
			chatId,
			note,
			files.map((item) => ({ name: item.name, kind: item.kind, url: item.url || '' })),
			packet,
		);
		heldText = unackedList[unackedList.length - 1];
	}
	const doSend = () => {
		if (!chatSocket || chatSocket.readyState !== WebSocket.OPEN) {
			// The socket dropped while the first turn waited on the folder pin: nothing went
			// out, so end the turn here and return the text rather than losing it silently.
			if (heldText) forgetUnacked(heldText.id);
			if (turns[chatId]) turns[chatId].running = false;
			markSessionRunning(chatId, false);
			clearActivity();
			syncBusyUi();
			chatInput.value = note;
			flashNote(window.t('app.ws_mat_ket_noi'));
			return;
		}
		if (heldText) {
			transmitUnacked(heldText);
			return;
		}
		try {
			chatSocket.send(JSON.stringify(packet));
		} catch (err) {}
	};
	const waitingPin = pinPending;
	pinPending = null;
	if (waitingPin) waitingPin.then(doSend, doSend);
	else doSend();
	fromVoice = false;
}
// The "[File đính kèm để ĐỌC ...]" block placed before the user's typed text.
// Shared by normal chat turns and by file messages sent during a Live call, so
// F5 rebuilds the image bubble identically.
function withFileNote(files, msgBody) {
	const firstWith = (key) => (files.find((item) => item[key]) || {})[key] || '';
	const sourcesDir = firstWith('sources');
	const attachDir = firstWith('attachments');
	const paths = files.map((item) => `- ${item.path}`).join('\n');
	const note = `[File đính kèm để ĐỌC (đường dẫn):\n${paths}\nMặc định: chỉ đọc file rồi trả lời, KHÔNG tự lưu đi đâu.\nCHỈ khi user yêu cầu rõ (vd "lưu vào source", "ingest", "ghi vào second brain") thì mới: chuyển thành .md (ảnh thì đọc hiểu + mô tả) lưu vào Sources="${sourcesDir}" (ảnh gốc chuyển vào Attachments="${attachDir}"), kèm frontmatter source.]`;
	const tail = msgBody || 'Hãy đọc (các) file trên và phản hồi / tóm tắt nội dung chính.';
	return `${note}\n\n${tail}`;
}
// Wraps the message OUTSIDE with UI context (page, selection, interrupted
// sentence) and then the pinned file. chuNguoiGo can undo this order in reverse,
// so the bubble still shows only the user's own text.
function wrapContext(outgoing, spoken) {
	try {
		const uiContext = window.NaotaUiContext
			? window.NaotaUiContext.build({
					page: pageContext(),
					selection: selectionContext(),
					interruptedAt: cutSpeechText,
					voice: spoken,
				})
			: '';
		if (uiContext) outgoing = `${uiContext}\n\n${outgoing}`;
	} catch (err) {}
	cutSpeechText = '';
	if (pinnedDoc) {
		const pinHeader = `[FILE ĐANG MỞ trong trình sửa của Naota: ${pinnedDoc.abs}\n`;
		const pinRule = `Đây là file người dùng ĐANG LÀM VIỆC TRÊN ĐÓ - coi như đầu vào của cuộc trò chuyện này. Đọc nó trước khi trả lời. Khi được yêu cầu sửa/viết thêm/dọn lại mà không nói rõ file nào thì ghi thẳng vào chính file này.]`;
		outgoing = `${pinHeader}${pinRule}\n\n${outgoing}`;
	}
	return outgoing;
}
// The open page and the highlighted text, for the UI CONTEXT block. A selection
// inside the chat input is ignored, since that is text being typed, not what the
// user is looking at.
function pageContext() {
	try {
		return (window.Alpine && Alpine.store('nav') && Alpine.store('nav').active) || '';
	} catch (err) {
		return '';
	}
}
function selectionContext() {
	try {
		const selection = window.getSelection ? window.getSelection() : null;
		if (!selection || selection.isCollapsed) return '';
		const graphNode =
			selection.anchorNode &&
			(selection.anchorNode.nodeType === 1
				? selection.anchorNode
				: selection.anchorNode.parentElement);
		if (graphNode && graphNode.closest && graphNode.closest('#chatInput, .chat-input, .msg-user'))
			return '';
		return String(selection.toString() || '').trim();
	} catch (err) {
		return '';
	}
}
// The choice chips (chat-ask.js) submit their answer here: clicking a chip is
// the same as typing that label by hand.
window.NaotaSend = sendMessage;
// Bridge for chat-lenh.js (system "/" commands). Exposes only what the commands
// need and no internal state: post a note to the chat, read the open
// session/brain, send a message, read the user's latest typed text, and strip
// context blocks from user messages when exporting a conversation.
window.NaotaChatApi = {
	note: addCommandReply,
	sid: () => activeSid,
	brain() {
		return currentBrainPath();
	},
	send: sendMessage,
	lastUserText: latestUserText,
	dangChay: (chatId) => !!(chatId && turns[chatId] && turns[chatId].running),
	sach: chuNguoiGo,
};
// Lets an outside module (limit-resume.js) send a raw control frame to the
// server; true means sent. Also reports whether the dashboard socket is up, so
// pages waiting for pushed events (the inbox) can fall back to polling.
window.NaotaWsOpen = function () {
	return !!chatSocket && chatSocket.readyState === WebSocket.OPEN;
};
window.NaotaWsSend = function (frame) {
	if (!chatSocket || chatSocket.readyState !== WebSocket.OPEN) return false;
	try {
		chatSocket.send(JSON.stringify(frame));
		return true;
	} catch (err) {
		return false;
	}
};

// == Save / restore session ==
function saveSession() {
	try {
		localStorage.setItem(
			LAST_SESSION_KEY,
			JSON.stringify({
				convo: chatLog.slice(-200),
				sessionId: activeSid,
				// The brain of the open session. Images in messages use RELATIVE paths, so the
				// root brain must be known; without it, an F5 followed by a brain switch points
				// old images at the wrong place and they 404.
				brain: typeof currentBrainPath === 'function' ? currentBrainPath() : '',
				// Cursor for older messages, so scrolling up to read more still works after F5.
				// Saved ONLY if convo was not trimmed by the slice(-200) above: once trimmed,
				// the cursor points at a message no longer in view, and the next load would
				// leave an invisible gap mid-conversation.
				tinCu: oldestMsgEl && chatLog.length <= 200 ? oldestMsgEl : null,
				savedAt: Date.now(),
			}),
		);
	} catch (err) {}
}
// Replace the text of the LAST user message with the interpreted sentence
// (user_text event), both in the bubble and in convo so F5 stays correct. `raw`
// is the recognizer's raw text: used ONLY to find the right bubble, never
// displayed. Decision: no small "Máy nghe: ..." line underneath; the bubble
// shows only the recognized sentence (the older version did show it).
function updateUserMsg(txt, rawText) {
	if (!txt || !txt.trim()) return;
	const lastUserMsg = [...chatLog].reverse().find((msg) => msg.role === 'user');
	if (rawText && (!lastUserMsg || lastUserMsg.text.trim() !== rawText.trim())) return;
	const userNodes = chatArea.querySelectorAll('.msg-user:not(.msg-nhap-giong)');
	const elem = userNodes[userNodes.length - 1];
	if (elem) {
		elem.dataset.text = txt;
		const entry = elem.querySelector('.utext');
		if (entry) entry.textContent = txt;
	}
	for (let idx = chatLog.length - 1; idx >= 0; idx--) {
		if (chatLog[idx].role === 'user') {
			chatLog[idx].text = txt;
			break;
		}
	}
	saveSession();
}
// Remove the LAST user bubble from the chat view and from convo (noise gate).
// The server has already deleted it from the session store; this is the
// browser-side copy, and without removing it the open screen would keep showing
// the noise until an F5.
function dropLastUserMsg(rawText) {
	const lastUserMsg = [...chatLog].reverse().find((msg) => msg.role === 'user');
	if (rawText && (!lastUserMsg || lastUserMsg.text.trim() !== rawText.trim())) return false;
	const userNodes = chatArea.querySelectorAll('.msg-user:not(.msg-nhap-giong)');
	const elem = userNodes[userNodes.length - 1];
	if (elem && elem.parentNode) elem.parentNode.removeChild(elem);
	for (let idx = chatLog.length - 1; idx >= 0; idx--) {
		if (chatLog[idx].role === 'user') {
			chatLog.splice(idx, 1);
			break;
		}
	}
	saveSession();
	return true;
}
// A TRANSIENT note in the middle of the chat: appears and fades by itself, never
// enters convo or localStorage, is not spoken, and is excluded from the next
// turn's context. Used for decisions Naota just made that do not deserve a turn
// in the conversation.
const NOTE_SHOW_MS = 6000;
function flashNote(txt) {
	if (!txt) return;
	const elm = document.createElement('div');
	elm.className = 'msg msg-ghichu';
	elm.textContent = txt;
	appendToChat(elm);
	stickToBottom();
	setTimeout(() => {
		if (elm.parentNode) elm.parentNode.removeChild(elm);
	}, NOTE_SHOW_MS);
}
// A single quiet line where a turn switched to the next route ("Đang dùng
// ChatGPT vì Claude hết lượt"). Unlike flashNote it persists, so the owner
// can later see which route answered and why.
function noteRouteSwitch(txt) {
	if (!txt) return;
	const elm = document.createElement('div');
	elm.className = 'msg msg-ghichu msg-doiduong';
	elm.textContent = txt;
	appendToChat(elm);
	stickToBottom();
}
// Stored copy of the owner's message that an assistant reacted to: found by its
// id, otherwise the owner message just before the answer `replyId`, otherwise
// (an emoji with no answer) the owner message at the end of the chat.
function userEntryOf(msgId, replyId) {
	for (let idx = chatLog.length - 1; idx >= 0; idx--)
		if (chatLog[idx].role === 'user' && String(chatLog[idx].mid) === String(msgId))
			return chatLog[idx];
	let startIdx = -1;
	if (replyId) {
		for (let idx = chatLog.length - 1; idx >= 0; idx--)
			if (chatLog[idx].role !== 'user' && String(chatLog[idx].mid) === String(replyId)) {
				startIdx = idx;
				break;
			}
		if (startIdx < 0) return null;
	} else startIdx = chatLog.length;
	for (let idx = startIdx - 1; idx >= 0; idx--) {
		if (chatLog[idx].role === 'user') return chatLog[idx].mid == null ? chatLog[idx] : null;
		if (replyId) return null;
	}
	return null;
}
function logTurn(speaker, txt, files, askBlock, steps) {
	chatLog.push({
		role: speaker,
		text: txt || '',
		atts: files || [],
		ask: askBlock || null,
		ts: Date.now(),
		// The step trail is only stored when the turn actually called tools; direct
		// answers lack this field, so messages stored before this version are fine.
		buoc: steps && window.NaotaSteps && window.NaotaSteps.tomTat(steps).hien ? steps : undefined,
	});
	if (chatLog.length > 200) chatLog = chatLog.slice(-200);
	saveSession();
}
function reloadSession() {
	let str = null;
	try {
		str = JSON.parse(localStorage.getItem(LAST_SESSION_KEY) || 'null');
	} catch (err) {}
	if (!str) return;
	chatLog = Array.isArray(str.convo) ? str.convo : [];
	activeSid = str.sessionId || null;
	// brains-ui loads brains from the server AFTER this restore step. If the viewed
	// chat's brain option is not in the dropdown yet, graphSource is temporarily
	// "brain"; the change event when the option appears is startup completing, not a
	// user switching brains. Remember the restored chat's real brain so the handler
	// neither wipes the chat view nor overwrites localStorage with an empty session.
	if (activeSid && str.brain) prevBrainPath = str.brain;
	// Rebuild the conversation bubbles.
	const rebuiltReplies = []; // replies just rebuilt, so refresh() fixes reactions/ids
	buildingBatch = true; // scroll once at the end, not per bubble (see scrollCtl)
	// Each stored message is drawn separately (drawSafely), so one failure no longer
	// halts the whole restore.
	try {
		chatLog.forEach((run, idx) =>
			drawSafely(
				() => {
					// t.ts is missing on messages saved before this version -> pass 0 to hide the
					// time rather than show the F5 time.
					if (run.role === 'user') {
						if (run.goalRound && window.NaotaLenh && window.NaotaLenh.vongHtml) {
							addGoalRound(run.goalRound, false);
							return;
						}
						const userEl = appendUserMessage(run.text, run.atts || [], run.ts || 0);
						if (
							run.agentReactions &&
							run.agentReactions.length &&
							window.NaotaChatReactions &&
							window.NaotaChatReactions.markUser
						) {
							window.NaotaChatReactions.markUser(userEl, {
								sid: activeSid,
								mid: run.mid,
								list: run.agentReactions,
							});
						}
						return;
					}
					// t.brain is missing on messages saved before this version -> fall back to the
					// session's brain, then the selected brain. If neither exists, behavior is
					// unchanged and nothing extra breaks.
					if (run.buoc && window.NaotaSteps && window.NaotaSteps.tomTat(run.buoc).hien)
						appendToChat(window.NaotaSteps.ve(null, run.buoc, false));
					const elm = addAssistantMessage(run.text, run.ts || 0, run.brain || str.brain);
					rebuiltReplies.push({ el: elm, entry: run });
					// Messages that have an id (from history or a turn_saved packet) get their
					// reaction row back; older stored messages without an id get no button.
					try {
						if (run.mid != null && window.NaotaChatReactions && !elm.classList.contains('msg-nho'))
							window.NaotaChatReactions.attach(elm, {
								sid: activeSid,
								mid: run.mid,
								sha: run.sha || '',
								brain: run.brain || str.brain,
								reaction: run.reaction || null,
								entry: run,
							});
					} catch (err) {}
					if (run.pinned && run.mid != null) setPinned(elm, true);
					// Chips come back only on the LAST message: any later message means the question
					// was already answered.
					if (run.ask) window.NaotaAsk.render(elm, run.ask, idx === chatLog.length - 1);
				},
				{
					role: run.role === 'user' ? 'user' : 'assistant',
					content: run.text,
					ts: (run.ts || 0) / 1000,
					id: run.mid,
					content_sha: run.sha,
				},
				run.brain || str.brain,
			),
		);
	} finally {
		buildingBatch = false;
	}
	// The local copy may hold stale reactions (changed on another device) or lack
	// message ids, so re-query all just-rebuilt messages (up to 200).
	try {
		if (window.NaotaChatReactions && activeSid)
			window.NaotaChatReactions.refresh(activeSid, rebuiltReplies);
	} catch (err) {}
	if (chatLog.length) {
		stickToBottom(true);
		pinBottom(openCounter);
	}
	// The older-message cursor survives F5 -> scrolling up still loads more without
	// reopening the conversation from the list.
	oldestMsgEl = str.tinCu && activeSid ? { ...str.tinCu, sid: activeSid, dangTai: false } : null;
	showOlderPrompt();
	// hello usually arrives AFTER this step; if it comes first (fast connection),
	// the auto-retry card is attached here.
	try {
		if (window.NaotaResume && activeSid) window.NaotaResume.renderFor(activeSid);
	} catch (err) {}
	announceSessions(); // History panel highlights the viewed session, not none
	syncBusyUi();
}

// -- Load older messages gradually -- Building every bubble of a conversation
// with hundreds of turns at once stalled each open for seconds, and the view
// often stopped halfway instead of landing on the latest reply (images loading
// later pushed the height). So opening a chat pulls only the last MSGS_PER_PAGE
// messages; scrolling up to the trigger fetches the next older chunk.
const MSGS_PER_PAGE = 30;
// {sid, brain, ts, id, con, dangTai}: ts/id point at the OLDEST message
// currently shown.
let oldestMsgEl = null;
let olderPrompt = null,
	newMsgObserver = null;

// -- A single bad message must not truncate a chat -- A customer saw a stale
// last message on desktop for a week while the phone showed newer ones, and one
// 193-message chat would not open at all. Rendering ran every message inside one
// try/catch that swallowed errors, so a message the renderer choked on halted
// drawing there, leaving the screen on an older message with nothing logged. Now
// each message renders independently; a failing one is shown as plain text and
// reported to the Health page.
function reportClientError(place, failure) {
	try {
		if (window.NaotaLoiMayKhach && window.NaotaLoiMayKhach.report)
			window.NaotaLoiMayKhach.report(place, failure);
	} catch (err) {}
	try {
		console.error('[naota] ' + place, failure);
	} catch (err) {}
}
// Renders a stored message as plain text: no markdown, no cards, hidden blocks
// stripped. Returns its convo entry.
function drawPlainMsg(msg, brainPath) {
	if (!msg || (msg.role !== 'user' && msg.role !== 'assistant')) return null;
	const timeMs = msg.ts ? Math.round(msg.ts * 1000) : 0;
	const rawText = String(msg.content || '');
	let txt = rawText;
	try {
		txt = (msg.role === 'user' ? chuNguoiGo(rawText) : rawText)
			.replace(/<!--[\s\S]*?-->/g, '')
			.trim();
	} catch (err) {}
	const elem = document.createElement('div');
	elem.className = 'msg ' + (msg.role === 'user' ? 'msg-user' : 'msg-naota') + ' msg-plain';
	if (msg.role === 'user') elem.dataset.text = txt;
	const bubbleEl = document.createElement('div');
	bubbleEl.className = 'bubble';
	bubbleEl.textContent = txt;
	elem.appendChild(bubbleEl);
	appendToChat(elem);
	return msg.role === 'user'
		? { role: 'user', text: txt, atts: [], ts: timeMs }
		: {
				role: 'naota',
				text: txt,
				atts: [],
				ts: timeMs,
				brain: brainPath,
				mid: msg.id,
				sha: msg.content_sha || '',
			};
}
// Renders one stored message via `draw`; on an exception it reports and falls
// back to plain text, unless the bubble already appeared and only something
// added after it failed.
function drawSafely(drawFn, msg, brainPath) {
	const countBefore = chatArea.querySelectorAll('.msg').length;
	try {
		return drawFn();
	} catch (err) {
		reportClientError('chat.message', err);
		if (chatArea.querySelectorAll('.msg').length > countBefore) return null;
		try {
			return drawPlainMsg(msg, brainPath);
		} catch (err2) {
			return null;
		}
	}
}

// Renders ONE stored message and returns its convo entry (null if skipped). Used
// both when opening a chat and when loading older pages. convo is persisted for
// the next F5, so it receives the CLEAN text, never the version containing
// hidden blocks.
function drawStoredMsg(msg, ownerBrain, ownerSid) {
	const timeMs = msg.ts ? Math.round(msg.ts * 1000) : 0; // server stores epoch seconds (sessions.py)
	if (msg.role === 'user') {
		// The server keeps only the sent TEXT (with its context block), not a separate
		// attachment list. Recover attachments from that block; otherwise reopening a
		// conversation drops images and files from the bubble, and the user cannot see
		// what they sent (a bug that occurred).
		const cleanText = chuNguoiGo(msg.content || '');
		const previousRounds =
			window.NaotaLenh && window.NaotaLenh.docVong
				? window.NaotaLenh.docVong(msg.content || '')
				: null;
		if (previousRounds) {
			addGoalRound(previousRounds, false);
			return { role: 'user', text: cleanText, atts: [], ts: timeMs, goalRound: previousRounds };
		}
		const parsedAtts = readAttachments(msg.content || '');
		// The Naota Gate sender ("from ChatGPT") is parsed from the stored text, which
		// still includes its block.
		const elm = appendUserMessage(cleanText, parsedAtts, timeMs, gateSource(msg.content || ''));
		addTimestamp(elm, msg);
		if (
			msg.voice_metadata &&
			msg.voice_metadata.response_policy === 'ack_only' &&
			!msg.voice_metadata.answer_requested
		)
			drawVoiceReceipt(elm, { ...msg.voice_metadata, session_id: activeSid });
		// Emoji the chat's assistant placed on this message (read-only chips beneath the
		// bubble).
		const agentReacts = (msg.agent_reactions || []).length ? msg.agent_reactions : null;
		try {
			if (agentReacts && window.NaotaChatReactions && window.NaotaChatReactions.markUser) {
				window.NaotaChatReactions.markUser(elm, { sid: ownerSid, mid: msg.id, list: agentReacts });
			}
		} catch (err) {}
		return {
			role: 'user',
			text: cleanText,
			atts: parsedAtts,
			ts: timeMs,
			voice_metadata: msg.voice_metadata,
			mid: msg.id,
			agentReactions: agentReacts || undefined,
		};
	}
	// ownerBrain is the chat's own brain, so images in a chat belonging to another
	// brain still resolve; it is kept in convo as well.
	if (msg.role === 'assistant') {
		const elm = addAssistantMessage(msg.content || '', timeMs, ownerBrain);
		addTimestamp(elm, msg);
		// Message id, content_sha and reactions travel with both the bubble and convo,
		// so reacting works and survives F5.
		const record = {
			role: 'naota',
			text: msg.content || '',
			atts: [],
			ts: timeMs,
			brain: ownerBrain,
			mid: msg.id,
			sha: msg.content_sha || '',
			reaction: msg.reaction || null,
		};
		record.pinned = !!msg.pinned; // pinned into the chat contents (marks rail)
		try {
			if (window.NaotaChatReactions && !elm.classList.contains('msg-nho'))
				window.NaotaChatReactions.attach(elm, {
					sid: ownerSid,
					mid: msg.id,
					sha: msg.content_sha || '',
					brain: ownerBrain,
					reaction: msg.reaction || null,
					entry: record,
				});
		} catch (err) {}
		if (msg.pinned) setPinned(elm, true);
		return record;
	}
	return null;
}

// Stored time (epoch seconds) on a rendered message: a history search hit opens
// the chat at that point (chat-search-jump.js).
function addTimestamp(elm, msg) {
	if (elm && msg.ts) elm.dataset.ts = String(msg.ts);
}

// Keeps the view stuck to the BOTTOM briefly after a chat opens: the list grows
// over a few frames (marks rail, old images loading), and a single scrollTop
// once left a 120-message chat 174px above its last answer. Releases as soon as
// the owner scrolls, or when a search hit opened the chat at its message
// (pinStopAt).
let pinStopAt = -1;
function pinBottom(token, holdMs) {
	const deadline = Date.now() + (holdMs || 700);
	let quit = false;
	const releaseHold = () => {
		quit = true;
	};
	chatArea.addEventListener('wheel', releaseHold, { passive: true });
	chatArea.addEventListener('touchmove', releaseHold, { passive: true });
	const run = () => {
		chatArea.removeEventListener('wheel', releaseHold);
		chatArea.removeEventListener('touchmove', releaseHold);
	};
	const beat = () => {
		if (token === pinStopAt) {
			run();
			return;
		}
		if (quit || token !== openCounter) {
			run();
			return;
		}
		stickToBottom(true);
		if (Date.now() < deadline) requestAnimationFrame(beat);
		else run();
	};
	requestAnimationFrame(beat);
}

// The FIRST bubble in the view. Reverse insertion must anchor to it, not to
// firstChild: the top of the view holds pre-placed fixtures (#chatMarks) that
// would count as first, and inserting ahead pushes them out of place. With no
// messages it returns null and appendToChat falls back to inserting before
// #newMsgBtn.
function chatTop() {
	return chatArea.querySelector('.msg');
}

function removeOlderPrompt() {
	if (newMsgObserver) {
		try {
			newMsgObserver.disconnect();
		} catch (err) {}
		newMsgObserver = null;
	}
	if (olderPrompt && olderPrompt.parentNode) olderPrompt.parentNode.removeChild(olderPrompt);
	olderPrompt = null;
}

// The trigger sits at the TOP of the view, serving both as the observation point
// for auto-loading and as a manual button. Inserted only when older messages
// DEFINITELY exist: `.transcript:empty::after` is the "Nói hoặc gõ để bắt đầu"
// prompt, and a permanent child node would silently hide it (the same trap noted
// for #newMsgBtn).
function showOlderPrompt() {
	removeOlderPrompt();
	if (!oldestMsgEl || !oldestMsgEl.con) return;
	const obj = document.createElement('div');
	obj.className = 'older-seed';
	obj.innerHTML = `<button type="button" class="older-btn">${escapeHtml(window.t('app.older_load'))}</button>`;
	obj.querySelector('.older-btn').onclick = () => loadEarlierMsgs();
	chatArea.insertBefore(obj, chatTop());
	olderPrompt = obj;
	if (typeof IntersectionObserver !== 'function') return; // without it, the manual button still works
	newMsgObserver = new IntersectionObserver(
		(levels) => {
			if (levels.some((msg) => msg.isIntersecting)) loadEarlierMsgs();
		},
		{ root: chatArea, rootMargin: '240px 0px 0px 0px' },
	);
	newMsgObserver.observe(obj);
}

async function loadEarlierMsgs() {
	const snap = oldestMsgEl;
	if (!snap || !snap.con || snap.dangTai) return;
	snap.dangTai = true;
	const olderBtn = olderPrompt && olderPrompt.querySelector('.older-btn');
	if (olderBtn) {
		olderBtn.disabled = true;
		olderBtn.textContent = window.t('app.older_loading');
	}
	try {
		const entry =
			`/sessions/${encodeURIComponent(snap.sid)}/messages?limit=${MSGS_PER_PAGE}&tools=0` +
			`&before_ts=${encodeURIComponent(snap.ts)}&before_id=${encodeURIComponent(snap.id)}`;
		const obj = await (await fetch(entry)).json();
		// If the session changed meanwhile, this chunk belongs to another chat: discard
		// it rather than inserting it wrongly.
		if (!oldestMsgEl || oldestMsgEl !== snap || snap.sid !== activeSid || !obj || obj.error) return;
		const list = obj.messages || [];
		if (!list.length) {
			snap.con = false;
			removeOlderPrompt();
			return;
		}
		// Preserve scroll position: measure distance from the view's BOTTOM before
		// inserting and restore it after, since content added above grows scrollHeight
		// by exactly that amount. Measuring by scrollTop would be wrong.
		const distFromBottom = chatArea.scrollHeight - chatArea.scrollTop;
		insertingOlder = true;
		olderAnchor = olderPrompt ? olderPrompt.nextSibling : chatTop();
		const added = [];
		outsideAlpine(() =>
			list.forEach((msg) => {
				const run = drawSafely(() => drawStoredMsg(msg, snap.brain, snap.sid), msg, snap.brain);
				if (run) added.push(run);
			}),
		);
		olderAnchor = null;
		insertingOlder = false;
		chatLog = added.concat(chatLog);
		snap.ts = list[0].ts;
		snap.id = list[0].id;
		snap.con = !!obj.has_more;
		// Rebuild the trigger (or remove it when nothing is left) BEFORE restoring
		// scroll, so the height is final when measured; removing it afterwards shifts
		// the view up by its height. Rebuild instead of reusing: IntersectionObserver
		// does NOT fire again while a node stays continuously visible, so a chunk
		// shorter than the view would get stuck and further scrolling would load
		// nothing. A fresh observe() always yields an initial callback.
		showOlderPrompt();
		chatArea.scrollTop = chatArea.scrollHeight - distFromBottom;
		saveSession();
	} catch (err) {
		if (olderBtn) {
			olderBtn.disabled = false;
			olderBtn.textContent = window.t('app.older_load');
		}
	} finally {
		snap.dangTai = false;
		insertingOlder = false;
		olderAnchor = null;
	}
}

// == Chat sessions stored in the DB (History panel, called by sessions-ui.js
// through window.NaotaSessions) ==
let openCounter = 0;

// -- Cache of opened sessions -- Switching between chats used to always wait for
// a network round trip (150-400ms through Cloudflare, 1-2 seconds when the
// server was busy) before painting. Now the last chunk of a few recent chats
// stays in memory: reopening paints from it IMMEDIATELY while asking the server
// for a fresh copy, redrawing only if it differs (no flicker). Hovering or
// touching a list item also fetches ahead (warmSession), so even the FIRST
// open is often ready. It holds 50 chats, persists in this browser across
// reloads (chat-cache.js), and has no 5-minute expiry. The copy only ever serves
// the first paint: the server is always asked and the chat redrawn when its
// answer differs, so stale data cannot stick.
const SESSION_CACHE_LIMIT = 50;
const SESSION_CACHE_AGE = 7 * 24 * 3600 * 1000;
const PREFETCH_FRESH_MS = 15 * 1000; // a prefetch this fresh is reused without asking again
const WARM_LIMIT = 8; // chats the history list prewarms once the page is idle
const WARM_FRESH_FOR = 10 * 60 * 1000; // ...unless a copy at least this fresh is already kept
const sessionCache = new Map(); // id -> { sess, at }
const sessionLoads = new Map(); // id -> Promise<sess> (dedupes concurrent requests)
let openedSnapshot = null; // { id, len }: convo length at open, to detect changes on leave
const OPEN_SLOW_MS = 8000; // slower answers than this get a notice line
let openNoticeEl = null; // that notice line while visible (showOpenNoticeLine)
// Copies saved by earlier visits, read once at startup (oldest first so the
// newest end up last in LRU order). loadSession only waits on this read
// while racing the server's reply.
let keptChatsPromise = null;
try {
	if (window.NaotaChatCache)
		keptChatsPromise = window.NaotaChatCache.all()
			.then((list) => {
				for (let idx = Math.min(list.length, SESSION_CACHE_LIMIT) - 1; idx >= 0; idx--) {
					if (!sessionCache.has(list[idx].id))
						sessionCache.set(list[idx].id, { sess: list[idx].sess, at: list[idx].at });
				}
			})
			.catch(ignoreError)
			.finally(() => {
				keptChatsPromise = null;
			});
} catch (err) {}

// tools=0: the chat view never displays stored tool calls, and they can make up
// most of the payload (see sessions_get).
function sessionUrl(sessId) {
	return `/sessions/${encodeURIComponent(sessId)}?limit=${MSGS_PER_PAGE}&tools=0`;
}
function writeSessionCache(sessId, session) {
	if (!sessId || !session || session.error) return;
	const stamp = Date.now();
	sessionCache.delete(sessId);
	sessionCache.set(sessId, { sess: session, at: stamp });
	while (sessionCache.size > SESSION_CACHE_LIMIT)
		sessionCache.delete(sessionCache.keys().next().value);
	try {
		if (window.NaotaChatCache) window.NaotaChatCache.put(sessId, session, stamp);
	} catch (err) {}
}
function readSessionCache(sessId) {
	const ev = sessionCache.get(sessId);
	if (!ev) return null;
	if (Date.now() - ev.at > SESSION_CACHE_AGE) {
		sessionCache.delete(sessId);
		return null;
	}
	return ev;
}
// Fingerprint of a message chunk: if equal, the new copy changes nothing on
// screen, so skip the redraw.
function sessionFingerprint(session) {
	const list = (session && session.messages) || [];
	return [session && session.brain, session && session.has_more ? 1 : 0, list.length]
		.concat(
			list.map(
				(msg) =>
					`${msg.id}:${msg.content_sha || (msg.content || '').length}:${msg.reaction ? JSON.stringify(msg.reaction) : ''}:${msg.pinned ? 1 : 0}` +
					`:${msg.agent_reactions ? JSON.stringify(msg.agent_reactions) : ''}`,
			),
		)
		.join('|');
}
function fetchSession(sessId) {
	// A load still pending after STALE_AFTER is not reused. Retry on the Partners page
	// used to attach to the very request that was hanging, so it hung as well; now
	// it queries the server again (the old request still fills the cache if it ever
	// returns).
	const STALE_AFTER = 10 * 1000;
	const current = sessionLoads.get(sessId);
	if (current && Date.now() - (current.at || 0) < STALE_AFTER) return current;
	const prog = fetch(sessionUrl(sessId))
		.then((resp2) => resp2.json())
		.then((session) => {
			if (session && !session.error) writeSessionCache(sessId, session);
			return session;
		})
		.finally(() => {
			if (sessionLoads.get(sessId) === prog) sessionLoads.delete(sessId);
		});
	prog.at = Date.now();
	sessionLoads.set(sessId, prog);
	return prog;
}
// Prefetch one chat (on hover or touch of a list item). Paints nothing, only
// warms the cache.
function warmSession(sessId) {
	if (!sessId || sessId === activeSid) return;
	const ev = sessionCache.get(sessId);
	if (ev && Date.now() - ev.at < PREFETCH_FRESH_MS) return;
	fetchSession(sessId).catch(ignoreError);
}
// Phones lack hover: once the history list is rendered and the page is idle,
// warm its first chats one by one. Skipped on a data-saver connection; a chat
// with a recent enough copy is not requested again.
let warmingUp = false;
function prefetchMany(idList) {
	if (warmingUp || !Array.isArray(idList)) return;
	try {
		if (navigator.connection && navigator.connection.saveData) return;
	} catch (err) {}
	const nowTs = Date.now();
	const toFetch = idList
		.filter((sessId) => {
			const ev = sessId && sessionCache.get(sessId);
			return (
				sessId &&
				sessId !== activeSid &&
				!sessionLoads.has(sessId) &&
				!(ev && nowTs - ev.at < WARM_FRESH_FOR)
			);
		})
		.slice(0, WARM_LIMIT);
	if (!toFetch.length) return;
	warmingUp = true;
	const onIdle = (callback) =>
		typeof requestIdleCallback === 'function'
			? requestIdleCallback(callback, { timeout: 2000 })
			: setTimeout(callback, 400);
	const step = () => {
		const sessId = toFetch.shift();
		if (!sessId) {
			warmingUp = false;
			return;
		}
		onIdle(() => {
			fetchSession(sessId).catch(ignoreError).finally(step);
		});
	};
	step();
}
// Leaving a chat that gained messages (sent by us or answered by Naota) leaves
// the cached copy stale. Request the new copy immediately rather than discarding
// the old one: discarding is why returning to the chat being taught always
// waited on the server, while now the copy is usually fresh before the owner
// comes back.
function forgetSessionIfChanged() {
	if (openedSnapshot && openedSnapshot.id === activeSid && chatLog.length !== openedSnapshot.len) {
		fetchSession(openedSnapshot.id).catch(ignoreError);
	}
}

async function loadSession(sessId, isCurrent, options) {
	// A call survives a chat switch (see callSessionId); it ends only via the Hang up
	// button, the mascot, Esc or a brain change. With no call running, this simply
	// cancels capture like before.
	if (talkMode) dropOldSessionWork();
	else stopHandsFree();
	const token = ++openCounter;
	clearOpenNotice();
	forgetSessionIfChanged();
	const stillValid = () => token === openCounter && (!isCurrent || isCurrent());
	// Speed: a chat the caller just made (Partners page, New conversation) holds no
	// messages yet, so fetching them cost a pointless back-to-back round trip. Paint
	// it blank immediately.
	if (options && options.empty) {
		const emptySess = { messages: [], has_more: false, brain: currentBrainPath() };
		writeSessionCache(sessId, emptySess);
		repaintSession(sessId, emptySess, token, false);
		return;
	}
	// Stage 2: from the second switch onward, every read a chat switch triggers
	// (messages, model bar, jobs strip, coding and GitHub chips) goes out as one
	// batch (fetch-gop.js visit).
	try {
		if (window.NaotaFetchGop && window.NaotaFetchGop.visit)
			window.NaotaFetchGop.visit('chat', { sid: sessId });
	} catch (err) {}
	// A cached copy exists: paint it now, then diff against the fresh one.
	let cachedSess = readSessionCache(sessId);
	const freshLoad = fetchSession(sessId); // always query the server, cache or not
	if (!cachedSess && keptChatsPromise) {
		// Right after a reload the cached copies may still be loading from IndexedDB, so
		// use whichever settles first.
		await Promise.race([keptChatsPromise, freshLoad.catch(ignoreError)]);
		if (!stillValid()) return;
		cachedSess = readSessionCache(sessId);
	}
	let paintedText = '';
	if (cachedSess) {
		repaintSession(sessId, cachedSess.sess, token, false);
		paintedText = sessionFingerprint(cachedSess.sess);
	}
	// A user found that a slow or failing server reply gave no feedback: the cached
	// copy looked current and an uncached chat never opened. Now a late or failed
	// reply puts a single line with a Retry button under the chat; a reply that
	// arrives later still renders and clears it.
	const slowTimer = setTimeout(() => {
		if (stillValid()) showOpenNoticeLine(sessId, cachedSess ? 'stale' : 'slow');
	}, OPEN_SLOW_MS);
	try {
		const session = await freshLoad;
		if (!stillValid()) return;
		if (!session || session.error) {
			if (session && session.error === 'not found') {
				sessionCache.delete(sessId);
				try {
					if (window.NaotaChatCache) window.NaotaChatCache.del(sessId);
				} catch (err) {}
			}
			showOpenNoticeLine(sessId, cachedSess ? 'stale' : 'failed');
			return;
		}
		clearOpenNotice();
		// Fresh copy matches what is painted: leave the screen alone (no flicker, scroll
		// position kept).
		if (paintedText && paintedText === sessionFingerprint(session)) return;
		// The user sent something while we waited (the convo grew): do not wipe the turn
		// they are looking at.
		if (
			paintedText &&
			openedSnapshot &&
			openedSnapshot.id === sessId &&
			chatLog.length !== openedSnapshot.len
		)
			return;
		repaintSession(sessId, session, token, !!paintedText);
	} catch (err) {
		// Either fetch-gop.js gave up retrying on a dead network, or JSON came back as
		// an HTML error page.
		if (stillValid()) showOpenNoticeLine(sessId, cachedSess ? 'stale' : 'failed');
	} finally {
		clearTimeout(slowTimer);
	}
}

// Notice shown when a chat cannot be refreshed (see loadSession). `kind`
// values: "slow" = nothing painted yet for the chosen chat and the server is
// lagging; "stale" = a browser-kept copy is shown without the latest messages;
// "failed" = the chat could not load at all.
function clearOpenNotice() {
	if (openNoticeEl && openNoticeEl.parentNode) openNoticeEl.parentNode.removeChild(openNoticeEl);
	openNoticeEl = null;
}
function showOpenNoticeLine(sessId, noticeKind) {
	clearOpenNotice();
	const elm = document.createElement('div');
	elm.className = 'msg msg-ghichu msg-open-notice';
	elm.setAttribute('role', 'status');
	const txt = document.createElement('span');
	const noticeKeys = { slow: 'app.open_slow', stale: 'app.open_stale', failed: 'app.open_failed' };
	txt.textContent = window.t(noticeKeys[noticeKind] || noticeKeys.failed);
	const button = document.createElement('button');
	button.type = 'button';
	button.className = 'older-btn';
	button.textContent = window.t('app.open_retry');
	button.onclick = () => {
		clearOpenNotice();
		sessionLoads.delete(sessId); // do not reuse the stuck read: fetch fresh
		loadSession(sessId);
	};
	elm.appendChild(txt);
	elm.appendChild(button);
	appendToChat(elm);
	stickToBottom();
	openNoticeEl = elm;
}

// `isUpdate`: a second paint of the same chat because the fresh copy differs from
// the cached one. Work tied to SWITCHING chats (announcing the list, clearing
// the jobs strip) already ran on the first paint, so skip it here.
function repaintSession(sessId, session, token, isUpdate) {
	try {
		try {
			if (!isUpdate) hideSuggest();
		} catch (err) {} // tests extract this function on its own
		chatLog = [];
		clearActivity();
		removeOlderPrompt();
		chatArea.innerHTML = '';
		const list = session.messages || [];
		buildingBatch = true;
		try {
			outsideAlpine(() =>
				list.forEach((msg) => {
					const run = drawSafely(
						() => drawStoredMsg(msg, session.brain, sessId),
						msg,
						session.brain,
					);
					if (run) chatLog.push(run);
				}),
			);
		} finally {
			buildingBatch = false;
		}
		paintUnacked(sessId, list);
		oldestMsgEl = list.length
			? {
					sid: sessId,
					brain: session.brain,
					ts: list[0].ts,
					id: list[0].id,
					con: !!session.has_more,
					dangTai: false,
				}
			: null;
		showOlderPrompt();
		// a chat from another brain (via the bell, history or a link) labels its owner.
		if (session.brain_ui && session.brain_ui !== graphSource.value)
			drawBrainLabel(session.brain_name || '', session.brain_ui);
		activeSid = sessId; // next send resumes this exact session on server
		try {
			if (window.NaotaInbox) window.NaotaInbox.docPhien(sessId);
		} catch (err) {}
		// This session is generating in the BACKGROUND: attach the LIVE bubble (with
		// what has streamed so far) so the user keeps watching it.
		const run = turns[sessId];
		if (run && run.running) {
			// returning to a chat whose turn has produced no text yet (thinking, running
			// tools) used to show an empty answer bubble above the activity chip. Paint the
			// steps so far, add a bubble only once text exists (the "stream" frame creates
			// it with the first words), then the chip. Mirrors repaintRunningTurn.
			if (run.buocEl) appendToChat(run.buocEl);
			run.bubble = null;
			if (run.text) {
				run.bubble = makeStreamBubble();
				run.bubble.dataset.md = run.text;
				run.bubble.querySelector('.bubble').innerHTML = markdownToHtml(
					run.text,
					undefined,
					run.bubble.dataset.anhV,
				);
			}
			showActivity(
				run.text
					? Icons.msg('pen-line', window.t('app.act_writing'))
					: window.t('app.act_thinking'),
			);
			applyActions(turnTaker.turnStart());
		} else {
			applyActions(turnTaker.turnDone()); // idle session: don't stay stuck on "thinking"
		}
		// This session waits for the subscription quota to reopen: add the "auto rerun"
		// tag under the last message.
		try {
			if (window.NaotaResume) window.NaotaResume.renderFor(sessId);
		} catch (err) {}
		saveSession();
		openedSnapshot = { id: sessId, len: chatLog.length };
		stickToBottom(true);
		pinBottom(token);
		syncBusyUi();
		if (isUpdate) return;
		announceSessions('open');
		// The jobs strip marks jobs belonging to this chat by chat_id, so a session
		// switch makes it wrong instantly. Clear and refetch rather than leave the
		// previous session's chips up for a few seconds.
		try {
			if (window.NaotaBackground) window.NaotaBackground.reset();
		} catch (err) {}
	} catch (err) {
		// Errors are still caught (a single faulty extra must not crash the chat page),
		// just no longer hidden.
		try {
			reportClientError('chat.open', err);
		} catch (err2) {}
	}
}
// Reset the chat pane to a blank "new conversation" state; used by the + New
// conversation button and on a BRAIN SWITCH (input is not focused, so a brain
// switch does not pop the mobile keyboard).
function clearChatView() {
	// a blank chat view also keeps a call alive (the call stays in its own
	// conversation, see callSessionId): leaving the Partners page opens one, which used
	// to drop the call. A brain switch still hangs up, at its own call site.
	if (talkMode) dropOldSessionWork();
	else stopHandsFree();
	forgetSessionIfChanged();
	try {
		hideSuggest();
	} catch (err) {} // tests extract this function on its own
	chatLog = [];
	clearActivity(); // clear chip and timer before blanking the pane
	oldestMsgEl = null;
	removeOlderPrompt();
	chatArea.innerHTML = '';
	activeSid = null;
	saveSession();
	announceSessions();
	syncBusyUi();
	try {
		if (window.NaotaBackground) window.NaotaBackground.reset();
	} catch (err) {}
}
// Speed: empty the chat view the moment New conversation is clicked on the
// Partners page, while the server creates the chat; previously the old chat
// lingered until the new one returned, which felt laggy. Deliberately silent:
// nothing is saved or announced, the following open handles both.
function clearChat() {
	openCounter++;
	if (talkMode) dropOldSessionWork();
	else stopHandsFree();
	forgetSessionIfChanged();
	try {
		hideSuggest();
	} catch (err) {} // tests extract this function on its own
	chatLog = [];
	clearActivity();
	oldestMsgEl = null;
	removeOlderPrompt();
	chatArea.innerHTML = '';
	activeSid = null;
	syncBusyUi();
}
function startNewChat() {
	openCounter++;
	// Does NOT reset the server or touch running turns of other sessions; they keep
	// going in the background and save themselves, reopen them from History. This
	// only shows an empty pane for a new chat (the id is minted on send).
	clearChatView();
	try {
		chatInput.focus();
	} catch (err) {}
}
// older and hold are for chat-search-jump.js; hold() suspends pinning to the
// bottom on open and following the end.
window.NaotaSessions = {
	open: loadSession,
	new: startNewChat,
	blank: clearChat,
	brain() {
		return currentBrainPath();
	},
	current: () => activeSid,
	prefetch: warmSession,
	prefetchMany: prefetchMany,
	older: fetchOlderPage,
	hold: () => {
		pinStopAt = openCounter;
		scrollCtl.setStuck(false);
	},
};
// Tell other UI (the History sidebar in the chat workspace) that the session or
// list changed. Speed: `reason` "open" means only the visible chat changed (a
// switch) and no message was added, so listeners that count or list messages
// (history list, unread and job counts) skip their network call.
function announceSessions(why2) {
	try {
		const evt =
			typeof CustomEvent === 'function'
				? new CustomEvent('naota:sessions-changed', { detail: { reason: why2 || '' } })
				: new Event('naota:sessions-changed');
		window.dispatchEvent(evt);
	} catch (err) {}
}

// Button row under a bubble (time + rewind / quote / copy). The real one lives
// in chat-acts.js so node can test it; this is only a fallback while that file
// has not loaded.
function actsHtml(speaker, timeMs, resendable) {
	return window.NaotaActs ? window.NaotaActs.actsHtml(speaker, timeMs, resendable) : '';
}
// An image-only message has no text to resend. For a Naota message, the deciding
// part is the QUESTION right above it, so look at the latest user message
// already in the pane (appendToChat inserts in order, so it is present by now).
function latestUserText() {
	const userEls = chatArea.querySelectorAll('.msg-user');
	const elm = userEls.length ? userEls[userEls.length - 1] : null;
	return elm ? elm.dataset.text || '' : '';
}
// A missing ts means "now"; restored messages pass their real ts, or 0 for ones
// saved before timestamps existed (hides the time). The prefixes below mark
// blocks the dashboard itself puts in front of a message before sending (pinned
// file, attached paths, the "[SKILL: " block from chat-slash.js, "[CUSTOMER
// CHAT:" for a "Talk to the agent" turn from inbox_agent_chat.py). They instruct
// the model and are hidden from the bubble. test_dinh_kem_khong_roi.js reads this
// list from the source to run readAttachments under node. The Naota Gate block stays LAST because GATE_BLOCK takes it from the
// end.
const CONTEXT_BLOCKS = [
	'[FILE ĐANG MỞ trong trình sửa của Naota:',
	'[File đính kèm',
	'[NGỮ CẢNH GIAO DIỆN:',
	'[SKILL: ',
	'[CHẾ ĐỘ KẾ HOẠCH:',
	'[MỤC TIÊU:',
	'[CUSTOMER CHAT:',
	'[GỬI QUA NAOTA GATE:',
];
// messages an external AI (ChatGPT, Claude...) posts via Naota Gate begin with
// "[GỬI QUA NAOTA GATE: <name>. ...]" (server/chat_bridge.py). Like other blocks
// it is removed; this recovers the name so the bubble can show the sender.
const GATE_BLOCK = CONTEXT_BLOCKS[CONTEXT_BLOCKS.length - 1]; // Naota Gate block, last entry in the list
function gateSource(txt) {
	const run = String(txt == null ? '' : txt).replace(/^\s+/, '');
	if (!run.startsWith(GATE_BLOCK + ' ')) return '';
	const msg = /^([^.\]\n]{1,40})/.exec(run.slice(GATE_BLOCK.length + 1));
	return msg ? msg[1].trim() : '';
}

// Recover exactly what the user typed by removing those blocks. Typing hands
// clean text to `appendUserMessage`, but reopening a chat (F5, the list) builds
// bubbles from the stored server text, which includes the blocks; the
// pinned-file block is resent every turn, so without this long chats filled with
// machine-only bubbles and identical rail marks. Stripping here, the single
// entry point for user bubbles, also cleans `dataset.text` for its readers: the
// marks rail, resend and edit-question (which used to resend the blocks plus a
// new copy).
function chuNguoiGo(txt) {
	let str = String(txt == null ? '' : txt);
	for (let pass2 = 0; pass2 < 4; pass2++) {
		// pinned and attachment blocks may be nested
		const run = str.replace(/^\s+/, '');
		if (!CONTEXT_BLOCKS.some((keyName) => run.startsWith(keyName))) break;
		const idx = run.indexOf(']\n\n');
		if (idx < 0) break; // no closing marker: keep all, don't cut the question
		str = run.slice(idx + 3);
	}
	return str;
}
// The reverse of chuNguoiGo: recover the ATTACHMENT LIST from the "[File đính
// kèm ...]" block sendMessage put at the start of the message. The server stores
// only the sent text, not attachments separately, so this is the only way a
// reopened chat still shows images and file cards. Each "- <stage path>" line is
// one file; the name is the last path segment (both "/" and "\" accepted since
// the server may run Windows). Images point to /upload/raw?name=<name>, the same
// URL /upload returned at upload time, so they reopen exactly as sent; once the
// stage is cleaned they fall into the usual "can no longer be viewed" frame.
const IMAGE_EXT_RE = /\.(png|jpe?g|gif|webp|bmp)$/i;
function readAttachments(txt) {
	const result2 = [];
	let str = String(txt == null ? '' : txt);
	for (let pass2 = 0; pass2 < 4; pass2++) {
		const run = str.replace(/^\s+/, '');
		if (!CONTEXT_BLOCKS.some((keyName) => run.startsWith(keyName))) break;
		const idx = run.indexOf(']\n\n');
		if (idx < 0) break;
		const block = run.slice(0, idx);
		if (block.startsWith('[File đính kèm')) {
			block.split('\n').forEach((lineText) => {
				const msg = /^- (.+)$/.exec(lineText.trim());
				if (!msg) return;
				const nameKey = msg[1].trim().split(/[\\/]/).pop();
				if (!nameKey) return;
				result2.push({
					name: nameKey,
					kind: IMAGE_EXT_RE.test(nameKey) ? 'image' : 'file',
					url: '/upload/raw?name=' + encodeURIComponent(nameKey),
				});
			});
		}
		str = run.slice(idx + 3);
	}
	return result2;
}
window.NaotaChuNguoiGo = chuNguoiGo; // reused by console.js for chat previews

// Attached images and files render INSIDE the user's bubble. They used to use
// `URL.createObjectURL(file)`, a URL that lives only in the current tab and that
// `dropAttachments()` revoked right after sending: the image broke immediately,
// vanished on F5 (history kept only name and type) and could not be enlarged.
// They now point at `/upload/raw`, the actual file in the server's temp stage
// folder, so they survive a reload, and are wrapped in `a.nt-img-link` to share
// the lightbox with all other images. Staging is a transit area cleared after a
// few days; a 404 image must not stay a broken box, `patchBrokenImages` turns it into a
// frame that says plainly it is gone.
function attachmentsMarkup(attList) {
	if (!attList || !attList.length) return '';
	return (
		`<div class="msg-attach">` +
		attList
			.map((item) => {
				const link = item.url || item.preview || '';
				if (item.kind === 'image' && link) {
					const escapedUrl = escapeHtml(link),
						viewedTurn = escapeHtml(item.name || '');
					return (
						`<a class="nt-img-link att-img" href="${escapedUrl}" data-img-ten="${viewedTurn}"` +
						` target="_blank" rel="noopener" data-i18n-title="chat.att_zoom"` +
						` title="${escapeHtml(t('chat.att_zoom'))}">` +
						`<img src="${escapedUrl}" alt="${viewedTurn}" loading="lazy"></a>`
					);
				}
				// An image with no URL at all (old message from an earlier build, only name and
				// type): say it can't be viewed again rather than pretending it is a normal
				// attachment.
				if (item.kind === 'image') return isImageExpired(item.name);
				return `<span class="file-tag">${ic('file-text')} ${escapeHtml(item.name || '')}</span>`;
			})
			.join('') +
		`</div>`
	);
}
// `data-i18n*` goes ALONGSIDE the already translated text, not in place of it:
// the dictionary is fetched, so a message rebuilt on F5 may paint BEFORE it
// arrives, and `t()` then returns the bare key. With this attribute, the
// `applyDom()` pass that runs when the dictionary lands fixes it.
function isImageExpired(nameKey) {
	return (
		`<span class="att-mat" data-i18n-title="chat.att_gone_hint"` +
		` title="${escapeHtml(t('chat.att_gone_hint'))}">` +
		`${ic('image')}<span class="att-mat-ten">${escapeHtml(nameKey || '')}</span>` +
		`<span class="att-mat-note" data-i18n="chat.att_gone">` +
		`${escapeHtml(t('chat.att_gone'))}</span></span>`
	);
}
// The temp file was cleaned, so the image 404s. Swap the <img> for a "can no
// longer be viewed" frame instead of letting the browser draw a broken image box
// (users read that as "the app is broken", not "expired").
function patchBrokenImages(rootEl) {
	if (!rootEl) return;
	rootEl.querySelectorAll('.msg-attach img').forEach((imgEl) => {
		imgEl.addEventListener(
			'error',
			() => {
				const linkEl = imgEl.closest('a.att-img') || imgEl;
				const nameKey = imgEl.getAttribute('alt') || '';
				const tempEl = document.createElement('span');
				tempEl.innerHTML = isImageExpired(nameKey);
				if (linkEl.parentNode) linkEl.replaceWith(tempEl.firstElementChild || tempEl);
			},
			{ once: true },
		);
	});
}

function appendUserMessage(txt, attList, timeMs, sourceVia) {
	const source = sourceVia || gateSource(txt);
	txt = chuNguoiGo(txt);
	const elem = document.createElement('div');
	elem.className = 'msg msg-user';
	elem.dataset.text = txt || ''; // keep the original text so rewind is exact
	const attMarkup = attachmentsMarkup(attList);
	// Long messages (>10 lines or >900 chars) are collapsed behind "Xem thêm"
	// (chat-acts.js, shared with the Team page)
	const longText = window.NaotaActs.isLongText(txt);
	const textMarkup = txt
		? `<div class="utext${longText ? ' clamped' : ''}">${window.NaotaQuote ? window.NaotaQuote.utextHtml(txt, escapeHtml) : escapeHtml(txt)}</div>` +
			(longText ? window.NaotaActs.clampButtonHtml(false) : '')
		: '';
	const sourceLabel = source
		? `<div class="msg-via">${escapeHtml(window.t('chat.via_gate', { src: source }))}</div>`
		: '';
	elem.innerHTML =
		`${sourceLabel}<div class="bubble">${textMarkup}${attMarkup}</div>` +
		actsHtml('user', timeMs === undefined ? Date.now() : timeMs, !!(txt || '').trim());
	if (source) elem.classList.add('msg-gate');
	patchBrokenImages(elem);
	appendToChat(elem);
	stickToBottom(true);
	return elem; // callers add to it (emoji chips, voice receipt)
}
// sending more while Naota works. The message is saved and shown right away; a
// small status line tracks what the server reports: read by the running turn, or
// queued to run right after it.
let addonCounter = 0;
const addonStatusEls = {}; // client_id or "s<steer_id>" -> its status line
// `goal`: a /goal is running in this chat, so the message attaches to it (the
// server never runs it as a separate turn).
function sendAddon(note, files, goalInfo) {
	const chatId = activeSid;
	const fileAtts = (files || []).filter((item) => item.path);
	let message = String(note || '');
	if (fileAtts.length)
		message +=
			(message ? '\n\n' : '') + fileAtts.map((item) => '\uD83D\uDCCE ' + item.path).join('\n');
	if (!message.trim() || !chatId || !chatSocket || chatSocket.readyState !== WebSocket.OPEN)
		return false;
	const clientId = 'bs' + ++addonCounter + '-' + Date.now().toString(36);
	chatInput.value = '';
	chatInput.style.height = 'auto';
	if (fileAtts.length) dropAttachments();
	appendUserMessage(note, fileAtts);
	const userBubbles = chatArea.querySelectorAll('.msg-user'),
		elem = userBubbles[userBubbles.length - 1];
	logTurn('user', message, fileAtts);
	if (elem) {
		elem.classList.add('msg-steer');
		const noteEl = document.createElement('div');
		noteEl.className = 'steer-note';
		noteEl.textContent = window.t('app.steer_sent');
		elem.appendChild(noteEl);
		addonStatusEls[clientId] = noteEl;
	}
	chatSocket.send(
		JSON.stringify({
			action: 'steer',
			session_id: chatId,
			message: message,
			client_id: clientId,
			goal: !!goalInfo,
		}),
	);
	syncBusyUi();
	return true;
}
function addonStatus(pkt) {
	const saveLabel = (elm, labelKey) => {
		if (elm) elm.textContent = window.t(labelKey);
	};
	if (pkt.type === 'steer_ack') {
		const elm = addonStatusEls[pkt.client_id];
		if (elm && pkt.steer_id) addonStatusEls['s' + pkt.steer_id] = elm;
		saveLabel(
			elm,
			pkt.mode === 'live'
				? 'app.steer_live'
				: pkt.mode === 'goal'
					? 'app.steer_goal'
					: 'app.steer_after',
		);
	} else {
		// The running /goal round has read the owner's message, so its verdict now
		// includes it (chat-lenh.js boSungDaDoc).
		if (pkt.type === 'steer_read') {
			try {
				if (window.NaotaLenh) window.NaotaLenh.boSungDaDoc(pkt.session_id);
			} catch (err) {}
		}
		const labelKey =
			pkt.type === 'steer_read'
				? 'app.steer_read'
				: pkt.type === 'steer_dropped'
					? 'app.steer_dropped'
					: 'app.steer_turn';
		(pkt.ids || []).forEach((sessId) => saveLabel(addonStatusEls['s' + sessId], labelKey));
		// A message that waited without a steer id (queue too full) is identified by the
		// client_id it was sent with.
		(pkt.client_ids || []).forEach((each) => saveLabel(addonStatusEls[each], labelKey));
	}
}
// A message sent while Naota is working got read by the running turn
// (steer_read). That turn's step block and answer bubble were painted before the
// message, so the reply appeared ABOVE it and the owner assumed it was ignored.
// The server saves the reply after the message, so move both under it, matching
// what a reload shows. The activity chip stays at the bottom; appendToChat on a
// node already present moves it without redrawing.
function placeTurnLast(run) {
	[run.buocEl, run.bubble].forEach((elm) => {
		if (elm && elm.isConnected) appendToChat(elm);
	});
	if (activityNode && activityNode.isConnected) appendToChat(activityNode);
	stickToBottom();
}
// renders one automatic /goal round as a collapsible line with a Stop goal
// button (HTML from chat-lenh.js). `live`: painted while the goal runs so the
// button is active; restored rounds show it disabled.
function addGoalRound(roundInfo, isLive) {
	const elem = document.createElement('div');
	elem.className = 'msg msg-goal-round';
	const busyNow = !!(isLive && window.NaotaLenh && window.NaotaLenh.dangCoMucTieu());
	elem.innerHTML = window.NaotaLenh.vongHtml(roundInfo, busyNow);
	const button = elem.querySelector('.goal-round-stop');
	if (button)
		button.addEventListener('click', () => {
			if (window.NaotaLenh) window.NaotaLenh.dungMucTieu();
		});
	appendToChat(elem);
	stickToBottom(true);
	return elem;
}
// brain (optional): the brain of the CONVERSATION holding this message; empty
// means the selected brain (new messages). Pass it when rebuilding OLD messages
// so images resolve against their own brain rather than the selected one,
// otherwise opening an old chat from another brain gives 404 images that become
// grey boxes. Plays a reminder's voice note pushed into the open chat; if the
// browser blocks autoplay the player stays for a manual press.
function playReminder(elm, rawText) {
	if (!elm || !/NAOTA_VIEC:[^>]*"kind":\s*"reminder"/.test(rawText)) return;
	const item = elm.querySelector('audio.nt-audio');
	if (!item) return;
	try {
		const prog = item.play();
		if (prog && prog.catch) prog.catch(function () {});
	} catch (err) {
		// autoplay was blocked
	}
}
// (incoming-call.js) handles "Naota calls you at a set time". Answering means
// pressing the mic, and the call's first line asks Naota to read the reminder
// out. If a call is already on, nothing rings and the message just lands in the
// chat.
let incomingOpener = '';
function takeIncomingOpener() {
	const str = incomingOpener;
	incomingOpener = '';
	return str;
}
function incomingFromReminder(rawText) {
	const incomingCall = window.NaotaIncomingCall;
	const each = incomingCall ? incomingCall.parse(rawText) : null;
	if (!each || talkMode) return false;
	incomingCall.show({
		title: each.title,
		t: window.t,
		onAnswer: () => {
			if (talkMode) return;
			const opener = incomingCall.script(each, window.t);
			if (callMode === 'live') {
				incomingOpener = opener;
				voiceBtn.click();
			} else {
				voiceBtn.click();
				if (talkMode) sendMessage(opener);
			}
		},
	});
	return true;
}
function addAssistantMessage(txt, timeMs, brainPath) {
	// Messages pushed by background jobs carry a hidden NAOTA_VIEC block
	// (chat-viec.js): extract it and draw a job CARD (status icon, job name, button
	// to the Tasks page) instead of a plain text bubble.
	const taskInfo = window.NaotaViec ? window.NaotaViec.tach(txt) : { clean: txt, viec: null };
	// Goal card (Resonance M4, chat-resonance.js): extract the NAOTA_RESONANCE block
	// and draw a live card under the bubble.
	const resonance = window.NaotaResonance
		? window.NaotaResonance.tach(taskInfo.clean)
		: { clean: taskInfo.clean, cards: [] };
	taskInfo.clean = resonance.clean;
	// the "Đã nhớ · Hoàn tác" line (chat-nho.js): a pushed message containing a
	// NAOTA_NHO block is rendered as that line.
	const noteInfo = window.NaotaNho
		? window.NaotaNho.tach(taskInfo.clean)
		: { clean: taskInfo.clean, nho: null };
	taskInfo.clean = noteInfo.clean;
	// the "Đã tạo · Hoàn tác" line (chat-doi.js) for schedules, loops, partners,
	// workflows and skills.
	const reminderInfo = window.NaotaDoi
		? window.NaotaDoi.tach(taskInfo.clean)
		: { clean: taskInfo.clean, doi: null };
	taskInfo.clean = reminderInfo.clean;
	const elem = document.createElement('div');
	elem.className = 'msg msg-naota';
	// IMAGE version for this message (see markdownToHtml): a rebuilt old message
	// reuses its own timestamp so a reload still hits the cache, while a new one
	// gets a new stamp so a freshly edited image always reloads.
	elem.dataset.anhV = String(timeMs === undefined ? Date.now() : timeMs || '');
	elem.innerHTML =
		`<div class="bubble">${markdownToHtml(taskInfo.clean, brainPath, elem.dataset.anhV)}</div>` +
		actsHtml('naota', timeMs === undefined ? Date.now() : timeMs, !!latestUserText().trim());
	if (taskInfo.viec) window.NaotaViec.ve(elem, taskInfo.viec);
	for (const each of resonance.cards) window.NaotaResonance.ve(elem, each);
	if (noteInfo.nho) window.NaotaNho.ve(elem, noteInfo.nho);
	if (reminderInfo.doi) window.NaotaDoi.ve(elem, reminderInfo.doi);
	elem.dataset.md = taskInfo.clean || ''; // copy the markdown, minus the background-job marker
	appendToChat(elem);
	stickToBottom();
	return elem;
}
// ERROR bubble. The icon must NOT go through addAssistantMessage: that runs
// content via markdownToHtml, whose renderer escapes HTML, so an <svg> tag would
// show as text and any pre-escaped text would be escaped twice (the user sees
// "&quot;" mid log line). So the text takes the normal markdown path and the
// icon is attached to the bubble as real HTML.
function addErrorMessage(txt) {
	const elem = addAssistantMessage(txt);
	const bubbleEl = elem.querySelector('.bubble');
	if (bubbleEl)
		bubbleEl.insertAdjacentHTML('afterbegin', ic('triangle-alert', { cls: 'ic-warn' }) + ' ');
	return elem;
}
// Reply bubble for a built-in "/" command (chat-lenh.js). LOCAL ONLY: never sent
// to the model or saved in the chat, gone when the tab closes, like a terminal
// command's output. No button row under it (resend / edit / copy) since it is
// not a conversation turn.
function addCommandReply(markdownText) {
	const elem = document.createElement('div');
	elem.className = 'msg msg-naota msg-lenh';
	elem.innerHTML = `<div class="bubble">${markdownToHtml(String(markdownText || ''))}</div>`;
	elem.dataset.md = String(markdownText || '');
	appendToChat(elem);
	stickToBottom(true);
	return elem;
}
function makeStreamBubble() {
	const elem = document.createElement('div');
	elem.className = 'msg msg-naota';
	elem.dataset.anhV = String(Date.now()); // fixed for the whole stream: no image reload per frame
	elem.innerHTML =
		`<div class="bubble"></div>` + actsHtml('naota', Date.now(), !!latestUserText().trim());
	appendToChat(elem);
	stickToBottom();
	return elem;
}
// anhV: the bubble's image "version", appended to its /files/raw image paths.
// Seen in practice: when the AI edits an image and OVERWRITES the same path, the
// chat kept showing the old one until a page reload, because the browser reuses
// an image for an identical URL. One version per bubble suffices: new messages
// always fetch fresh images, old ones keep their URL and are not refetched
// needlessly.
function markdownToHtml(txt, brainPath, imageVersion) {
	// The full renderer (markdown, code highlighting, artifacts) lives in
	// chat-render.js.
	if (typeof window.mdToHtml === 'function')
		return window.mdToHtml(
			txt,
			brainPath,
			imageVersion ? { anhV: String(imageVersion) } : undefined,
		);
	// Fallback while chat-render.js is not loaded: the older compact renderer (no
	// artifacts).
	const escapeText = (str) =>
		str
			.replace(/&/g, '&amp;')
			.replace(/</g, '&lt;')
			.replace(/>/g, '&gt;')
			.replace(/"/g, '&quot;')
			.replace(/'/g, '&#39;');
	const cleanHref = (other) =>
		/^(https?:\/\/|mailto:|\/)/i.test((other || '').trim()) ? other : '';
	// 1) Pull ``` code blocks out into placeholders so nothing else mangles them
	const parts = [];
	txt = txt.replace(/```(?:\w+)?\n?([\s\S]*?)```/g, (whole, errCode) => {
		parts.push(
			`<div class="code-wrap"><button class="code-copy" type="button">⧉ Copy</button><pre class="code-block">${escapeText(errCode.replace(/\n$/, ''))}</pre></div>`,
		);
		return ` B${parts.length - 1} `;
	});

	// 2) Markdown tables |a|b| with a |---| separator row
	txt = txt.replace(/(^\|.+\|[ \t]*\n\|[ \t:|-]+\|[ \t]*\n(?:\|.*\|[ \t]*\n?)*)/gm, (table) => {
		const tableRows = table
			.trim()
			.split('\n')
			.filter((resp2) => resp2.trim());
		const splitCells = (resp2) =>
			resp2
				.replace(/^\||\|$/g, '')
				.split('|')
				.map((each) => each.trim());
		const headCells = splitCells(tableRows[0]);
		const payload = tableRows.slice(2).map(splitCells);
		const headMarkup = headCells.map((each) => `<th>${escapeText(each)}</th>`).join('');
		const rowsMarkup = payload
			.map((resp2) => `<tr>${resp2.map((each) => `<td>${escapeText(each)}</td>`).join('')}</tr>`)
			.join('');
		return ` T${parts.push(`<table class="md-table"><thead><tr>${headMarkup}</tr></thead><tbody>${rowsMarkup}</tbody></table>`) - 1} `;
	});

	// 2b) Images and links go through NUL placeholders so their URLs stay unescaped;
	// vault paths become /files/raw.
	const rawFileUrl = (prog) =>
		`/files/raw?brain=${encodeURIComponent(brainPath || currentBrainPath())}&path=${encodeURIComponent((prog || '').replace(/^\.?\//, ''))}`;
	const resolveImageSrc = (str) => {
		str = (str || '').trim();
		return /^(https?:|data:|blob:|\/)/i.test(str) ? str : rawFileUrl(str);
	};
	const imageTag = (entry, altText) => {
		const safeLink = cleanHref(entry);
		const imgMarkup = `<img class="chat-img" style="max-width:min(100%,440px);border-radius:8px;display:block;margin:6px 0;cursor:zoom-in" src="${escapeText(entry)}" alt="${escapeText(altText || '')}" loading="lazy">`;
		return safeLink
			? `<a href="${escapeText(safeLink)}" target="_blank" rel="noopener">${imgMarkup}</a>`
			: imgMarkup;
	};
	txt = txt.replace(
		/!\[\[([^\]|]+?)(?:\|[^\]]*)?\]\]/g,
		(whole, tname) => ` B${parts.push(imageTag(resolveImageSrc(tname.trim()), tname.trim())) - 1} `,
	);
	txt = txt.replace(
		/!\[([^\]]*)\]\(([^)\s]+)[^)]*\)/g,
		(whole, altText, source2) => ` B${parts.push(imageTag(resolveImageSrc(source2), altText)) - 1} `,
	);
	txt = txt.replace(/\[([^\]]+)\]\(([^)\s]+)[^)]*\)/g, (whole, run, linkHref) => {
		linkHref = linkHref.trim();
		const entry = /^(https?:|mailto:)/i.test(linkHref) ? linkHref : resolveImageSrc(linkHref);
		return ` B${parts.push(`<a href="${escapeText(entry)}" target="_blank" rel="noopener">${escapeText(run)}</a>`) - 1} `;
	});

	// 3) Everything else: escape, then apply inline, list and heading rules
	let markup = escapeText(txt)
		.replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
		.replace(/`(.+?)`/g, '<code>$1</code>')
		.replace(/^#{2,6} (.+)$/gm, '<h3>$1</h3>')
		.replace(/^\s*[-*] (.+)$/gm, '<li>$1</li>')
		.replace(/^\s*\d+[.)] (.+)$/gm, '<li>$1</li>')
		.replace(/(<li>[\s\S]*?<\/li>\n?)+/g, (msg) => `<ul>${msg}</ul>`)
		.replace(/\n{2,}/g, '<br><br>')
		.replace(/\n/g, '<br>');

	// 4) Put the saved blocks and tables back
	markup = markup.replace(/ [BT](\d+) (?:<br>)?/g, (whole, idx) => parts[+idx]);
	return markup;
}
function escapeHtml(run) {
	return run
		.replace(/&/g, '&amp;')
		.replace(/</g, '&lt;')
		.replace(/>/g, '&gt;')
		.replace(/"/g, '&quot;')
		.replace(/'/g, '&#39;');
}
// -- Activity chip inside the transcript. It replaces the old #toolBar, which
// sat outside #chatArea and disappeared when the chat was maximised. The chip is
// a "bubble" of three bouncing dots + status line + seconds counter, always LAST
// in the chat and present in zoom mode too. --
let activityNode = null,
	activityStart = 0,
	activityTick = null;
// Readable durations for long tasks: "45s" -> "1m 56s" -> "1h 30m 40s". A
// background job running tens of minutes showing "1856s" was impossible to read
// at a glance.
function formatElapsed(str) {
	if (str < 60) return str + 's';
	const hours = Math.floor(str / 3600),
		msg = Math.floor((str % 3600) / 60),
		secs = str % 60;
	return (hours ? hours + 'h ' + msg + 'm ' : msg + 'm ') + secs + 's';
}
// Activity chip at the bottom of the chat. The ARGUMENT IS HTML, not plain text:
// several callers include an icon (Icons.msg), so textContent would print the
// raw <svg ...> tag. Server text MUST be passed through escapeHtml first.
function showActivity(markup) {
	if (!activityNode) {
		activityNode = document.createElement('div');
		activityNode.className = 'msg msg-activity';
		const dots = '<i></i>'.repeat(3);
		activityNode.innerHTML = `<div class="act-bubble"><span class="act-dots">${dots}</span><span class="act-text"></span><span class="act-time"></span></div>`;
		activityStart = Date.now();
		activityTick = setInterval(() => {
			if (!activityNode) return;
			const waitedSec = Math.floor((Date.now() - activityStart) / 1000);
			// Hide the number for the first 3s to reduce clutter; slow calls (CLI/MCP) then
			// show how long they have waited
			activityNode.querySelector('.act-time').textContent =
				waitedSec >= 3 ? formatElapsed(waitedSec) : '';
		}, 1000);
	}
	activityNode.querySelector('.act-text').innerHTML = markup || window.t('app.act_processing');
	appendToChat(activityNode); // re-append keeps it last, even below a streaming bubble
	stickToBottom();
}
// Progress block for ONE turn: the list of tools called, placed just above the
// answer bubble. Unlike the chip (a single line where each new step overwrites
// the previous and which is removed at turn end), this block KEEPS every step
// and survives F5. A turn with no tool calls gets no block.
function drawSteps(run, isRunning) {
	if (!run || !window.NaotaSteps || !window.NaotaSteps.tomTat(run.buoc).hien) return null;
	const isNew = !run.buocEl;
	run.buocEl = window.NaotaSteps.ve(run.buocEl, run.buoc, isRunning);
	if (isNew) {
		appendToChat(run.buocEl);
		stickToBottom();
	}
	return run.buocEl;
}
function clearActivity() {
	if (activityTick) {
		clearInterval(activityTick);
		activityTick = null;
	}
	if (activityNode && activityNode.parentNode) activityNode.parentNode.removeChild(activityNode);
	activityNode = null;
}
// the socket reconnected (the phone had switched apps) while the open chat's
// turn is still running server side. The "connection lost" note had replaced the
// activity chip and vanished with it, and frames sent in between were lost, so
// the chat looked frozen until the answer arrived. Redraw the turn: its chip,
// plus the text the server has so far (from `hello`) in its bubble.
function repaintRunningTurn() {
	const chatId = activeSid,
		run = chatId ? turns[chatId] : null;
	if (!run || !run.running) return;
	if (run.text) {
		if (!(run.bubble && run.bubble.isConnected)) run.bubble = makeStreamBubble();
		run.bubble.dataset.md = run.text;
		if (!followActive())
			run.bubble.querySelector('.bubble').innerHTML = markdownToHtml(
				run.text,
				undefined,
				run.bubble.dataset.anhV,
			);
	}
	if (!activityNode)
		showActivity(
			run.text ? Icons.msg('pen-line', window.t('app.act_writing')) : window.t('app.act_thinking'),
		);
	else appendToChat(activityNode); // chip stays under the bubble
	stickToBottom();
}
function markBusy(str) {
	isBusyTurn = str;
	sendBtn.disabled = str || sendBtn.dataset.wsLock === '1';
}
// called by workspace.js after it changes its lock, so send gets disabled for
// the correct reason.
window.NaotaSyncActiveUI = syncBusyUi;
// composer-dictate.js uses the same transient note to report mic issues.
window.NaotaNoteFlash = flashNote;
// the input is cleared or filled from many places (send, restore after a dropped
// connection, slash menu, "ask again"...). Observing the value directly keeps
// the voice chat / send button correct without patching every caller.
(() => {
	if (typeof HTMLTextAreaElement === 'undefined' || !(chatInput instanceof HTMLTextAreaElement))
		return;
	const nativeValue = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value');
	if (!nativeValue || !nativeValue.get || !nativeValue.set) return;
	Object.defineProperty(chatInput, 'value', {
		configurable: true,
		get() {
			return nativeValue.get.call(this);
		},
		set(next) {
			nativeValue.set.call(this, next);
			try {
				refreshStopBtn();
			} catch (err) {}
		},
	});
})();
try {
	refreshStopBtn();
} catch (err) {} // first paint: empty input shows voice chat, not send

// == Smart scrolling == Auto-scroll only when the user is at the bottom; if they
// are reading higher up, do NOT yank them down, show a "↓ Tin mới" button
// (sticky in the chat) to jump instead. The button is inserted lazily on the
// first message so .transcript:empty::after keeps working. The logic (follow
// only at the end, the jump button and its "New messages" look, pausing the
// follow while the mouse is over a message) is in chat-scroll.js, shared with
// the Team chat.
const newMsgButton = document.createElement('button');
newMsgButton.id = 'newMsgBtn';
newMsgButton.type = 'button';

// olderAnchor: when PREPENDING older messages (scrolling up to load more), every
// bubble built must go BEFORE the oldest one shown, not at the end. Setting an
// anchor here avoids adding a parameter to appendUserMessage/addAssistantMessage,
// which are called from a dozen places that would all have to pass it correctly.
let olderAnchor = null,
	insertingOlder = false,
	buildingBatch = false;
function appendToChat(elm) {
	// Speed: bubbles inserted while a whole chat is built (opening from History, F5)
	// or while older messages load above skip the fade-in. With 30-60 bubbles
	// animating together each got its own compositor layer, measured at ~660 ms of
	// layer work per chat switch on a 4x slowed CPU, more than layout and paint
	// combined. Live messages still fade in.
	if ((buildingBatch || insertingOlder) && elm && elm.classList) elm.classList.add('msg-tinh');
	if (newMsgButton.parentNode !== chatArea) chatArea.appendChild(newMsgButton);
	chatArea.insertBefore(elm, olderAnchor || newMsgButton);
}
// Within 90px of the end counts as "at the bottom": keep following and hide the
// button. While older messages are prepended (insertingOlder) chat-scroll.js
// ignores scroll requests via suspended(), so the reader keeps their place.
// While a whole chat is built at once (buildingBatch, on open or F5) the builder
// scrolls once at the end instead of once per bubble, which used to force a
// relayout per message. The flag below is Alpine's documented opt-out:
// hand-built bubbles have no x- directives, so Alpine skips walking them on
// every insert (about 80 ms per 30-message open on a slowed CPU).
chatArea._x_ignoreMutationObserver = true;
// The flag above only covers bubbles added to the chat area itself; content
// written INTO a bubble afterwards is still walked. Building a full chat (or a
// page of older messages) runs inside Alpine.mutateDom, which pauses the
// observer for that synchronous call. Nothing here ever builds an x- directive,
// so nothing gets missed.
function outsideAlpine(callback) {
	const alpineLib = window.Alpine;
	return alpineLib && typeof alpineLib.mutateDom === 'function'
		? alpineLib.mutateDom(callback)
		: callback();
}
const scrollCtl = window.NaotaChatScroll.attach(chatArea, {
	button: newMsgButton,
	msg: '.msg',
	hold: '.msg-acts:hover, .jr-chat:hover',
	near: 90,
	suspended: () => insertingOlder || buildingBatch,
});
function stickToBottom(forced) {
	scrollCtl.toBottom(forced);
}

// Streamed text arrives a few characters at a time. Previously EACH chunk
// rebuilt the markdown of the WHOLE answer, replaced innerHTML and scrolled:
// about 2,700 times for an 8,000 character reply, 1.6 s of CPU on string
// building alone, plus repaints, which froze weak machines. Now the first chunk
// paints at once, then updates are batched to at most one every 60-300 ms
// depending on length. Text still flows smoothly at hundreds of times less cost.
const streamPaintDelay = (num) => (num < 2000 ? 60 : num < 8000 ? 150 : 300);
// Also, only the still-growing part is redrawn. Finished blocks (NaotaStreamCut
// in chat-render.js) are rendered ONCE and kept in the bubble; each flush swaps
// only the nodes after a marker comment. Previously every flush reparsed the
// whole answer and rebuilt the bubble, so the browser relaid 20,000 characters
// each time (a throttled phone logged 43 long tasks for one long reply, none
// with this). The final `response` render still replaces the bubble with a full
// render, so the end result on screen is unchanged.
function fragmentFromHtml(markup) {
	const resp2 = document.createRange();
	resp2.selectNodeContents(document.body);
	return resp2.createContextualFragment(markup);
}
function paintStreamNow(run) {
	run._veLuc = Date.now();
	if (!run.bubble) return;
	const node = run.bubble.querySelector('.bubble');
	if (!node) return;
	const txt = run.text || '',
		imageVersion = run.bubble.dataset.anhV;
	const findCut = typeof window !== 'undefined' ? window.NaotaStreamCut : null;
	if (typeof findCut !== 'function') {
		// no chat-render.js: fall back to whole-bubble rendering
		node.innerHTML = markdownToHtml(txt, undefined, imageVersion);
		if (run.bubble.isConnected) stickToBottom();
		return;
	}
	let snap = node._ntStream;
	// Restart if something else redrew the bubble (marker missing) or the text is
	// not the settled part plus an extension (a new turn reusing the bubble, a
	// rewrite).
	if (
		!snap ||
		snap.mark.parentNode !== node ||
		txt.length < snap.len ||
		txt.slice(0, snap.len) !== snap.src
	) {
		node.textContent = '';
		snap = node._ntStream = { len: 0, src: '', mark: document.createComment('nt-stream-tail') };
		node.appendChild(snap.mark);
	}
	const cutPoint = findCut(txt, snap.len);
	if (cutPoint > snap.len) {
		node.insertBefore(
			fragmentFromHtml(markdownToHtml(txt.slice(snap.len, cutPoint), undefined, imageVersion)),
			snap.mark,
		);
		snap.len = cutPoint;
		snap.src = txt.slice(0, cutPoint);
	}
	while (snap.mark.nextSibling) node.removeChild(snap.mark.nextSibling);
	const rest = txt.slice(snap.len);
	if (rest.trim())
		node.appendChild(fragmentFromHtml(markdownToHtml(rest, undefined, imageVersion)));
	if (run.bubble.isConnected) stickToBottom();
}
function scheduleStreamPaint(run) {
	if (!run || run._veHen) return;
	const waitMs = streamPaintDelay((run.text || '').length) - (Date.now() - (run._veLuc || 0));
	if (waitMs <= 0) {
		paintStreamNow(run);
		return;
	}
	run._veHen = setTimeout(() => {
		run._veHen = 0;
		paintStreamNow(run);
	}, waitMs);
}
function cancelStreamPaint(run) {
	if (run && run._veHen) {
		clearTimeout(run._veHen);
		run._veHen = 0;
	}
}

// == Copy and expand actions == Copy code block / copy message / show more on
// long messages, via event delegation (bubbles rerender constantly while
// streaming, so no per-button handlers). Shared with the Team chat and the code
// block Copy button (chat-acts.js): clipboard API, with a textarea fallback over
// plain HTTP.
function copyText(str) {
	return window.NaotaActs.copy(str);
}
function showCopied(button, labelText) {
	const prevTurn = button.textContent;
	button.innerHTML = ic('check', { cls: 'ic-ok' }) + ' ' + window.t('app.copied');
	setTimeout(() => {
		button.textContent = labelText || prevTurn;
	}, 1200);
}
// Handles a click in a .msg-acts row. Rewind uses the user's ORIGINAL text
// (dataset.text) rather than reading the DOM, since long messages may be
// collapsed and Naota messages are already HTML.
function handleMsgAction(button) {
	const msgNode = button.closest('.msg');
	if (!msgNode) return;
	const action = button.dataset.act;
	if (action === 'quote') {
		// If text inside this message is selected, quote just that; otherwise quote the
		// whole message. For Naota messages use the source markdown (dataset.md) rather
		// than rendered text, so bold, lists and links survive in the quote.
		const selected = window.NaotaActs.selectedIn(msgNode);
		const node = msgNode.querySelector('.bubble');
		const roleLabel = msgNode.classList.contains('msg-naota')
			? window.NaotaVisibleMarkdown(msgNode.dataset.md || (node ? node.innerText : ''))
			: window.NaotaQuote
				? window.NaotaQuote.tach(msgNode.dataset.text || (node ? node.innerText : '')).rest
				: msgNode.dataset.text || '';
		const txt = (selected || roleLabel || '').trim();
		if (!txt) return;
		quoteDraft = { text: txt };
		drawChips();
		try {
			chatInput.focus();
		} catch (err) {}
		return;
	}
	if (action === 'copy') {
		const node = msgNode.querySelector('.bubble');
		// Naota messages keep their source markdown in dataset.md: copy that so a post
		// pasted into a CMS or site keeps headings, bold, links and tables. Hidden
		// metadata exists only on Naota messages; user text is copied verbatim, even if
		// they actually typed HTML comment syntax.
		if (node) {
			const val = msgNode.classList.contains('msg-naota')
				? window.NaotaVisibleMarkdown(msgNode.dataset.md || node.innerText)
				: msgNode.dataset.text || node.innerText;
			copyText(val).then(() => showCopied(button, '⧉'));
		}
		return;
	}
	if (action === 'pin') {
		doiGhim(msgNode, button);
		return;
	}
	if (action === 'speak') {
		readAloud(msgNode, button);
		return;
	}
	// Only USER messages have the rewind button, so the original text always sits on
	// the message itself. An older branch walked up to find the nearest user
	// message; that served the removed "answer the question above again" button on
	// Naota messages.
	const txt = msgNode.dataset.text || '';
	if (!txt) return;
	if (action === 'rewind') rewindFrom(msgNode, txt);
}
// pins an answer into the chat's table of contents (the marks rail shows pinned
// answers among the questions). The bubble gets data-pinned="1" and the convo
// entry stores `pinned`, so a reload from local storage still shows it. Pinning
// changes an attribute, not the chat's children, so the rail is notified with an
// "nt-pins" event on #chatArea.
function setPinned(msgNode, enabled) {
	if (!msgNode) return;
	if (enabled) msgNode.dataset.pinned = '1';
	else delete msgNode.dataset.pinned;
	const node = msgNode.querySelector('.msg-act[data-act="pin"]');
	if (node) {
		node.classList.toggle('on', !!enabled);
		node.title = window.t(enabled ? 'cact.unpin' : 'cact.pin');
	}
	try {
		chatArea.dispatchEvent(new CustomEvent('nt-pins'));
	} catch (err) {}
}
async function doiGhim(msgNode, button) {
	const msgId = msgNode.dataset.mid,
		chatId = msgNode.dataset.sid || activeSid;
	if (!msgId || !chatId || button.disabled) return;
	const enabled = msgNode.dataset.pinned !== '1';
	setPinned(msgNode, enabled); // show at once; revert if the server refuses
	button.disabled = true;
	let passed = false,
		errorText = '';
	try {
		const resp2 = await fetch(
			`/sessions/${encodeURIComponent(chatId)}/messages/${encodeURIComponent(msgId)}/pin`,
			{
				method: 'POST',
				headers: { 'Content-Type': 'application/json' },
				body: JSON.stringify({ pinned: enabled }),
			},
		);
		const obj = await resp2.json().catch(() => ({}));
		passed = resp2.ok && obj.ok;
		errorText = obj.error || '';
	} catch (err) {
		errorText = String(err);
	}
	button.disabled = false;
	if (!passed) {
		setPinned(msgNode, !enabled);
		alert(errorText || window.t('cact.pin_failed'));
		return;
	}
	const record =
		(msgNode._jr && msgNode._jr.entry) ||
		chatLog.find((other) => other && other.role === 'naota' && String(other.mid) === String(msgId));
	if (record) {
		record.pinned = enabled;
		saveSession();
	}
	// Once the server has it, the pin bar above the chat (chat-pins.js) rereads the
	// list.
	try {
		chatArea.dispatchEvent(new CustomEvent('nt-pins-saved'));
	} catch (err) {}
}
// Everything the pin bar above the chat (chat-pins.js) needs from here: the open
// chat, its older messages (tapping a pin not yet loaded pages back to it) and a
// bubble's pin mark when the bar unpins or moves a pin.
window.NaotaChatPinHost = {
	sid: () => activeSid,
	hasOlder: () => !!(oldestMsgEl && oldestMsgEl.con && oldestMsgEl.sid === activeSid),
	busy: () => !!(oldestMsgEl && oldestMsgEl.dangTai),
	loadOlder: () => loadEarlierMsgs(),
	mark(msgId, enabled) {
		const elm = [...chatArea.querySelectorAll('.msg-naota[data-mid]')].find(
			(other) => String(other.dataset.mid) === String(msgId),
		);
		if (elm) setPinned(elm, enabled);
		const record =
			(elm && elm._jr && elm._jr.entry) ||
			chatLog.find(
				(other) => other && other.role === 'naota' && String(other.mid) === String(msgId),
			);
		if (record) {
			record.pinned = enabled;
			saveSession();
		}
	},
};
// reads a single answer aloud regardless of the "read answers aloud" setting
// (force). Pressing again mid-reading stops it; while that answer is being read
// the button shows a stop square.
let readingMsg = null;
function readAloud(msgNode, button) {
	// Pressing the same answer again means stop, even before its first audio arrives
	// (isSpeaking() is still false at that point).
	const readingThis = !!(readingMsg && readingMsg.el === msgNode);
	voice.stopSpeaking();
	if (readingMsg) {
		clearInterval(readingMsg.hen);
		drawReadBtn(readingMsg.btn, false);
		readingMsg = null;
	}
	if (readingThis) return;
	const node = msgNode.querySelector('.bubble');
	const txt = window
		.NaotaVisibleMarkdown(msgNode.dataset.md || (node ? node.innerText : ''))
		.trim();
	if (!txt) return;
	voice.speak(txt, { force: true });
	drawReadBtn(button, true);
	const owner = { el: msgNode, btn: button };
	// Detect the end by polling, since the voice queue has no per-request callback.
	// A grace period covers the gap before the first audio starts, while
	// isSpeaking() is still false.
	const startedAt = Date.now();
	owner.hen = setInterval(() => {
		if (Date.now() - startedAt < 4000 || voice.isSpeaking()) return;
		clearInterval(owner.hen);
		drawReadBtn(button, false);
		if (readingMsg === owner) readingMsg = null;
	}, 500);
	readingMsg = owner;
}
function drawReadBtn(button, enabled) {
	if (!button) return;
	button.classList.toggle('on', !!enabled);
	button.title = window.t(enabled ? 'cact.stop_speak' : 'cact.speak');
	button.innerHTML = ic(enabled ? 'square' : 'volume-2');
}
// Puts a question back in the composer UNSENT so it can be edited first.
function putInComposer(txt) {
	chatInput.value = txt;
	chatInput.style.height = 'auto';
	chatInput.style.height = Math.min(chatInput.scrollHeight, 200) + 'px';
	try {
		chatInput.focus();
		chatInput.setSelectionRange(txt.length, txt.length);
	} catch (err) {}
}
// Rewind: delete this question and everything after it on the server (engine
// threads included), redraw the chat from what remains, and place the question
// back in the composer so the conversation continues from there. It replaces
// "Send again" and "Edit": resending the restored question as is equals the old
// resend. Deletion is permanent, so it confirms first, and it waits while Naota
// is answering (press Stop first).
async function rewindFrom(msgNode, txt) {
	if (isBusyTurn) {
		alert(window.t('cact.rewind_busy'));
		return;
	}
	const chatId = activeSid;
	if (!chatId) {
		putInComposer(txt);
		return;
	}
	if (!confirm(window.t('cact.rewind_confirm'))) return;
	// The bubble only has the text, so the server locates the question by it,
	// counting from the end: nth = number of later questions with identical text.
	const after = [...chatArea.querySelectorAll('.msg-user')];
	const nthIdx = after
		.slice(after.indexOf(msgNode) + 1)
		.filter((elm) => (elm.dataset.text || '') === txt).length;
	const form = new FormData();
	form.append('text', txt);
	form.append('nth', String(nthIdx));
	let obj = null;
	try {
		const resp2 = await fetch(`/sessions/${encodeURIComponent(chatId)}/rewind`, {
			method: 'POST',
			body: form,
		});
		obj = await resp2.json();
	} catch (err) {
		obj = { error: String((err && err.message) || err) };
	}
	if (!obj || !obj.ok) {
		alert(
			obj && obj.ly_do === 'dang_chay'
				? window.t('cact.rewind_busy')
				: window.t('cact.rewind_fail') + ((obj && obj.error) || ''),
		);
		return;
	}
	if (activeSid === chatId) await loadSession(chatId);
	putInComposer(txt);
}
chatArea.addEventListener('click', (ev) => {
	const run = ev.target;
	const actionBtn = run.closest && run.closest('.msg-act');
	if (actionBtn) {
		handleMsgAction(actionBtn);
		return;
	}
	const quotedEl = run.closest && run.closest('.msg-user .uquote');
	if (quotedEl) {
		scrollToQuoted(quotedEl);
		return;
	}
	// The code block Copy button (chat-render.js) and "Show more" on long messages
	// (chat-acts.js) are handled at document level so they work in any chat
	// container.
});
// Tapping the quote at the top of a sent message scrolls to the exact quoted
// words in the answer above and highlights them briefly (quote-jump.js). If they
// are no longer on screen, older pages load until they are.
function scrollToQuoted(quoteEl) {
	const quoteJump = window.NaotaQuoteJump;
	const msgNode = quoteEl.closest('.msg');
	if (!quoteJump || !msgNode || quoteJump.selecting(quoteEl)) return;
	const quoteText = window.NaotaQuote
		? window.NaotaQuote.tach(msgNode.dataset.text || '').quote
		: '';
	quoteJump.go({
		quote: quoteText || quoteEl.textContent,
		candidates: () => quoteJump.before(chatArea.querySelectorAll('.msg'), msgNode),
		skip: '.uquote',
		scroller: chatArea,
		beforeScroll: () => scrollCtl.setStuck(false),
		loadOlder: fetchOlderPage,
		flashClass: 'quote-flash',
	});
}
// Loads one more page of older messages; returns true if any were added. If a
// page is already in flight (the list hit the top on its own), wait briefly and
// check again.
async function fetchOlderPage() {
	const snap = oldestMsgEl;
	if (!snap || !snap.con || snap.sid !== activeSid) return false;
	if (snap.dangTai) {
		await new Promise((resp2) => setTimeout(resp2, 500));
		return true;
	}
	const num = chatArea.querySelectorAll('.msg').length;
	await loadEarlierMsgs();
	return chatArea.querySelectorAll('.msg').length > num;
}
// The quote is a span with role="button", so Enter and Space activate it like a
// real button.
chatArea.addEventListener('keydown', (ev) => {
	if (ev.key !== 'Enter' && ev.key !== ' ') return;
	const quotedEl = ev.target.closest && ev.target.closest('.msg-user .uquote');
	if (!quotedEl) return;
	ev.preventDefault();
	scrollToQuoted(quotedEl);
});
// Phones have no hover: tapping a message toggles the button row of that
// message.
chatArea.addEventListener('click', (ev) => {
	try {
		if (!window.matchMedia('(hover: none)').matches) return;
	} catch (failure) {
		return;
	}
	if (!ev.target.closest) return;
	if (ev.target.closest('.msg-acts')) return; // tapping a button itself must not close the row
	if (ev.target.closest('.uquote')) return; // quote tap jumps to its source, not this toggle
	if (ev.target.closest('.jr-chat')) return; // the reaction row (T2) handles its own buttons
	const msgNode = ev.target.closest('.msg');
	chatArea.querySelectorAll('.msg.acts-on').forEach((msg) => {
		if (msg !== msgNode) msg.classList.remove('acts-on');
	});
	if (msgNode) msgNode.classList.toggle('acts-on');
});
// Six reactions on an answer (T2, chat-reactions.js): tap, change, remove,
// long-press on phones. Changing a reaction saves the convo so F5 stays correct.
try {
	if (window.NaotaChatReactions)
		window.NaotaChatReactions.init({
			root: chatArea,
			brain: currentBrainPath,
			onChange: saveSession,
		});
} catch (err) {}
function shortToolLabel(tool) {
	const rawText = String(tool || '').trim();
	let labelText = rawText || 'Tool',
		category = 'Tool';
	// The CLI sometimes sends the WHOLE running command instead of the tool name.
	// Keep long commands and paths off the status bar: they are noisy and
	// min-content stretches the whole layout.
	if (
		/^(?:\/(?:usr\/)?bin\/)?(?:ba|z|k)?sh(?:\s|$)/i.test(rawText) ||
		/^(?:powershell|pwsh|cmd(?:\.exe)?)(?:\s|$)/i.test(rawText) ||
		/(?:^|__)(?:shell|exec)_command$/i.test(rawText)
	) {
		return { label: 'Terminal', cat: 'Local' };
	}
	if (rawText.includes('pos_')) {
		category = 'POS';
		labelText = 'Pancake POS';
	} else if (/facebook|fb_/i.test(rawText)) {
		category = 'Ads';
		labelText = 'Facebook';
	} else if (/instagram|ig_/i.test(rawText)) {
		category = 'Social';
		labelText = 'Instagram';
	} else if (/youtube|yt_/i.test(rawText)) {
		category = 'Social';
		labelText = 'YouTube';
	} else if (/ga4|analytics/i.test(rawText)) {
		category = 'Web';
		labelText = 'Analytics';
	} else if (/Read|Grep|Glob|vault/i.test(rawText)) {
		category = 'Local';
		labelText = 'Files/Vault';
	} else if (rawText.startsWith('mcp__')) {
		const prog = rawText.split('__');
		if (prog.length >= 3) labelText = prog[2].replace(/_/g, ' ');
		category = 'MCP';
	}
	if (labelText.length > 48) labelText = labelText.slice(0, 47) + '…';
	return { label: labelText, cat: category };
}

// == Knowledge graph (2D canvas) ==
const graphStats = document.getElementById('graphStats');
// Node and link counts shown at the graph's top left. The last values are stored
// so the text can be redrawn once the i18n dictionary arrives: on a freshly
// updated machine the graph often loads BEFORE it, t() returns the raw key
// (`app.graph_stats`) and it would stay that way. An error (models.err) is a
// prebuilt string and is not stored.
let lastGraphStats = null;
function drawGraphStats(num, linkCount) {
	lastGraphStats = { n: num, l: linkCount };
	graphStats.textContent = window.t('app.graph_stats', { n: num, l: linkCount });
}
window.addEventListener('naota:i18n', () => {
	if (lastGraphStats) graphStats.textContent = window.t('app.graph_stats', lastGraphStats);
});
const graphSource = document.getElementById('graphSource');
let graphInstance = null;

let lib2dLoading = null;
function load2dLibrary() {
	// force-graph + d3-force, self hosted, no WebGL
	if (window.ForceGraph) return Promise.resolve();
	if (lib2dLoading) return lib2dLoading;
	lib2dLoading = new Promise((done) => {
		const str = document.createElement('script');
		// Self hosted: unpkg measured ~0.7s on the boot path. `?v=`: the version is part
		// of the file name so the browser can cache it indefinitely; without the key
		// every start revalidated with the server before drawing the graph.
		str.src = '/static/vendor/force-graph-1.51.4.min.js?v=1.51.4';
		str.onload = done;
		str.onerror = done;
		document.head.appendChild(str);
	});
	return lib2dLoading;
}

async function startGraph() {
	const canvas2d = document.getElementById('graph2d');
	if (canvas2d) canvas2d.style.display = 'block'; // "" falls back to CSS #graph2d{display:none}, hiding it
	await load2dLibrary();
	if (!window.ForceGraph) {
		graphStats.innerHTML =
			ic('triangle-alert', { cls: 'ic-warn' }) + ' ' + window.t('app.graph_lib_err');
		return;
	}
	graphInstance = new NaotaGraph(canvas2d); // load() calls resize() internally
	await rebuildGraph();
	// when the app opens directly on a management page (remembered from last time),
	// console.js asks "should the graph run?" BEFORE the graph exists, so it kept
	// rendering 60 frames per second behind that page. Ask again now that it is
	// there.
	try {
		if (window.NaotaRecomputeGraph) window.NaotaRecomputeGraph();
	} catch (err) {}
}

// The brain graph is built the FIRST time the home screen is in view, not on
// every start. Opening the app on Chat or Partners (the page remembered from
// last time) used to download the whole graph, load the library and run its
// warm-up physics on the main thread for an unseen screen; with 2,600 notes that
// was a 770 KB response and a 255 ms block on desktop, about a second on a
// phone, every start. console.js reports the opening page
// (NaotaCockpit.firstPage) and calls veManChinh() on each later visit to home.
let graphBuildPromise = null;
function graphReady() {
	if (!graphBuildPromise) graphBuildPromise = startGraph().then(watchGraph).catch(watchGraph);
	return graphBuildPromise;
}
// Fallback: console.js never reported the first page (it hit a script error) and
// the home screen is visible.
function graphIfHome() {
	if (!graphBuildPromise && mainPaneOpen()) graphReady();
}

// Clicking a graph node makes Naota open and work on that note in the vault
window.onGraphNodeClick = (graphNode) => {
	if (!graphNode || !graphNode.path) return;
	const relInBrain = (graphNode.path || '').split('/').slice(1).join('/') || graphNode.path; // drop the root segment -> brain relative path
	if (typeof window.NaotaOpenNote === 'function')
		window.NaotaOpenNote(relInBrain); // open the tree editor (WYSIWYG + tools)
	else showNodePopup(graphNode); // fallback when the tree editor is not ready
};

// == Graph node read/edit popup == Node.path is "<root folder name>/<path>"; the
// root segment is dropped to match /files relative paths. Reads via /files/read,
// saves via /files/write (same as the Files page).
let nodeModalEl = null;
function nodeModalOnce() {
	if (nodeModalEl) return nodeModalEl;
	const rules = [
		'.node-modal { position: fixed; inset: 0; z-index: 600; display: none; align-items: center; justify-content: center; background: var(--scrim); backdrop-filter: blur(3px); padding: 24px }',
		'.node-modal.open { display: flex }',
		'.node-card { width: min(820px, 94vw); max-height: 88vh; display: flex; flex-direction: column; background: var(--panel-solid); border: 1px solid var(--border); border-radius: 14px; box-shadow: 0 24px 70px rgba(0, 0, 0, .6); overflow: hidden }',
		'.node-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 14px; border-bottom: 1px solid var(--border) }',
		'.node-title { font-family: var(--font); font-weight: 700; font-size: 16px; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap }',
		'.node-actions { display: flex; align-items: center; gap: 6px; flex: none }',
		'.nm-btn { background: var(--surface-2); border: 1px solid var(--border); color: var(--text2); border-radius: 8px; padding: 5px 11px; cursor: pointer; font-size: 13px; text-decoration: none; display: inline-block; white-space: nowrap }',
		'.nm-btn:hover { color: var(--accent-ink); border-color: var(--accent) }',
		'.node-path { padding: 6px 14px; font-size: 12px; color: var(--text3); border-bottom: 1px solid var(--border); overflow: hidden; text-overflow: ellipsis; white-space: nowrap }',
		'.node-body { flex: 1 1 auto; min-height: 0; display: flex }',
		'.node-body textarea { width: 100%; min-height: 56vh; flex: 1; background: var(--field-bg); color: var(--text); border: none; outline: none; padding: 14px; font: 14px/1.6 ui-monospace, Consolas, monospace; resize: none }',
		'.node-msg { padding: 22px; color: var(--text2); font-size: 15px; line-height: 1.6 }',
	];
	const sheet = document.createElement('style');
	sheet.textContent = rules.join('\n');
	document.head.appendChild(sheet);
	const button = (id, inner) => `<button class="nm-btn" id="${id}" type="button">${inner}</button>`;
	const modal = document.createElement('div');
	modal.className = 'node-modal';
	modal.id = 'nodeModal';
	modal.innerHTML = [
		'<div class="node-card"><div class="node-head">',
		'<span class="node-title" id="nodeTitle"></span><span class="node-actions">',
		`<a class="nm-btn" id="nodeOpenTab" target="_blank" rel="noopener">↗ ${window.t('app.new_tab')}</a>`,
		button('nodeSave', `${ic('save')} ${window.t('common.save')}`),
		button('nodeCloseBtn', ic('x')),
		'</span></div>',
		'<div class="node-path" id="nodePath"></div><div class="node-body" id="nodeBody"></div>',
		'</div>',
	].join('');
	document.body.appendChild(modal);
	modal.addEventListener('click', (ev) => {
		if (ev.target === modal) hideNodePopup();
	});
	modal.querySelector('#nodeCloseBtn').addEventListener('click', hideNodePopup);
	nodeModalEl = modal;
	return modal;
}
function hideNodePopup() {
	if (nodeModalEl) nodeModalEl.classList.remove('open');
}
async function showNodePopup(graphNode) {
	const msg = nodeModalOnce();
	const brainPath = currentBrainPath();
	const relPath = (graphNode.path || '').split('/').slice(1).join('/') || graphNode.path || '';
	msg.querySelector('#nodeTitle').textContent = graphNode.label || relPath || 'Note';
	msg.querySelector('#nodePath').textContent = relPath;
	const fileUrl = `/files/raw?brain=${encodeURIComponent(brainPath)}&path=${encodeURIComponent(relPath)}`;
	msg.querySelector('#nodeOpenTab').href = fileUrl;
	const payload = msg.querySelector('#nodeBody');
	const saveButton = msg.querySelector('#nodeSave');
	saveButton.style.display = 'none';
	payload.innerHTML = `<div class="node-msg">${window.t('models.opening')}</div>`;
	msg.classList.add('open');
	let obj = {};
	try {
		obj = await (
			await fetch(
				`/files/read?brain=${encodeURIComponent(brainPath)}&path=${encodeURIComponent(relPath)}`,
			)
		).json();
	} catch (err) {
		payload.innerHTML = `<div class="node-msg">${window.t('app.file_open_err')} ${escapeHtml(String((err && err.message) || err))}</div>`;
		return;
	}
	if (!obj || obj.error || obj.editable === false) {
		payload.innerHTML = `<div class="node-msg">${escapeHtml((obj && obj.error) || window.t('app.file_not_editable'))} · <a href="${fileUrl}" target="_blank" style="color:var(--accent-ink)">${window.t('app.open_in_new_tab')}</a></div>`;
		return;
	}
	payload.innerHTML = '<textarea id="nodeText" spellcheck="false"></textarea>';
	payload.querySelector('#nodeText').value = obj.content || '';
	saveButton.style.display = '';
	saveButton.innerHTML = ic('save') + ' ' + window.t('common.save');
	saveButton.onclick = async () => {
		saveButton.textContent = window.t('settings.saving');
		const form = new FormData();
		form.append('brain', brainPath);
		form.append('path', relPath);
		form.append('content', payload.querySelector('#nodeText').value);
		let resp2 = {};
		try {
			resp2 = await (await fetch('/files/write', { method: 'POST', body: form })).json();
		} catch (err) {
			resp2 = { error: (err && err.message) || window.t('app.err_low') };
		}
		saveButton.innerHTML =
			resp2 && resp2.ok
				? ic('check', { cls: 'ic-ok' }) + ' ' + window.t('proj.instr_saved')
				: ic('triangle-alert', { cls: 'ic-warn' }) + ' ' + window.t('app.err_cap');
		setTimeout(() => {
			saveButton.innerHTML = ic('save') + ' ' + window.t('common.save');
		}, 1600);
	};
	setTimeout(() => {
		try {
			payload.querySelector('#nodeText').focus();
		} catch (err) {}
	}, 30);
}
async function rebuildGraph() {
	if (!graphInstance) return;
	graphStats.textContent = window.t('common.loading');
	const selectVal = graphSource.value;
	const searchQuery = selectVal.startsWith('path:')
		? `path=${encodeURIComponent(selectVal.slice(5))}`
		: `source=${selectVal}`;
	try {
		const pkt = await graphInstance.load(searchQuery);
		const statNums = pkt.stats || {};
		drawGraphStats(statNums.total_notes, statNums.total_links);
		drawConceptLabels(pkt.categories || [], statNums.total_notes || 0);
	} catch (err) {
		lastGraphStats = null;
		graphStats.textContent = window.t('models.err') + ' ' + err.message;
	}
}
// -- Work only VISIBLE on the home screen: deferred while a management page is
// open -- A brain switch changes the whole cockpit: graph, memory count, partner
// count, vault structure flag, all of which are only SEEN on home. Running them
// while the user is on the Partners page hurts twice: a heavy /graph plus
// repeated /agents /skills /workflows compete with the open page (the browser
// allows only 6 connections at once), then the graph library runs warmupTicks
// SYNCHRONOUSLY over every node, freezing the screen for seconds on a blank
// white page. This was reported after switching brains on Partners. So defer;
// run on return to home, once, for the latest switch only.
let cockpitPending = false;
function mainPaneOpen() {
	// If the current page is unknown (console.js not built yet), run as before: one
	// extra pass beats leaving the home screen numbers stuck forever.
	try {
		return !(window.NaotaNav && window.NaotaNav.active) || window.NaotaNav.active() === 'home';
	} catch (err) {
		return true;
	}
}
function refreshMainPane() {
	if (!mainPaneOpen()) {
		cockpitPending = true;
		// The counter lives inside the graph, which is hidden here, but the old brain's
		// figures must never appear for the new brain on return: show a dash until the
		// real count comes in.
		graphStats.textContent = '-';
		return;
	}
	cockpitPending = false;
	rebuildGraph();
	watchGraph(); // watch the new source in realtime
	fetchMemoryStats(); // memory is per vault, so the count changes too
	loadBrainStats(); // agents/skills/workflows are per vault
	probeVault(); // check the newly chosen vault's structure
}
// Called by console.js on each page change: arriving on home pays off the
// deferred brain switch.
window.NaotaCockpit = {
	veManChinh() {
		graphReady();
		if (cockpitPending) refreshMainPane();
	},
	dangCho: () => cockpitPending,
	// The page the app booted on (console.js). Only home shows the graph.
	firstPage(sessId) {
		if (sessId === 'home') graphReady();
	},
};

// Whether the current page BORROWS the chat pane and opens its own session
// (Partners: agent:<slug> or workflow:<slug>; Coding: the repo's session). That
// session is NOT the brain's main conversation.
function pageKeepsChat() {
	try {
		return !!(window.NaotaNav && window.NaotaNav.giuKhungChat && window.NaotaNav.giuKhungChat());
	} catch (err) {
		return false;
	}
}
// On a brain switch the chat must follow (otherwise the transcript kept the old
// brain's session, looked lost and needed a reload). Remember the viewed session
// of EACH brain within this page only (deliberately not persisted, keeping the
// boot rule "every page load starts a new conversation"): an unseen brain gets a
// blank pane, returning to a known one reopens that session from the server.
let prevBrainPath = currentBrainPath();
const lastViewedByBrain = {}; // brain -> last viewed session id in this page load
graphSource.addEventListener('change', () => {
	localStorage.setItem('naota.graphSource', graphSource.value);
	const newBrain = currentBrainPath();
	if (newBrain !== prevBrainPath) {
		// Partners (and Coding) rebuild for the new brain and open their own session.
		// Saving that session in lastViewedByBrain would make Chat later open straight into
		// an assistant's conversation, and restoring the main one here would OVERWRITE
		// the session that page just opened (seen: "the middle of the chat pane shows
		// the old conversation's data"). So only blank the pane and let that page open
		// its session.
		const wantsChat = pageKeepsChat();
		if (activeSid && !wantsChat) lastViewedByBrain[prevBrainPath] = activeSid;
		prevBrainPath = newBrain;
		stopHandsFree(); // the call belongs to the old brain: end it
		clearChatView(); // blank the old brain's pane right away
		if (!wantsChat && lastViewedByBrain[newBrain]) loadSession(lastViewedByBrain[newBrain]); // known brain: reopen its unfinished session
	}
	refreshMainPane();
});

// == Realtime graph watch: nodes appear as the brain creates notes ==
let graphSocket = null;
let graphRetryTimer = null;
function watchGraph() {
	if (graphSocket) {
		try {
			graphSocket.onclose = null;
			graphSocket.close();
		} catch (err) {}
		graphSocket = null;
	}
	clearTimeout(graphRetryTimer);
	const selectVal = graphSource.value;
	const searchText = selectVal.startsWith('path:')
		? `path=${encodeURIComponent(selectVal.slice(5))}`
		: `source=${encodeURIComponent(selectVal)}`;
	graphSocket = new WebSocket(`${SOCKET_ORIGIN}/ws/graph?${searchText}`);
	graphSocket.onmessage = (ev) => {
		let msg;
		try {
			msg = JSON.parse(ev.data);
		} catch (ignored) {
			return;
		}
		if (msg.type !== 'graph_add' || !graphInstance) return;
		const resp2 = graphInstance.addOrUpdate(msg.node, msg.linkTargets, msg.isNew);
		if (resp2 && resp2.created) {
			const str = graphInstance.nodeStats();
			drawGraphStats(str.nodes, str.links);
			// Briefly pulse the label to signal a new note
			graphStats.classList.add('pulse');
			setTimeout(() => graphStats.classList.remove('pulse'), 700);
		}
	};
	graphSocket.onclose = () => {
		graphRetryTimer = setTimeout(watchGraph, 3000);
	};
	graphSocket.onerror = () => {
		try {
			graphSocket.close();
		} catch (err) {}
	};
}

// == Vault structure check (Phase 1) ==
const vaultBanner = document.getElementById('vaultBanner');
const vbText = document.getElementById('vbText');
const vaultInitBtn = document.getElementById('vbInit');

async function probeVault() {
	try {
		const obj = await (
			await fetch(`/vault/check?brain=${encodeURIComponent(currentBrainPath())}`)
		).json();
		if (obj.ok && obj.missing === 0) {
			vaultBanner.classList.remove('show');
		} else {
			const missing = obj.items
				.filter((idx) => !idx.present)
				.map((idx) => idx.label)
				.join(', ');
			vbText.textContent = obj.ok
				? window.t('app.vault_ok_missing', { miss: missing })
				: window.t('app.vault_bad', { miss: missing });
			vaultBanner.classList.add('show');
		}
	} catch (err) {}
}

vaultInitBtn.addEventListener('click', async () => {
	vaultInitBtn.disabled = true;
	const prevTurn = vaultInitBtn.textContent;
	vaultInitBtn.textContent = window.t('app.creating');
	try {
		const form = new FormData();
		form.append('brain', currentBrainPath());
		const obj = await (await fetch('/vault/init', { method: 'POST', body: form })).json();
		if (obj.ok) {
			vbText.innerHTML = `${ic('check', { cls: 'ic-ok' })} ${window.t('app.created')} ${escapeHtml((obj.created || []).join(', ') || window.t('app.already_full'))}`;
			vaultInitBtn.style.display = 'none';
			setTimeout(() => {
				vaultBanner.classList.remove('show');
				vaultInitBtn.style.display = '';
				probeVault();
			}, 2500);
		}
	} catch (err) {}
	vaultInitBtn.textContent = prevTurn;
	vaultInitBtn.disabled = false;
});

document
	.getElementById('vbClose')
	.addEventListener('click', () => vaultBanner.classList.remove('show'));

// Theme change swaps the category palette, but the "% Vault" text got its color
// inline at build time, so repaint it; otherwise labels keep the bright
// dark-theme color and look washed out on the light theme. graph.js fires
// "naota-catcolors-change" AFTER swapping the palette.
window.addEventListener('naota-catcolors-change', function recolorConceptLabels() {
	const colorMap = window.__naotaCatMap || {};
	document.querySelectorAll('#conceptLabels .concept-label').forEach((elem) => {
		const fireEl = elem.querySelector('.cl-fire');
		const color = colorMap[elem.dataset.cat || ''];
		if (fireEl && color) fireEl.style.color = color;
	});
});

// Concept labels (HUD brain regions) around the orb, using REAL numbers. Keep
// the last drawn categories so rotating a phone can lay them out again: label
// count and radius depend on the brain area's WIDTH, and this function otherwise
// runs only when the graph loads.
let categoriesCache = null;

function drawConceptLabels(cats, totalCount) {
	const labelsBox = document.getElementById('conceptLabels');
	labelsBox.innerHTML = '';
	if (cats) categoriesCache = { categories: cats, total: totalCount };
	if (!cats || !cats.length) return;
	const denominator = totalCount || cats.reduce((str, each) => str + each.count, 0);

	// On a phone the brain area is only about 228px tall and 390px wide. Placing all
	// 8 desktop size labels there covered the frame, long names ("BRAIN DEFAULT")
	// ran off the right edge, and the graph, the only thing worth seeing, got
	// squeezed into a central lump; this actually happened. When narrow, place 4
	// labels in the four corners and pull the radius inside the edges.
	const hostEl = labelsBox.parentElement;
	const hostW = (hostEl && hostEl.clientWidth) || window.innerWidth || 900;
	const hostH = (hostEl && hostEl.clientHeight) || 600;
	const narrow = hostW < 620 || hostH < 320;
	const num = Math.min(cats.length, narrow ? 4 : 8);
	const radX = narrow ? 33 : 40;
	const radY = narrow ? 34 : 32;
	const centerY = narrow ? 44 : 45;
	// Lay labels on an arc OPEN AT THE BOTTOM, leaving a bottom center gap for "SẴN
	// SÀNG" and the stats strip, so no label ever sits on top of the status text.
	const gapAngle = ((narrow ? 104 : 76) * Math.PI) / 180; // bottom gap (wider when narrow)
	const arcSpan = Math.PI * 2 - gapAngle; // remaining arc for the labels
	const startAngle = Math.PI / 2 + gapAngle / 2; // from bottom left, over the top, to bottom right
	for (let idx = 0; idx < num; idx++) {
		const each = cats[idx];
		const fraction = num === 1 ? 0.5 : idx / (num - 1);
		const theta = startAngle + fraction * arcSpan;
		const other = 50 + Math.cos(theta) * radX;
		const posY = centerY + Math.sin(theta) * radY;
		const sharePct = denominator ? Math.round((each.count / denominator) * 100) : 0;
		const elem = document.createElement('div');
		elem.className = 'concept-label';
		elem.style.left = other + '%';
		elem.style.top = posY + '%';
		// Color the "% Vault" text with that folder's node color (from the graph's
		// category palette) so each color maps visibly to a folder. Store categoryKey on the
		// node too so a theme change can recolor it (see recolorConceptLabels).
		const categoryKey = each.name
			.replace(/^\d+\s*[-_.]\s*/, '')
			.trim()
			.toLowerCase();
		const categoryColor = (window.__naotaCatMap || {})[categoryKey];
		elem.dataset.cat = categoryKey;
		elem.innerHTML =
			`<div class="cl-name">${escapeHtml(each.name.toUpperCase())}</div>` +
			`<div class="cl-meta">${escapeHtml(window.t('app.cl_notes', { n: each.count }))} · <span class="cl-fire"${categoryColor ? ` style="color:${categoryColor}"` : ''}>${escapeHtml(window.t('app.cl_share', { p: sharePct }))}</span></div>`;
		// Clicking a category label highlights that cluster in the graph.
		elem.style.cursor = 'pointer';
		elem.title = window.t('app.spotlight_cluster', { ten: each.name });
		elem.onclick = () => {
			const graphApi = window.__naotaGraph;
			if (!graphApi || typeof graphApi.spotlightCategory !== 'function') return;
			const labelKey = each.name
				.replace(/^\d+\s*[-_.]\s*/, '')
				.trim()
				.toLowerCase();
			const enabled = graphApi._catFilter === labelKey;
			graphApi.spotlightCategory(enabled ? null : each.name);
			labelsBox
				.querySelectorAll('.concept-label')
				.forEach((obj) => obj.classList.remove('cl-active'));
			if (!enabled) elem.classList.add('cl-active');
		};
		labelsBox.appendChild(elem);
		setTimeout(() => elem.classList.add('show'), 120 + idx * 110);
	}
}

// Rotating the phone or expanding/collapsing the brain area changes the width,
// so label count and radius must be recomputed. Debounced, since resize fires
// dozens of times a second.
let categoriesTimer = null;
window.addEventListener('resize', () => {
	if (categoriesTimer) clearTimeout(categoriesTimer);
	categoriesTimer = setTimeout(() => {
		if (categoriesCache) drawConceptLabels(categoriesCache.categories, categoriesCache.total);
	}, 220);
});

// Custom brain folders, saved in localStorage and listed in the dropdown. An
// <option> accepts TEXT only, not SVG, so this is the one place in the dashboard
// without icons. External folders are separated from real brains with
// <optgroup>, plain HTML that renders correctly everywhere and keeps all the
// meaning the old folder icon carried.
function readCustomBrains() {
	const brainList = JSON.parse(localStorage.getItem('naota.brains') || '[]');
	// Remove the old group and options
	const prevGroup = graphSource.querySelector('optgroup[data-custom-group]');
	if (prevGroup) prevGroup.remove();
	[...graphSource.querySelectorAll('option[data-custom]')].forEach((opt2) => opt2.remove());
	if (!brainList.length) return;
	const group = document.createElement('optgroup');
	group.label = window.t('app.external_folder');
	group.dataset.customGroup = '1';
	brainList.forEach((node) => {
		const optionEl = document.createElement('option');
		optionEl.value = 'path:' + node.path;
		optionEl.textContent = node.name;
		optionEl.dataset.custom = '1';
		group.appendChild(optionEl);
	});
	graphSource.appendChild(group);
}
function addCustomBrain(folderPath) {
	const brainList = JSON.parse(localStorage.getItem('naota.brains') || '[]');
	if (brainList.some((node) => node.path === folderPath)) return;
	const tname =
		folderPath
			.replace(/[\\/]+$/, '')
			.split(/[\\/]/)
			.pop() || folderPath;
	brainList.push({ name: tname, path: folderPath });
	localStorage.setItem('naota.brains', JSON.stringify(brainList));
	readCustomBrains();
}
readCustomBrains();
// Restore the previously chosen folder (default: brain)
(function loadGraphSource() {
	const storedVal = localStorage.getItem('naota.graphSource');
	if (storedVal && [...graphSource.options].some((opt2) => opt2.value === storedVal)) {
		graphSource.value = storedVal;
	} else if (storedVal && storedVal.startsWith('path:') && storedVal.length > 5) {
		// A brain inside BRAINS_DIR: its option only appears after GET /brains
		// (brains-ui.js), once every page has started. Falling back to Brain Default
		// here sent the open page's first requests to the wrong brain, and if /brains
		// failed (page opened during a server restart after an update) the whole visit
		// stayed there: the Teams page listed another brain's teams and created new ones
		// in it, as a user reported. Instead select the saved brain under a provisional
		// option; brains-ui.js replaces it with the real one, or visibly falls back to
		// Brain Default if the brain is gone.
		const folder = storedVal.slice(5);
		const tname =
			folder
				.replace(/[\\/]+$/, '')
				.split(/[\\/]/)
				.pop() || folder;
		const optionEl = document.createElement('option');
		optionEl.value = storedVal;
		optionEl.textContent = tname;
		optionEl.dataset.brain = '1';
		optionEl.dataset.pending = '1';
		optionEl.dataset.brainName = tname;
		optionEl.dataset.brainLabel = tname;
		const group = graphSource.querySelector('optgroup');
		if (group) graphSource.insertBefore(optionEl, group);
		else graphSource.appendChild(optionEl);
		graphSource.value = storedVal;
	} else {
		graphSource.value = 'brain';
	}
	// Every later `change` is compared against this, so it must begin from the brain
	// actually in use, not the select's value before this restore (otherwise a later
	// switch to Brain Default would keep the previous brain's chat).
	prevBrainPath = currentBrainPath();
})();

// == Folder picker modal ==
const folderModal = document.getElementById('folderModal');
const fmList = document.getElementById('fmList');
const fmPath = document.getElementById('fmPath');
const fmHint = document.getElementById('fmHint');
let browsePath = '';

async function browseFolder(folderPath) {
	fmHint.textContent = window.t('common.loading');
	try {
		const response = await fetch(`/browse?path=${encodeURIComponent(folderPath || '')}`);
		const pkt = await response.json();
		browsePath = pkt.path || '';
		fmPath.textContent = browsePath || window.t('app.drives');
		fmList.innerHTML = '';
		if (pkt.parent !== null && pkt.parent !== undefined) {
			const upper = document.createElement('div');
			upper.className = 'fm-row up';
			upper.innerHTML = `<span class="fm-name">${ic('arrow-up')} ${window.t('app.up_one_level')}</span>`;
			upper.onclick = () => browseFolder(pkt.parent);
			fmList.appendChild(upper);
		}
		(pkt.dirs || []).forEach((obj) => {
			const rowEl = document.createElement('div');
			rowEl.className = 'fm-row';
			const mdTag = obj.md ? `<span class="fm-md">${obj.md} .md</span>` : '';
			rowEl.innerHTML = `<span class="fm-name">${ic('folder')} ${escapeHtml(obj.name)}</span>${mdTag}`;
			rowEl.onclick = () => browseFolder(obj.path);
			fmList.appendChild(rowEl);
		});
		fmHint.textContent = pkt.here_md
			? window.t('app.md_here', { count: Number(pkt.here_md) })
			: pkt.error || window.t('app.pick_notes_folder');
	} catch (err) {
		fmHint.textContent = window.t('models.err') + ' ' + err.message;
	}
}

document.getElementById('pickFolderBtn').addEventListener('click', () => {
	folderModal.classList.add('open');
	browseFolder('');
});
document
	.getElementById('fmClose')
	.addEventListener('click', () => folderModal.classList.remove('open'));
folderModal.addEventListener('click', (ev) => {
	if (ev.target === folderModal) folderModal.classList.remove('open');
});
document.getElementById('fmUse').addEventListener('click', () => {
	if (!browsePath) return;
	addCustomBrain(browsePath);
	graphSource.value = 'path:' + browsePath;
	localStorage.setItem('naota.graphSource', graphSource.value);
	folderModal.classList.remove('open');
	// ANNOUNCE THE BRAIN SWITCH like every other path, rather than just redrawing
	// the graph. Setting `.value` directly fires no `change` event, so the old code
	// switched brains while the chat kept the previous brain's conversation, the
	// Partners page still listed its assistants and the file tree stayed stale;
	// everything tied to the brain listens to this select.
	graphSource.dispatchEvent(new Event('change'));
});
window.addEventListener('resize', () => {
	if (graphInstance) graphInstance.resize();
});

let stopBtnStamp = 0;
// Pump interval when nothing is changing. Requesting a frame every frame meant
// 60 idle callbacks per second, and each frame also forced the browser to
// advance every CSS animation on the page. When both sides are silent and no
// caption is tracking a voice, six passes a second are enough (the stop button
// below already refreshed at that rate); any audio level or caption restores
// per-frame updates.
const LEVEL_IDLE_MS = 160;
function pumpLevel() {
	let isLive = false;
	// Redraw only when a level is present or the previous one is still decaying;
	// silence on both ends leaves the graph nothing to paint.
	const micLevel = voice.getLevel();
	if (micLevel > 0) isLive = true;
	if (graphInstance && (micLevel > 0 || (graphInstance.level || 0) > 0.001)) {
		graphInstance.setLevel(micLevel);
		isLive = true;
	}
	if (followState) isLive = true;
	if (followState && stopBtnStamp % 3 === 0) followTick(); // caption follows speech about 20x per second
	// Refresh the stop button about 6 times a second, also while Naota is speaking.
	if (!isLive || stopBtnStamp % 10 === 0) {
		refreshStopBtn();
		// The orb state comes from real events: voice.js fires onSpeakEnd once its queue
		// drains. Safety net: if audio has gone quiet but the director still thinks
		// speech is running (say the browser swallowed the ended event), force it back
		// to the true state.
		if (turnTaker.speaking && !voice.isSpeaking() && !voice.isPaused())
			applyActions(turnTaker.ttsEnd());
		if (fillerQueue.length) sendQueuedFiller(); // fallback for the waiting filler if audio events get lost
	}
	stopBtnStamp++;
	if (isLive) requestAnimationFrame(pumpLevel);
	else setTimeout(pumpLevel, LEVEL_IDLE_MS);
}
stopBtn.addEventListener('click', stopTurn);

// == Starfield nebula background, brightening with the voice ==
let thinkingOn = false;

// Two background palettes. Dark is space: white stars blended additively over
// black. Light is paper: same layout (central halo, floor grid, scattered
// specks) but drawn in dark ink with normal blending over ivory. Simply
// inverting fails, since "lighter" on white turns everything flat white and
// white stars vanish.
const DARK_SKY = {
	stars: ['#ffffff', '#c9b3ff', '#b8a3ff', '#d6c9ff'],
	starOp: 'lighter', // additive: overlapping stars glow brighter
	starMax: 0.85,
	haloIn: [140, 90, 230], // central halo, pulses with the voice
	haloMid: [90, 60, 170],
	haloOut: 'rgba(8,6,20,0)',
	haloBase: 0.1,
	haloGain: 0.12,
	grid: [165, 115, 230],
	gridBase: 0.13,
	gridGain: 0.1,
	ring: [70, 200, 255],
	ringGain: 1,
};
const LIGHT_SKY = {
	// Paper dust specks in muted violet-grey and brown-grey: dark enough to notice,
	// light enough not to look like smudges.
	stars: ['#8e86a6', '#a79ab8', '#b9a99a', '#7e7694'],
	starOp: 'source-over', // paper needs normal blending, not additive
	starMax: 0.42,
	haloIn: [124, 58, 237],
	haloMid: [232, 93, 31], // warm peach ring around the lavender halo
	haloOut: 'rgba(255,255,255,0)',
	haloBase: 0.05,
	haloGain: 0.07,
	grid: [96, 74, 150],
	gridBase: 0.13,
	gridGain: 0.08,
	ring: [20, 110, 160],
	ringGain: 1.5,
};

function startStarfield() {
	const canvas = document.getElementById('starfield');
	if (!canvas) return;
	const audioCtx = canvas.getContext('2d');
	let starList = [];
	let palette = DARK_SKY;
	let widthPx = 0,
		heightPx = 0,
		pixelRatio = 1,
		lastFrame = 0;
	const STARS_IDLE_MS = 250;
	const STARS_PARKED_MS = 400; // recheck interval while parked, only without a waker
	let sizeWatch = false; // a ResizeObserver reports panel size changes
	let needsMeasure = true; // size may be stale: remeasure on the next draw
	const toRgba = (each, item) => `rgba(${each[0]},${each[1]},${each[2]},${item})`;

	function drawStars() {
		// Only colours change; position and twinkle phase stay, so switching theme does
		// not make the sky jump.
		starList.forEach((str) => {
			str.c = palette.stars[str.ci % palette.stars.length];
		});
	}

	function fitCanvas() {
		const box2 = canvas.parentElement.getBoundingClientRect();
		widthPx = Math.round(box2.width);
		heightPx = Math.round(box2.height);
		// A CSS-sized canvas gets stretched on HiDPI screens, blurring grid, stars and
		// halo. Capping the ratio at 1.5 restores sharpness without the 4x to 9x draw
		// cost of a raw DPR of 2 or 3.
		pixelRatio = Math.min(window.devicePixelRatio || 1, 1.5);
		canvas.width = Math.max(1, Math.round(widthPx * pixelRatio));
		canvas.height = Math.max(1, Math.round(heightPx * pixelRatio));
		canvas.style.width = widthPx + 'px';
		canvas.style.height = heightPx + 'px';
		audioCtx.setTransform(pixelRatio, 0, 0, pixelRatio, 0, 0);
		// A sparse, evenly spread, faint star field with no stray clusters.
		const starCount = Math.max(40, Math.floor((widthPx * heightPx) / 16000));
		starList = Array.from({ length: starCount }, () => ({
			x: Math.random() * widthPx,
			y: Math.random() * heightPx,
			r: 0.2 + Math.random(),
			tw: 2 * Math.PI * Math.random(),
			sp: 0.006 + 0.04 * Math.random(),
			ci: (Math.random() * 4) | 0,
			c: '#ffffff',
		}));
		drawStars();
	}
	fitCanvas();
	window.addEventListener('resize', fitCanvas);
	if (typeof ResizeObserver === 'function') {
		try {
			new ResizeObserver(() => {
				needsMeasure = true;
			}).observe(canvas.parentElement);
			sizeWatch = true;
		} catch (err) {
			// measured on every draw
		}
	}
	// Listen for the event directly rather than through naotaTheme.on(): this can
	// run before theme.js has created window.naotaTheme, and a registration made
	// then fails silently, leaving the sky stuck on the dark palette.
	function applySky(isLight) {
		palette = isLight ? LIGHT_SKY : DARK_SKY;
		drawStars();
	}
	window.addEventListener('naota-theme-change', (ev) =>
		applySky(!!(ev && ev.detail && ev.detail.light)),
	);
	applySky(document.documentElement.getAttribute('data-theme') === 'light');

	// The canvas is out of sight: either the tab is hidden or a management page
	// covers the home screen.
	const parkedNow = () => document.hidden || document.body.classList.contains('in-console');
	// When parked, nothing is scheduled. Previously the loop polled every
	// STARS_PARKED_MS for as long as a management page was open, a 400 ms timer
	// running for hours that always got the same result. Now only the two events
	// that can reveal the canvas wake it: the tab turning visible and `in-console`
	// being removed from <body>. If MutationObserver is unavailable the polling
	// timer remains, so the canvas can never freeze for good.
	let sleeping = false,
		parkWatch = false;
	const wakeUp = () => {
		if (sleeping && !parkedNow()) {
			sleeping = false;
			requestAnimationFrame(drawFn);
		}
	};
	document.addEventListener('visibilitychange', wakeUp);
	if (typeof MutationObserver === 'function') {
		try {
			new MutationObserver(wakeUp).observe(document.body, {
				attributes: true,
				attributeFilter: ['class'],
			});
			parkWatch = true;
		} catch (err) {
			// poll again via a timer
		}
	}
	const wakeFn = () => {
		if (!parkedNow()) {
			requestAnimationFrame(drawFn);
			return;
		}
		if (parkWatch) sleeping = true;
		else setTimeout(wakeFn, STARS_PARKED_MS);
	};
	function drawFn(nowTs) {
		// When a management page (Partners, Settings...) covers the main screen nobody
		// sees the starfield; drawing just burns CPU, and the size measurement below
		// would force a layout each time. The last frame remains on the canvas for when
		// the user comes back.
		const isAway = parkedNow();
		// The 2D background once rebuilt its gradient and grid at 60 FPS even with the
		// brain idle. Slow twinkling looks fine at 15 FPS at rest; voice or thinking
		// raises it to 30 FPS.
		const level = isAway ? 0 : voice.getLevel();
		const busyNow = !isAway && (level > 0.01 || thinkingOn);
		// At rest only the twinkle moves, and one twinkle cycle lasts 9 to 69 seconds.
		// Painting it 15 times a second used roughly half of the home screen's idle
		// main-thread time on a throttled phone (228 ms busy per second, 77 with the
		// canvas disabled). Four frames a second look identical, and the twinkle is
		// driven by elapsed time so its speed ignores frame rate. Voice or thinking
		// still runs at 30 frames.
		const frameGap = busyNow ? 33 : STARS_IDLE_MS;
		const delayLeft = nowTs ? frameGap - (nowTs - lastFrame) : 0;
		// Schedule the next wake with a timer unless voice or thinking needs every
		// frame. The loop used to request a frame each frame only to bail out (hidden
		// tab, management page in front, draw not due): 60 callbacks a second for four
		// draws at most, each also making the browser step every CSS animation. A late
		// timer is harmless because twinkle uses elapsed time. Returning to the home
		// screen paints on the next frame, and the previous frame stays visible
		// meanwhile.
		if (busyNow) requestAnimationFrame(drawFn);
		else if (isAway) wakeFn();
		else setTimeout(wakeFn, Math.max(16, delayLeft > 0 ? delayLeft : frameGap));
		if (isAway || delayLeft > 0) return;
		const deltaMs = nowTs && lastFrame ? Math.min(nowTs - lastFrame, 1000) : busyNow ? 33 : 66;
		lastFrame = nowTs || 0;
		// Remeasure the size here, which fixes the background bunching into one corner
		// when layout is not settled at boot. A ResizeObserver supplies the size where
		// supported, since measuring here forced a layout per draw.
		if (needsMeasure) {
			needsMeasure = !sizeWatch;
			const box2 = canvas.parentElement.getBoundingClientRect();
			const hostW = Math.round(box2.width),
				hostH = Math.round(box2.height);
			if (hostW > 0 && (widthPx !== hostW || heightPx !== hostH)) fitCanvas();
		}
		if (!widthPx) return;
		// Twinkle once moved one step per draw: every 66 ms at rest, every 33 ms during
		// voice or thinking.
		const twinkleStep = deltaMs / (busyNow ? 33 : 66);
		audioCtx.clearRect(0, 0, widthPx, heightPx);

		// Halo at the CENTER, swelling slightly with the voice.
		const centerX = widthPx / 2,
			centerY = heightPx / 2;
		const radius = Math.min(widthPx, heightPx) * (0.6 + level * 0.15);
		const graphApi = audioCtx.createRadialGradient(centerX, centerY, 0, centerX, centerY, radius);
		const item = palette.haloBase + level * palette.haloGain;
		graphApi.addColorStop(0, toRgba(palette.haloIn, item));
		graphApi.addColorStop(0.5, toRgba(palette.haloMid, item * 0.4));
		graphApi.addColorStop(1, palette.haloOut);
		audioCtx.fillStyle = graphApi;
		audioCtx.fillRect(0, 0, widthPx, heightPx);

		// Perspective floor grid (HUD command center look) along the bottom. In a short
		// brain panel (about 228px on phones) the last 28% would be 64px of grid
		// covering exactly where the graph sits. So the shorter the panel, the lower the
		// horizon: some depth survives without stealing room from what the user actually
		// wants to see.
		const horizon = heightPx * (heightPx < 320 ? 0.86 : 0.72);
		const vanishX = widthPx / 2;
		audioCtx.strokeStyle = toRgba(palette.grid, palette.gridBase + level * palette.gridGain);
		audioCtx.lineWidth = 1;
		const columns = 18;
		for (let idx = 0; idx <= columns; idx++) {
			const posX = (idx / columns) * widthPx;
			audioCtx.beginPath();
			audioCtx.moveTo(posX, heightPx);
			audioCtx.lineTo(vanishX, horizon);
			audioCtx.stroke();
		}
		const tableRows = 9;
		for (let row = 1; row <= tableRows; row++) {
			const run = row / tableRows;
			const posY = horizon + (heightPx - horizon) * (run * run);
			audioCtx.beginPath();
			audioCtx.moveTo(0, posY);
			audioCtx.lineTo(widthPx, posY);
			audioCtx.stroke();
		}

		// Neural ripple while thinking: slow, soft expanding rings (the flickering rays
		// were removed as too busy).
		if (thinkingOn) {
			const nowTs = Date.now();
			const RINGS = 2;
			for (let idx = 0; idx < RINGS; idx++) {
				const ringPhase = (nowTs / 1700 + idx / RINGS) % 1;
				const resp2 = ringPhase * Math.min(widthPx, heightPx) * 0.5;
				const opacity = (1 - ringPhase) * 0.15 * palette.ringGain;
				audioCtx.strokeStyle = toRgba(palette.ring, opacity);
				audioCtx.lineWidth = 1.4;
				audioCtx.beginPath();
				audioCtx.arc(centerX, centerY, resp2, 0, Math.PI * 2);
				audioCtx.stroke();
			}
		}

		// Faint evenly spread stars (paper dust specks in the light theme).
		audioCtx.globalCompositeOperation = palette.starOp;
		starList.forEach((str) => {
			str.tw += str.sp * twinkleStep;
			const twinkle = (Math.sin(str.tw) * 0.35 + 0.45) * (1 + level * 0.6);
			audioCtx.globalAlpha = Math.min(palette.starMax, twinkle);
			audioCtx.fillStyle = str.c;
			audioCtx.beginPath();
			audioCtx.arc(str.x, str.y, str.r, 0, Math.PI * 2);
			audioCtx.fill();
		});
		audioCtx.globalAlpha = 1;
		audioCtx.globalCompositeOperation = 'source-over';
	}
	drawFn();
}

// == Long-term memory / self-learning ==
const learnButton = document.getElementById('learnBtn');
const memResult = document.getElementById('memResult');
const memCount = document.getElementById('memCount');
const learnAutoBox = document.getElementById('autoLearnToggle');

let isReflecting = false;
let turnsSinceLearn = 0;
const LEARN_EVERY_TURNS = 6; // self-learn every 6 chat turns

// Restore the saved self-learning setting.
let learnAuto = localStorage.getItem('naota.autoLearn') !== 'off';
if (learnAutoBox) {
	learnAutoBox.checked = learnAuto;
	learnAutoBox.addEventListener('change', () => {
		learnAuto = learnAutoBox.checked;
		localStorage.setItem('naota.autoLearn', learnAuto ? 'on' : 'off');
	});
}

async function fetchMemoryStats() {
	if (!memCount) return; // old learn panel removed from index.html (see Self-learn page)
	try {
		const obj = await (
			await fetch(`/memory/stats?brain=${encodeURIComponent(currentBrainPath())}`)
		).json();
		memCount.textContent = obj.facts ?? 0;
	} catch (err) {}
}

// == Agentic layer: agent / skill / workflow counts under the graph ==
function setStatValue(sessId, num) {
	const elm = document.getElementById(sessId);
	if (!elm) return;
	const before2 = parseInt(elm.textContent, 10);
	elm.textContent = num;
	if (!isNaN(before2) && num > before2) {
		// something new arrived: bump the number
		elm.classList.remove('bump');
		void elm.offsetWidth;
		elm.classList.add('bump');
	}
}
async function loadBrainStats() {
	const node = encodeURIComponent(currentBrainPath());
	try {
		const [item, str, watcher] = await Promise.all([
			// prompt=0: only the count matters here, and the full list includes every
			// assistant's system prompt (75 KB gzipped versus 4 KB). It matches the URL used
			// by the "/" and + menus, so fetch-gop.js can serve one request to all.
			fetch(`/agents?prompt=0&brain=${node}`)
				.then((resp2) => resp2.json())
				.catch(() => ({})),
			fetch(`/skills?brain=${node}`)
				.then((resp2) => resp2.json())
				.catch(() => ({})),
			fetch(`/workflows?brain=${node}`)
				.then((resp2) => resp2.json())
				.catch(() => ({})),
		]);
		setStatValue('statAgents', (item.agents || []).length);
		setStatValue('statSkills', (str.skills || []).length);
		setStatValue('statWorkflows', (watcher.workflows || []).length);
	} catch (err) {}
}
window.loadBrainStats = loadBrainStats; // called by Studio after create or delete

// window.openStudio opens a page Studio used to host. It lives here because
// studio.js loads lazily, yet the header Studio button and the counts strip
// below must work immediately. The "agents" and "workflows" pages no longer
// exist; both were folded into the partners page, and older buttons still send
// those names.
const STUDIO_LEGACY = { agents: 'workspace', workflows: 'workspace' };
window.openStudio = (tabName) => {
	const sessId = STUDIO_LEGACY[tabName] || tabName || 'workspace';
	if (window.NaotaNav && window.NaotaNav.go) window.NaotaNav.go(sessId);
	else if (window.Alpine) Alpine.store('nav').go(sessId);
};
const studioLaunchBtn = document.getElementById('studioOpenBtn');
if (studioLaunchBtn)
	studioLaunchBtn.addEventListener('click', () => window.openStudio('workspace'));
document.querySelectorAll('.bstat').forEach((button) =>
	button.addEventListener('click', () => {
		if (window.openStudio) window.openStudio(button.dataset.tab);
	}),
);

async function runReflection(isAuto) {
	if (isReflecting) return;
	isReflecting = true;
	turnsSinceLearn = 0;
	if (!isAuto && learnButton) {
		learnButton.disabled = true;
		learnButton.innerHTML = ic('brain') + ' ' + window.t('app.learning');
	}
	if (memResult)
		memResult.innerHTML = isAuto
			? ic('brain') + ' ' + window.t('app.learning_bg')
			: window.t('app.learning_msg');
	try {
		const form = new FormData();
		form.append('brain', currentBrainPath());
		const obj = await (await fetch('/reflect', { method: 'POST', body: form })).json();
		if (obj.ok) {
			if (memResult)
				memResult.innerHTML =
					(isAuto ? ic('brain') + ' ' + window.t('app.selflearn_prefix') + ' ' : '') +
					escapeHtml(obj.summary || window.t('app.learned_done'));
			if (obj.facts != null && memCount) memCount.textContent = obj.facts;
		} else {
			if (memResult)
				memResult.innerHTML =
					ic('triangle-alert', { cls: 'ic-warn' }) +
					' ' +
					escapeHtml(obj.error || window.t('app.learn_failed'));
		}
	} catch (err) {
		if (memResult)
			memResult.innerHTML =
				ic('triangle-alert', { cls: 'ic-warn' }) + ' ' + window.t('app.err_net');
	} finally {
		isReflecting = false;
		if (!isAuto && learnButton) {
			learnButton.innerHTML = ic('brain') + ' ' + window.t('app.learn_from_convo');
			learnButton.disabled = false;
		}
	}
}

// learnBtn may be null: the old learn panel left index.html, replaced by the
// Self-learn page and the learn.py engine.
if (learnButton) learnButton.addEventListener('click', () => runReflection(false));

// Periodic self-learning during long sessions, called every N turns. It runs
// only if the old panel still exists; without it, learning happens server-side
// (learn.py queues per turn), so no hidden /reflect is spawned anymore.
function autoLearnIfDue() {
	if (!learnButton) return;
	turnsSinceLearn++;
	if (learnAuto && !isReflecting && turnsSinceLearn >= LEARN_EVERY_TURNS) {
		runReflection(true);
	}
}

// == File attachments -> saved into Sources ==
let queuedFiles = [];
// The passage being quoted (chat-quote.js): {text}. It rides at the top of the
// next message sent, then clears itself.
let quoteDraft = null;
const attachBar = document.getElementById('attachBar');
const filePicker = document.getElementById('fileInput');
const dropOverlay = document.getElementById('dropOverlay');

// ---- The note open in the editor, PINNED to the chat box ---- It differs from
// an attachment in two ways: (1) it survives sending, acting as the input file
// for the whole conversation, so whatever file is open is the one being worked
// on; (2) nothing is uploaded, it just points to a file already in the brain.
// Opening another file replaces it; the chip's close button unpins it.
let pinnedDoc = null; // {name, rel, abs, brain}
const PINNED_NOTE_KEY = 'naota.pinnedNote';

function storePinState() {
	try {
		if (pinnedDoc) localStorage.setItem(PINNED_NOTE_KEY, JSON.stringify(pinnedDoc));
		else localStorage.removeItem(PINNED_NOTE_KEY);
	} catch (err) {}
}
function restorePinState() {
	try {
		const rawText = localStorage.getItem(PINNED_NOTE_KEY);
		const prog = rawText ? JSON.parse(rawText) : null;
		// A pin from another brain is stray: its file is no longer inside the brain that
		// is open.
		if (prog && prog.abs && prog.brain === currentBrainPath()) pinnedDoc = prog;
	} catch (err) {}
}

// Hint line right under the chips (e.g. "a file failed to upload"). Cleared on
// the next file removal or new upload.
let attachmentNote = '';
function drawChips() {
	try {
		refreshStopBtn();
	} catch (err) {} // attaching switches voice chat to send
	attachBar.classList.toggle(
		'has-items',
		queuedFiles.length > 0 || !!pinnedDoc || !!attachmentNote || !!quoteDraft,
	);
	attachBar.innerHTML = '';
	if (quoteDraft && window.NaotaQuote) {
		const chipEl = document.createElement('div');
		chipEl.className = 'attach-chip quote-chip';
		chipEl.title = quoteDraft.text.slice(0, 600);
		chipEl.innerHTML =
			`<div class="chip-ico">${ic('quote')}</div>` +
			`<div class="chip-info"><span class="chip-name">${escapeHtml(window.NaotaQuote.xemTruoc(quoteDraft.text))}</span>` +
			`<span class="chip-meta">${escapeHtml(window.t('app.quote_meta'))}</span></div>` +
			`<button class="chip-x" data-unquote="1" title="${escapeHtml(window.t('app.quote_remove'))}"` +
			` aria-label="${escapeHtml(window.t('app.quote_remove'))}">${ic('x')}</button>`;
		attachBar.appendChild(chipEl);
	}
	if (pinnedDoc) {
		const chipEl = document.createElement('div');
		chipEl.className = 'attach-chip pinned';
		chipEl.setAttribute('role', 'button');
		chipEl.tabIndex = 0;
		chipEl.title = `${pinnedDoc.abs}\n${window.t('app.pin_title')}`;
		chipEl.innerHTML =
			`<div class="chip-ico">${ic('file-text')}</div>` +
			`<div class="chip-info"><span class="chip-name">${escapeHtml(pinnedDoc.name)}</span>` +
			`<span class="chip-meta">${window.t('app.pin_meta')}</span></div>` +
			`<span class="chip-edit" aria-hidden="true">${ic('pen-line')}</span>` +
			`<button class="chip-x" data-unpin="1" title="${window.t('app.unpin_file')}">${ic('x')}</button>`;
		// Clicking the chip goes back to the spot being edited. The X button sits inside
		// the chip and must be excluded, otherwise unpinning would immediately reopen
		// the file just dropped.
		chipEl.addEventListener('click', (ev) => {
			if (ev.target.closest && ev.target.closest('.chip-x')) return;
			reopenPinnedDoc();
		});
		chipEl.addEventListener('keydown', (ev) => {
			if (ev.key !== 'Enter' && ev.key !== ' ') return;
			ev.preventDefault();
			reopenPinnedDoc();
		});
		attachBar.appendChild(chipEl);
	}
	queuedFiles.forEach((item, idx) => {
		const chipEl = document.createElement('div');
		chipEl.className =
			'attach-chip' + (item.uploading ? ' uploading' : '') + (item.loi ? ' loi' : '');
		// A freshly pasted or picked image must be ZOOMABLE straight from the attachment
		// bar; it used to be a static thumbnail you had to send and reopen to view
		// properly. Prefer the server URL once uploaded, and fall back to the blob
		// during upload so the picture shows without waiting.
		const thumbUrl = item.kind === 'image' ? item.url || item.preview || '' : '';
		const thumbMarkup = thumbUrl
			? `<a class="nt-img-link chip-thumb" href="${escapeHtml(thumbUrl)}"` +
				` data-img-ten="${escapeHtml(item.name || '')}" target="_blank"` +
				` rel="noopener" data-i18n-title="chat.att_zoom"` +
				` title="${escapeHtml(t('chat.att_zoom'))}">` +
				`<img src="${escapeHtml(thumbUrl)}" alt=""></a>`
			: `<div class="chip-ico">${item.uploading ? ic('loader', { cls: 'ic-spin' }) : ic('file-text')}</div>`;
		const metaText = item.uploading
			? item.statusText || window.t('app.att_processing')
			: item.statusText
				? item.statusText
				: fmtSize(item.size) + (item.folder ? ` → ${escapeHtml(item.folder)}` : '');
		const reloadBtnMarkup =
			item.loi && item.file && !item.uploading
				? `<button class="chip-retry" data-i="${idx}" title="${escapeHtml(window.t('app.att_retry'))}" aria-label="${escapeHtml(window.t('app.att_retry'))}">${ic('rotate-cw')}</button>`
				: '';
		chipEl.innerHTML = `${thumbMarkup}<div class="chip-info"><span class="chip-name">${escapeHtml(item.name)}</span><span class="chip-meta">${metaText}</span></div>${reloadBtnMarkup}<button class="chip-x" data-i="${idx}">${ic('x')}</button>`;
		attachBar.appendChild(chipEl);
	});
	if (attachmentNote) {
		const noteEl = document.createElement('div');
		noteEl.className = 'attach-note';
		noteEl.textContent = attachmentNote;
		attachBar.appendChild(noteEl);
	}
	attachBar
		.querySelectorAll('.chip-retry')
		.forEach((node) => node.addEventListener('click', () => retryAttachment(+node.dataset.i)));
	attachBar.querySelectorAll('.chip-x').forEach((node) =>
		node.addEventListener('click', () => {
			if (node.dataset.unquote) {
				quoteDraft = null;
				drawChips();
			} else if (node.dataset.unpin) NaotaPin.clear();
			else dropAttachment(+node.dataset.i);
		}),
	);
}

// Clicking the pinned chip returns to editing that file. Three routes, tried in
// order: 1. The DOCKED editor in console.js (NaotaOpenNoteAt), the same one used
// initially, with the vault tree beside it; if the file is already open it just
// brings it into view without reloading, keeping unsaved typing. It returns
// false on narrow screens or before console.js has loaded. 2. The centered
// pop-up editor (file-editor.js), the phone fallback. 3. The Files page, the
// route that file links in chat already use. pinnedNote.rel is a BROWSE-relative
// path (openNote pins exactly what it was given), and routes 2 and 3 accept both
// bare and brain-rooted paths, so no trimming is needed.
function reopenPinnedDoc() {
	if (!pinnedDoc || !pinnedDoc.rel) return;
	const relPath = pinnedDoc.rel;
	try {
		if (
			typeof window.NaotaOpenNoteAt === 'function' &&
			window.NaotaOpenNoteAt(relPath, pinnedDoc.name)
		)
			return;
	} catch (err) {}
	if (typeof window.NaotaEditFile === 'function') {
		window.NaotaEditFile(relPath);
		return;
	}
	if (typeof window.NaotaOpenFiles === 'function') window.NaotaOpenFiles(relPath);
}

// API that console.js (the note editor) calls when opening or closing a file.
const NaotaPin = {
	get() {
		return pinnedDoc;
	},
	set(noteEl) {
		if (!noteEl || !noteEl.abs) return;
		pinnedDoc = {
			name: noteEl.name || noteEl.rel || '',
			rel: noteEl.rel || '',
			abs: noteEl.abs,
			brain: currentBrainPath(),
		};
		storePinState();
		drawChips();
	},
	clear() {
		pinnedDoc = null;
		storePinState();
		drawChips();
	},
};
window.NaotaPin = NaotaPin;
function fmtSize(node) {
	if (node < 1024) return node + ' B';
	if (node < 1048576) return (node / 1024).toFixed(0) + ' KB';
	return (node / 1048576).toFixed(1) + ' MB';
}
function dropAttachment(idx) {
	const item = queuedFiles[idx];
	if (item && item.preview) URL.revokeObjectURL(item.preview);
	queuedFiles.splice(idx, 1);
	attachmentNote = '';
	drawChips();
}
function dropAttachments() {
	queuedFiles.forEach((item) => {
		if (item.preview) URL.revokeObjectURL(item.preview);
	});
	queuedFiles = [];
	attachmentNote = '';
	drawChips();
}

// Chat file upload. The chip shows the percent sent and tells the two phases
// apart ("sending 45%" is the network, "server saving" is the server), so a
// stuck upload points at its cause. A stall watch replaces a fixed 3-minute cap:
// large files on slow links finish while bytes keep flowing, and
// NaotaUpload.STALL_MS with no progress aborts and retries up to the limit.
// After the last failure the chip offers a retry that resends the same file. The
// XHR and stall logic live in chat-upload.js (NaotaUpload.send, shared with Team
// chat); errors carry `kind`: "stall", "server", "net" or "client".
const UPLOAD_RETRIES = window.NaotaUpload.RETRIES; // auto-retries after a stall or dropped connection
function guiUpload(form, onProgress, optionEl) {
	return window.NaotaUpload.send(form, onProgress, optionEl);
}

async function sendFile(upFile, attEntry) {
	const isImage = upFile.type.startsWith('image/');
	let doneCb = null;
	const isNew = !attEntry;
	if (isNew) {
		attEntry = {
			name: upFile.name || 'paste.png',
			kind: isImage ? 'image' : 'file',
			preview: isImage ? URL.createObjectURL(upFile) : null,
			path: null,
			size: upFile.size,
			sources: null,
			attachments: null,
		};
	}
	// Keep the File object itself so the chip's retry button can resend without
	// picking it again.
	attEntry.file = upFile;
	// Empty (0-byte) file: uploading only yields a cryptic server error. Flag it on
	// the chip at once and suggest another way to add the image (images dragged on
	// iPhone sometimes reach the browser empty).
	if (!upFile.size) {
		attEntry.uploading = false;
		attEntry.loi = true;
		attEntry.statusText = window.t('app.att_empty');
		attEntry.xong = Promise.resolve();
		if (isNew) queuedFiles.push(attEntry);
		drawChips();
		return;
	}
	attEntry.uploading = true;
	attEntry.loi = false;
	attEntry.statusText = window.t('app.att_uploading');
	// An "upload finished" promise (resolved on success or failure) so sendMessage
	// can wait instead of sending without the file.
	attEntry.xong = new Promise((resp2) => {
		doneCb = resp2;
	});
	if (isNew) queuedFiles.push(attEntry);
	attachmentNote = '';
	drawChips();
	try {
		await sendUploadRequest(upFile, attEntry);
	} finally {
		attEntry.uploading = false;
		drawChips();
		if (doneCb) doneCb();
	}
}
function toMegabytes(node) {
	return (node / 1048576).toFixed(1).replace(/\.0$/, '');
}
async function sendUploadRequest(upFile, attEntry) {
	// Only STAGE the file for Naota to read; no automatic convert or save. Saving to
	// Sources happens only on user request.
	let painted = 0;
	const onProgress = (sentBytes, totalBytes) => {
		if (sentBytes < 0) attEntry.statusText = window.t('app.att_saving');
		else {
			const percent = totalBytes ? Math.min(99, Math.floor((sentBytes * 100) / totalBytes)) : 0;
			attEntry.statusText =
				totalBytes >= 1048576
					? window.t('app.att_progress_mb', {
							pct: percent,
							done: toMegabytes(sentBytes),
							total: toMegabytes(totalBytes),
						})
					: window.t('app.att_progress', { pct: percent });
		}
		// Progress events fire densely; repainting the chip at most 4 times per second
		// is enough to show movement.
		const nowMs = Date.now();
		if (sentBytes < 0 || nowMs - painted > 250) {
			painted = nowMs;
			drawChips();
		}
	};
	for (let attempt = 0; ; attempt++) {
		const form = new FormData();
		form.append('file', upFile, attEntry.name);
		form.append('brain', currentBrainPath());
		let reply;
		try {
			reply = await guiUpload(form, onProgress);
		} catch (err) {
			const noticeKind = (err && err.kind) || (err && err.name === 'TypeError' ? 'client' : 'net');
			if (noticeKind === 'client') {
				try {
					console.error('[upload] browser-side error:', err);
				} catch (ignoredErr) {}
				attEntry.loi = true;
				attEntry.statusText = window.t('app.att_client_err', {
					msg: String((err && (err.detail || err.message)) || err).slice(0, 80),
				});
				return;
			}
			// Retry automatically when the network stalls or drops (a partial save on the
			// server is harmless since each attempt uses its own temp filename). If the
			// server goes silent after receiving everything, do NOT keep retrying.
			if (noticeKind !== 'server' && attempt < UPLOAD_RETRIES) {
				attEntry.statusText = window.t('app.att_retrying', { n: attempt + 2 });
				drawChips();
				await new Promise((resp2) => setTimeout(resp2, 1500 * (attempt + 1)));
				continue;
			}
			attEntry.loi = true;
			attEntry.statusText =
				noticeKind === 'server'
					? window.t('app.att_server_slow')
					: noticeKind === 'stall'
						? window.t('app.att_stalled')
						: window.t('app.err_net_low');
			return;
		}
		if (reply.status < 200 || reply.status >= 300) {
			attEntry.loi = true;
			attEntry.statusText = window.t('app.att_server_err', { code: reply.status });
			return;
		}
		let upper = null;
		try {
			upper = JSON.parse(reply.text);
		} catch (err) {}
		if (!upper || !upper.ok) {
			attEntry.loi = true;
			attEntry.statusText =
				upper && upper.error
					? window.t('app.err_low') + ': ' + upper.error
					: window.t('app.att_upload_err');
			return;
		}
		attEntry.path = upper.staged;
		attEntry.name = upper.name;
		attEntry.size = upper.size;
		attEntry.kind = upper.kind;
		attEntry.url = upper.url || ''; // server URL for viewing again (used by bubbles, not blob)
		attEntry.sources = upper.sources;
		attEntry.attachments = upper.attachments;
		attEntry.statusText = '';
		return;
	}
}
function retryAttachment(idx) {
	const item = queuedFiles[idx];
	if (!item || item.uploading || !item.file) return;
	sendFile(item.file, item);
}

const attachBtn = document.getElementById('attachBtn');
if (attachBtn) attachBtn.addEventListener('click', () => filePicker.click());
filePicker.addEventListener('change', () => {
	[...filePicker.files].forEach((fileObj) => sendFile(fileObj));
	filePicker.value = '';
});

// The composer "+" menu (composer-plus.js) uses the same upload path and
// attachment list.
window.NaotaAttach = {
	pick: () => filePicker.click(),
	upload: (fileObj) => sendFile(fileObj),
	addBrainFile: (row) => {
		if (!row || !row.path || queuedFiles.some((item) => item.path === row.path)) return;
		queuedFiles.push({
			name: row.name,
			kind: row.kind || 'file',
			preview: null,
			url: row.url || null,
			path: row.path,
			size: row.size || 0,
			sources: null,
			attachments: null,
			uploading: false,
			loi: false,
			xong: Promise.resolve(),
		});
		drawChips();
	},
	note: (str) => {
		attachmentNote = String(str || '');
		drawChips();
	},
};

// Pasting an image adds it as an attachment. Text pastes normally; above 12,000
// characters or 150 lines chat-paste.js offers: paste, attach as .txt, or
// cancel.
function pasteAsTextFile(txt) {
	sendFile(window.NaotaPaste.textFile(txt));
}
// Files only go to the main chat while it is visible (Naota screen, or a page
// with body.on-chat).
function chatIsVisible() {
	const pageCtx = pageContext();
	return !pageCtx || pageCtx === 'home' || document.body.classList.contains('on-chat');
}
document.addEventListener('paste', (ev) => {
	if (ev.defaultPrevented || !chatIsVisible()) return;
	const clipItems = ev.clipboardData?.items;
	if (!clipItems) return;
	for (const row of clipItems) {
		if (row.kind === 'file') {
			const fileObj = row.getAsFile();
			if (fileObj) {
				snapshotFile(fileObj).then(sendFile);
				ev.preventDefault();
			} // copy immediately, same as on drop
		}
	}
	// Chat box only. Other fields (Connections form, brain naming...) keep ordinary
	// Ctrl+V.
	if (ev.defaultPrevented || ev.target !== chatInput) return;
	const pasteApi = window.NaotaPaste;
	const pastedText = ev.clipboardData.getData('text/plain') || '';
	if (!pasteApi || !pasteApi.isLong(pastedText)) return; // moderate text: let the browser paste so Ctrl+Z works
	ev.preventDefault();
	const selRange = { start: chatInput.selectionStart, end: chatInput.selectionEnd };
	pasteApi.offer(pastedText, (val) => pasteApi.insertAt(chatInput, selRange, val), pasteAsTextFile);
});

// Drag and drop. Boxes with their own drop target (project drawer, Teams, a
// customer reply) carry [data-localdrop], and files dropped there stay there.
const isLocalDrop = (ev) =>
	!!(ev.target && ev.target.closest && ev.target.closest('[data-localdrop]'));
let dragNesting = 0;
window.addEventListener('dragenter', (ev) => {
	if (ev.dataTransfer && [...ev.dataTransfer.types].includes('Files')) {
		dragNesting++;
		if (!isLocalDrop(ev) && chatIsVisible()) dropOverlay.classList.add('show');
	}
});
// dragover fires continuously, so it drives the overlay toggle.
window.addEventListener('dragover', (ev) => {
	ev.preventDefault();
	if (isLocalDrop(ev) || !chatIsVisible()) dropOverlay.classList.remove('show');
	else if (dragNesting > 0) dropOverlay.classList.add('show');
});
window.addEventListener('dragleave', () => {
	if (--dragNesting <= 0) {
		dragNesting = 0;
		dropOverlay.classList.remove('show');
	}
});
// Capture phase: a drop stopped by a local zone never bubbles up here, which
// would leave the overlay stuck.
window.addEventListener(
	'drop',
	() => {
		dragNesting = 0;
		dropOverlay.classList.remove('show');
	},
	true,
);
window.addEventListener('drop', (ev) => {
	if (isLocalDrop(ev)) return; // the local zone handled it
	ev.preventDefault(); // otherwise the browser opens the file over Naota
	if (!chatIsVisible()) return;
	// snapshotFile runs inside the event handler, before any await (see that function).
	if (ev.dataTransfer?.files)
		[...ev.dataTransfer.files]
			.map(snapshotFile)
			.forEach((prog) => prog.then((fileObj) => sendFile(fileObj)));
});
// Copy the file's data AT the moment of drop or paste. iPhone allows reading a
// dragged file (say a fresh screenshot dragged from the screen corner) only
// while the event is running; the upload reads it LATER, after access has
// lapsed, so the chip shows the image yet sending fails. The read must START
// synchronously inside the event; if it succeeds, wrap the copy in a new File,
// otherwise return the original file as before.
function snapshotFile(fileObj) {
	let docText;
	try {
		docText = fileObj.arrayBuffer();
	} catch (failure) {
		return Promise.resolve(fileObj);
	}
	return Promise.resolve(docText)
		.then((samples) =>
			samples && samples.byteLength
				? new File([samples], fileObj.name || 'anh-keo-tha.png', {
						type: fileObj.type || 'application/octet-stream',
						lastModified: fileObj.lastModified || Date.now(),
					})
				: fileObj,
		)
		.catch(() => fileObj);
}

// == Events == Maximum height the chat box may reach, computed on demand so a
// resized window still gets the right limit.
function capChatInput() {
	return document.body.classList.contains('on-chat') ? Math.round(window.innerHeight * 0.4) : 200;
}
chatInput.addEventListener('input', () => {
	// With text present the send button appears beside Stop, replacing voice chat.
	if (isBusyTurn) syncBusyUi();
	else refreshStopBtn();
	chatInput.style.height = 'auto';
	// The input GROWS WITH ITS TEXT like claude.ai: a new line reveals the whole
	// message instead of scrolling inside a 3-line box. On the Chat page the cap is
	// 40% of the screen (measured while typing, so resizing stays correct); on the
	// main screen the input sits in a narrower right column, so it caps at 200px and
	// scrolls beyond that. CSS keeps only a 45vh safety net and no longer limits it.
	chatInput.style.height = Math.min(chatInput.scrollHeight, capChatInput()) + 'px';
	notifyTyping();
	try {
		if (suggestCtl) suggestCtl.onInput();
	} catch (err) {}
});
// Notify the server that the owner began typing, no more than once per 20 s per
// conversation, so it can reopen that conversation's engine process before the
// message arrives (warm_pool.prewarm). Nothing is sent during a running turn.
let typingHintSentAt = 0,
	typingHintFor = '';
function notifyTyping() {
	// Just a hint, not a message: without an open socket there is nothing to warm
	// up.
	const chatId = activeSid,
		nowTs = Date.now();
	const isOpen = !!chatSocket && chatSocket.readyState === WebSocket.OPEN;
	const isDue = chatId !== typingHintFor || nowTs - typingHintSentAt >= 20000;
	if (chatId && isOpen && isDue && !isBusyTurn && chatInput.value.trim()) {
		typingHintSentAt = nowTs;
		typingHintFor = chatId;
		try {
			chatSocket.send(JSON.stringify({ action: 'typing', session_id: chatId }));
		} catch (err) {}
	}
}
// Enter sends on desktop; during IME composition or on touch screens (Enter =
// newline) it never sends. The logic lives in chat-acts.js
// (NaotaActs.enterSends) so Team chat behaves the same.
const imeState = window.NaotaActs.trackComposition(chatInput);
// After Naota replies, a predicted next message appears grey in the empty box;
// Tab (or the ">" next to it) accepts it. It persists while the owner types
// matching text, Right Arrow takes one word, and a draft that diverges is
// completed after a brief pause. Shared with Team chat (chat-suggest.js).
const suggestCtl = window.NaotaSuggest
	? window.NaotaSuggest.attach({
			input: () => chatInput,
			composing: () => imeState(),
			maxHeight: () => capChatInput(),
			// Dictation and voice calls type into the box themselves, so no suggestions over
			// them.
			quiet: () => handsFreeActive() || !!document.querySelector('#hudVoice.dictating'),
		})
	: null;
function hideSuggest() {
	try {
		if (suggestCtl) suggestCtl.clear();
	} catch (err) {}
}
chatInput.addEventListener('keydown', (ev) => {
	if (suggestCtl && suggestCtl.onKeydown(ev)) return;
	if (window.NaotaActs.enterSends(ev, imeState())) {
		ev.preventDefault();
		sendMessage();
	}
});
sendBtn.addEventListener('click', () => sendMessage());

// Always-listening (hands-free) mode: one press listens continuously until
// pressed again.
let talkMode = false;

// Leave hands-free from something OTHER than a user press (a broken mic).
// Centralised because the state lives in three places, the variable, the
// button's CSS class, and the speaker switch, and missing one makes the UI lie:
// the button still glows "listening" while nothing is listening.
function stopHandsFree() {
	adaptUi.cancel();
	adaptiveCarry = '';
	adaptivePending.clear();
	listenGate.stop();
	liveAwaitingWake = false;
	liveBusyTill = 0;
	liveToolCalls = 0;
	wakeVoice.cancelListening();
	sendGeneration++;
	clearTimeout(fillerTimer);
	fillerTimer = null;
	queuedFiller = null;
	fillerQueue = [];
	fillerOpts = null; // hanging up drops the pending filler line
	clearTimeout(offlineQueueTimer);
	offlineQueueTimer = null;
	offlineQueue = [];
	uploadWait = null;
	fromVoice = false;
	talkMode = false;
	voice.handsFree = false; // stop barge-in watch now, skip the 500 ms loop
	voiceBtn.classList.remove('handsfree');
	// Call: hanging up hides the call bar, resets the mic button to "call", and
	// makes the next call try the main route again (fallBackToStandard switches mode
	// for ONE call only). Wrapped in try because some tests extract this function
	// alone, without a call bar.
	try {
		callMicMuted = false;
		voice.muted = false;
		callSessionId = null;
		if (callStrip) callStrip.hide();
		voiceBtn.classList.remove('in-call');
		voiceBtn.title = window.t('bar.mic');
		voiceBtn.setAttribute('aria-label', window.t('bar.mic'));
		if (callState && callState.voice_mode) setVoiceMode(callState.voice_mode);
		// On hang-up, stop the waiting-time level meter and let the screen auto-lock
		// normally again.
		stopLevelWatch();
		if (window.NaotaScreenAwake) window.NaotaScreenAwake.release();
		if (earlyLiveSession) {
			clearTimeout(earlyLiveSession.henHuy);
			earlyLiveSession = null;
		} // early-connected session (stopLive closes it)
		callConnected = false; // next call may fall back to Basic if Live won't open
	} catch (err) {}
	voice.cancelListening();
	voice.stopSpeaking();
	stopLive();
	// Hang-up: stopLive only pauses Live audio so the call can resume after the wait;
	// release it now.
	try {
		if (window.NaotaVoiceLive && window.NaotaVoiceLive.release) window.NaotaVoiceLive.release();
	} catch (err) {}
	applyActions(turnTaker.micOff());
	refreshVoiceFocus();
	try {
		if (window.NaotaTts) window.NaotaTts.set(false);
	} catch (err) {}
	try {
		refreshStopBtn();
	} catch (err) {} // tests run this function on its own
}

// Mic error message. Name the ACTUAL cause, since the three causes need very
// different fixes and a blanket "grant permission" is advice that cannot work in
// two of the three cases.
function warnMicError(failure) {
	if (failure === 'not-allowed') {
		// Outside a secure context the browser blocks the mic outright and never asks
		// for permission. Telling users to "grant access" sends them hunting for a
		// button that does not exist. Common when Naota is opened via a LAN address or a
		// domain without HTTPS.
		if (!window.isSecureContext) {
			alert(window.t('app.mic_insecure') + '\n' + '\n' + window.t('app.mic_insecure_fix'));
		} else {
			alert(window.t('app.mic_denied') + '\n' + '\n' + window.t('app.mic_denied_fix'));
		}
	} else if (failure === 'audio-capture') {
		// This error used to be fully silent: the mic never worked and nothing explained
		// why.
		alert(window.t('app.mic_none') + '\n' + '\n' + window.t('app.mic_none_fix'));
	} else if (failure === 'service-not-allowed') {
		alert(
			window.t('app.mic_service_blocked') + '\n' + '\n' + window.t('app.mic_service_blocked_fix'),
		);
	} else if (failure === 'not-supported') {
		alert(window.t('app.mic_unsupported'));
	}
	// Other errors (network, start-failed...) get NO dialog: they are transient and
	// retry on their own, whereas a dialog blocks the whole page.
}
voiceBtn.addEventListener('click', () => {
	if (callMode !== 'live' && !voice.isSupported()) {
		alert(window.t('app.voice_unsupported'));
		return;
	}
	talkMode = !talkMode;
	if (talkMode) listenGate.start();
	voiceBtn.classList.toggle('handsfree', talkMode);
	refreshStopBtn();
	if (talkMode) {
		// Pressing the mic starts a CALL: the call bar appears and the mic button
		// becomes Hang up.
		callMicMuted = false;
		callSessionId = activeSid || null;
		voiceBtn.classList.add('in-call');
		voiceBtn.title = window.t('call.hangup');
		voiceBtn.setAttribute('aria-label', window.t('call.hangup'));
		if (callStrip) {
			callStrip.show(callRouteName());
			refreshCallBar();
		}
		// Keep the screen awake during the call: when a phone locks, the browser cuts
		// the mic.
		try {
			if (window.NaotaScreenAwake) window.NaotaScreenAwake.hold();
		} catch (err) {}
	}
	voice.handsFree = talkMode && callMode !== 'live'; // enable now, skip the 500 ms loop
	// Speaker follows the mic: turning listening on means a voice conversation, so
	// Naota answers aloud; turning it off returns to typing and Naota stays silent.
	// Phones had no other speaker toggle, so one mic button covers both directions.
	try {
		if (window.NaotaTts) window.NaotaTts.set(talkMode);
	} catch (err) {}
	// Live tier: the mic button opens a direct speech session in place of Web Speech
	// + TTS.
	if (callMode === 'live') {
		// Unlock call audio during this press, so a session reopened later without a
		// press (after the wait) can still hear and play on iPhone (voice-live.js
		// unlock).
		if (talkMode) {
			try {
				if (window.NaotaVoiceLive && window.NaotaVoiceLive.unlock) window.NaotaVoiceLive.unlock();
			} catch (err) {}
		}
		// a call taken from the incoming-call card starts with its reminder line
		// (incomingFromReminder).
		if (talkMode) startLive(takeIncomingOpener());
		else stopHandsFree();
		return;
	}
	if (talkMode) {
		adaptUi.start();
		voice.startListening();
	} else {
		stopHandsFree();
	}
});

// ---- Microphone: handled automatically, no settings field (voice-call-spec
// section 5) ---- Silence before sending defaults to 1.2 seconds; a device that
// chose another value in an older version keeps it (the old value still
// applies). Voice barge-in on Naota is ALWAYS on, since a call you cannot
// interrupt is one-way; the old key naota.bargeIn = "0" has no field to
// re-enable it, so it is ignored.
(() => {
	const endpointMs = parseInt(localStorage.getItem('naota.endpoint') || '1200', 10);
	turnTaker.opts.minDelay = [500, 800, 1200].includes(endpointMs) ? endpointMs : 1200;
	voice.bargeEnabled = true;
})();

// Resume listening when idle (not processing, not speaking) to keep the mic
// alive in hands-free.
setInterval(() => {
	// Hands-free flag for voice.js: barge-in should only be watched while the user
	// is genuinely talking by voice. It is synced here rather than at each place
	// hands-free toggles (mic button, Esc, mic failure, Live session closing: five
	// spots), because missing one causes false interrupts, dead silence, or
	// listening after the user went back to typing. This loop runs twice a second,
	// so drift is negligible.
	voiceFocusTick();
	voice.handsFree = talkMode && callMode !== 'live' && !listenGate.waiting();
	// `micHong()` is the second guard (the first is stopHandsFree() in onError). Both
	// stay because this loop runs twice a second, and one missed tick means another
	// dialog in the user's face. The `!isBusyTurn` requirement is gone: while
	// Naota is thinking, people must still be able to interject or add context, as
	// with a real person. The old guard shut the mic for the whole processing time
	// (sometimes tens of seconds), so speech went unheard, which happened in
	// practice. A message spoken then goes through sendMessage, which stops the old
	// turn and resends with the new line; the first message is already in the
	// session store, so the model keeps full context.
	if (
		talkMode &&
		callMode !== 'live' &&
		!voice.isListening &&
		(!voice.isSpeaking() || voice._awaitingFirstAudio) &&
		!voice.isTranscribing &&
		adaptUi.canListen() &&
		!(voice.micHong && voice.micHong())
	) {
		voice.startListening(true, !!voice._awaitingFirstAudio); // keep loading audio until new text arrives
	}
}, 500);

document.getElementById('voiceFocusResume').addEventListener('click', () => {
	// On a press, unlock Live audio again before the session reopens (voice-live.js
	// unlock).
	try {
		if (callMode === 'live' && window.NaotaVoiceLive && window.NaotaVoiceLive.unlock)
			window.NaotaVoiceLive.unlock();
	} catch (err) {}
	continueVoiceFocus();
});

// Space no longer opens the mic: the mic button calls and Esc hangs up. Removed
// so a stray Space press cannot start listening, and so a walkie-talkie mode
// does not coexist with the call mode.
document.addEventListener('keydown', (ev) => {
	if (ev.code === 'Escape') {
		// Esc only leaves hands-free, turns off the mic, and closes the node popup if
		// open. It no longer stops the reply or interrupts Naota speaking (removed on
		// request, since mute and Stop buttons exist).
		stopHandsFree();
		try {
			if (window.NaotaTts) window.NaotaTts.set(false);
		} catch (err2) {} // Esc = leave voice conversation
		if (typeof hideNodePopup === 'function') hideNodePopup();
	}
});

// Reset button.
document.getElementById('resetBtn').addEventListener('click', () => {
	stopHandsFree();
	if (chatSocket && chatSocket.readyState === WebSocket.OPEN)
		chatSocket.send(JSON.stringify({ action: 'reset' }));
	chatArea.innerHTML = '';
	chatLog = [];
	activeSid = null; // forget the saved session (stats kept)
	saveSession();
});

// ---- Voice / speed / listening language pickers ---- The seven voice radio
// cards, the speed slider and the two listening-language cards became select
// boxes, and the floating popover (a leftover from when the picker lived in the
// title bar) is gone; everything now sits directly in Settings. The localStorage
// keys are unchanged, so nobody gets reset.
const voiceSel = document.getElementById('voiceSel');
const rateSelect = document.getElementById('rateSel');
const storedVoice = localStorage.getItem('naota.voice') || 'en-US-EmmaMultilingualNeural';
const storedRate = parseFloat(localStorage.getItem('naota.rate') || '1.10');
// Listening language follows the UI language (the "Listening language" field is
// gone): en -> en-US, anything else -> vi-VN. Vietnamese mixed with English is
// already handled by the re-listening ear (voice_ear), so no manual choice is
// needed.
function speechLangForUi() {
	try {
		return window.NaotaI18n && window.NaotaI18n.lang() === 'en' ? 'en-US' : 'vi-VN';
	} catch (err) {
		return 'vi-VN';
	}
}
function rateAsPercent(resp2) {
	const prog = ((resp2 - 1) * 100).toFixed(0);
	return (prog >= 0 ? '+' : '') + prog + '%';
}
// Assigning a <select> a value missing from its options silently blanks it
// (empty box, no error, nobody notices). Every assignment therefore needs a
// fallback.
function pickOrFirst(selection, selectVal) {
	if (!selection) return selectVal;
	selection.value = selectVal;
	if (!selection.value) selection.selectedIndex = 0;
	return selection.value;
}
const currentVoice = pickOrFirst(voiceSel, storedVoice);
const speechLang = speechLangForUi();
// Speed: the old slider produced arbitrary values (1.37x) while the select has
// only 5 steps, so SNAP to the nearest step rather than leaving the box blank.
let currentRate = storedRate;
if (rateSelect) {
	let nearest = null;
	Array.from(rateSelect.options).forEach((opt2) => {
		const other = parseFloat(opt2.value);
		if (nearest === null || Math.abs(other - storedRate) < Math.abs(nearest - storedRate))
			nearest = other;
	});
	if (nearest !== null) {
		currentRate = nearest;
		rateSelect.value = nearest.toFixed(2);
	}
}
voice.setVoice(currentVoice);
voice.setRate(rateAsPercent(currentRate));
voice.setRecognitionLang(speechLang);
if (voiceSel)
	voiceSel.addEventListener('change', () => {
		voice.setVoice(voiceSel.value);
		localStorage.setItem('naota.voice', voiceSel.value);
	});
if (rateSelect)
	rateSelect.addEventListener('change', () => {
		const resp2 = parseFloat(rateSelect.value);
		voice.setRate(rateAsPercent(resp2));
		localStorage.setItem('naota.rate', resp2.toString());
	});
window.addEventListener('naota:i18n', () => {
	const langCode = speechLangForUi();
	if (langCode === voice.lang && !voice.langAuto) return;
	stopHandsFree();
	voice.setRecognitionLang(langCode);
});
// "Try it" button on the Voice card (console.js renderVoiceCard) on the Basic
// call route: reads one sentence in the chosen voice. force: a preview is an
// explicit action, so it plays even with the speaker off.
window.NaotaVoiceSample = () => voice.speak(window.t('app.voice_sample'), { force: true });
// Speaker tracks the call: pressing the mic calls (speaker on), hanging up turns
// it off (quick-settings.js keeps state). The "Read replies aloud" switch in
// Settings was dropped as a duplicate of the mic button. Resume the AudioContext
// on the first user interaction so the analyser pulse works.
function wakeAudio() {
	try {
		voice._ensureCtx();
	} catch (err) {}
}
document.addEventListener('click', wakeAudio, { once: true });
document.addEventListener('keydown', wakeAudio, { once: true });

// Display label for EACH provider. There used to be only two branches,
// openrouter or CLI, so Groq/Gemini/OpenAI all showed "CLI", which is wrong and
// breaks the CLAUDE.md rule of naming the engine actually running.
const ENGINE_LABEL = {
	'anthropic-cli': 'Claude Code',
	'openai-oauth': 'ChatGPT',
	'openrouter': 'OpenRouter',
	'openai': 'OpenAI',
	'anthropic-api': 'Anthropic',
	'gemini': 'Gemini',
	'groq': 'Groq',
	'deepseek': 'DeepSeek',
	'ollama': 'Ollama',
	// The two subscription-plan CLI engines. Their labels must stay distinct from
	// the API provider of the same name: different route and different billing (a
	// paid plan versus a per-call API key).
	'grok-cli': 'Grok Build',
	'antigravity-cli': 'Antigravity',
	// An owner-configured gateway: the label names the wire format, not the vendor
	// behind it.
	'openai-compat': 'OpenAI Compatible',
	'anthropic-compat': 'Anthropic Compatible',
};
// Footer line under each reply: engine, model, mode and input tokens of that
// turn, so users can see whether the mode they picked pays off before any quota
// warning. Labels say what each mode does and match the buttons on the Usage
// page; "send everything" is what "Off" selects and is the safest. Engine and
// model sit on every message rather than in one chat-wide badge, so a chat that
// changed models or fell back to a backup still credits each answer to the brain
// that wrote it.
const CONTEXT_PATH_LABELS = {
	legacy: 'app.ctx_legacy',
	sources: 'app.ctx_sources',
	fast: 'app.ctx_fast',
	readonly: 'app.ctx_readonly',
	orchestrator: 'app.ctx_orchestrator',
	write: 'app.ctx_write',
	workflow: 'app.ctx_workflow',
	// A dedicated bot is lighter even than Ultra-saving mode (no CLAUDE.md, no
	// MEMORY.md, no tool specs), so it has its own name; lumping it under "Full"
	// would state the reverse of the truth.
	bot: 'app.ctx_bot',
};
function drawContextLine(msgNode, pkt) {
	// Draw even when there is an engine but no ctx_path: the two come from different
	// parts of the payload, and dropping the whole line for one missing half throws
	// away the half we have.
	if (!msgNode || !pkt || !(pkt.ctx_path || pkt.engine)) return;
	const existing = pkt.ctx_path === 'legacy';
	const prevTurn = msgNode.querySelector('.msg-ctx');
	if (prevTurn) prevTurn.remove();
	const elm = document.createElement('div');
	// The "saved" class (distinct styling) only means something when the turn is
	// KNOWN to have used the saving path. Without ctx_path, do not guess; tagging it
	// anyway lies through colour.
	elm.className = 'msg-ctx' + (pkt.ctx_path && !existing ? ' saved' : '');
	// Clicking opens the Usage page, whose level selector sits at the top; showing
	// the active mode without saying where to change it would only frustrate.
	elm.dataset.usageGoto = 'usage';
	const segments = [];
	if (pkt.engine) {
		// Model name shortened to fit the line; the full name lives in the tooltip
		// below.
		segments.push(
			(ENGINE_LABEL[pkt.engine] || pkt.engine) +
				(pkt.model ? ' · ' + shortModelName(pkt.model) : ''),
		);
	}
	if (pkt.ctx_path)
		segments.push(
			CONTEXT_PATH_LABELS[pkt.ctx_path]
				? window.t(CONTEXT_PATH_LABELS[pkt.ctx_path])
				: pkt.ctx_path,
		);
	// Token counts no longer appear on the line; the Usage page has the figures.
	elm.textContent = segments.join(' · ');
	const notes = [];
	if (pkt.engine) {
		notes.push(window.t('app.ctx_engine', { model: pkt.model ? ': ' + pkt.model : '' }));
	}
	if (pkt.ctx_path) {
		notes.push(existing ? window.t('app.ctx_hint_full') : window.t('app.ctx_hint_saving'));
	}
	elm.title = notes.join('\n');
	msgNode.appendChild(elm);
}

async function updateTelegramStatus() {
	const elm = document.getElementById('setTgStatus');
	if (!elm) return;
	try {
		const str = await (await fetch('/telegram/status')).json();
		if (!str.enabled)
			elm.innerHTML = ic('circle', { cls: 'ic-fill ic-dim' }) + ' ' + window.t('settings.tag_off');
		else if (!str.token_set)
			elm.innerHTML = ic('triangle-alert', { cls: 'ic-warn' }) + ' ' + window.t('app.tg_no_token');
		else
			elm.innerHTML = str.running
				? ic('circle', { cls: 'ic-fill ic-ok' }) +
					' ' +
					window.t('kanban.st_running') +
					(str.chat_id
						? ' ' + window.t('app.tg_only_chat') + ' ' + str.chat_id
						: ' ' + window.t('app.tg_everyone'))
				: ic('loader') + ' ' + window.t('app.tg_not_running');
		// The "/" command menu failed to set: the bot still runs so everything above
		// stays green, but typing "/" in Telegram shows no command list. Without saying
		// so, nobody could guess why.
		if (str.loi_menu_lenh)
			elm.innerHTML +=
				'<div class="set-note">' +
				ic('triangle-alert', { cls: 'ic-warn' }) +
				' ' +
				escapeHtml(str.loi_menu_lenh) +
				'</div>';
	} catch (err) {
		elm.textContent = '';
	}
}

// == Usage (tokens Naota measures itself, multi-provider): sidebar panel ==
const PROVIDER_NAMES = {
	cli: 'Claude Code',
	codex: 'ChatGPT',
	openrouter: 'OpenRouter',
	openai: 'OpenAI',
	'anthropic-api': 'Anthropic',
	gemini: 'Gemini',
	groq: 'Groq',
	deepseek: 'DeepSeek',
};
function formatTokens(num) {
	num = +num || 0;
	if (num >= 1e6) return (num / 1e6).toFixed(num >= 1e7 ? 0 : 1) + 'M';
	if (num >= 1e3) return (num / 1e3).toFixed(num >= 1e4 ? 0 : 1) + 'k';
	return '' + num;
}
function shortModelName(msg) {
	return (msg || '')
		.split('/')
		.pop()
		.replace(/^(claude-|gpt-)/, '')
		.slice(0, 22);
}
async function updateUsage() {
	const elm = document.getElementById('usagePanel');
	if (!elm) return;
	let obj;
	try {
		obj = await (await fetch('/usage')).json();
	} catch (err) {
		return;
	}
	// No turns yet today -> show the cumulative TOTAL rather than an empty panel.
	let source2 = obj.today,
		scopeLabel = window.t('app.usage_today');
	if (
		(!source2 || !(source2.items || []).length) &&
		obj.all_time &&
		(obj.all_time.items || []).length
	) {
		source2 = obj.all_time;
		scopeLabel = window.t('app.usage_alltime');
	}
	const clipItems = (source2 && source2.items) || [];
	const totals = (source2 && source2.total) || { in: 0, out: 0, cost: 0 };
	const rowEl = (nameMarkup, tokens, extraInfo) =>
		`<div style="display:flex;justify-content:space-between;gap:6px;font-size:11px;padding:1px 0;${extraInfo || ''}"><span style="color:var(--text2);overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${nameMarkup}</span><span style="color:#7aa2ff;white-space:nowrap;font-variant-numeric:tabular-nums">${tokens}</span></div>`;
	let markup;
	if (!clipItems.length) {
		markup = `<div class="mcp-item dim">${window.t('app.usage_none_today')}</div>`;
	} else {
		markup = clipItems
			.map((idx) => {
				const providerLabel = PROVIDER_NAMES[idx.provider] || escapeHtml(idx.provider);
				const costText = idx.cost > 0 ? ` · $${idx.cost.toFixed(idx.cost < 0.01 ? 4 : 2)}` : '';
				const modelMarkup = `${escapeHtml(providerLabel)} <span class="dim">${escapeHtml(shortModelName(idx.model))}</span>`;
				return rowEl(modelMarkup, `${formatTokens(idx.in)}↑ ${formatTokens(idx.out)}↓${costText}`);
			})
			.join('');
		markup += rowEl(
			`<b>${window.t('app.usage_total')} ${scopeLabel}</b>`,
			`<b>${formatTokens(totals.in)}↑ ${formatTokens(totals.out)}↓${totals.cost > 0 ? ' · $' + totals.cost.toFixed(2) : ''}</b>`,
			'border-top:1px solid var(--hairline);margin-top:2px;padding-top:3px',
		);
	}
	markup += await buildSavingRow();
	if (obj.openrouter && obj.openrouter.remaining != null) {
		markup += rowEl(
			window.t('app.or_remaining'),
			`$${(+obj.openrouter.remaining).toFixed(2)}`,
			'margin-top:4px;color:var(--green)',
		);
	}
	elm.innerHTML = markup;
}

// One line under the Usage table saying how much is being saved. Why here: the
// panel answers "how much was spent", but that figure means nothing without
// knowing the current level. Seeing 40k tokens tells you little unless you know
// it would otherwise be 400k, or should be only 4k; pairing them makes it clear
// at a glance. Cached for 60 seconds: updateUsage runs after EVERY chat turn,
// and /runtime/muc must rebuild the real prompt to estimate, so calling it each
// turn would make the cost panel itself costly.
let savingRowCache = { at: 0, html: '' };
async function buildSavingRow() {
	const nowTs = Date.now();
	if (nowTs - savingRowCache.at < 60000) return savingRowCache.html;
	let obj;
	try {
		obj = await (await fetch('/runtime/muc')).json();
	} catch (err) {
		return savingRowCache.html;
	}
	const nameKey =
		((obj.danh_sach || []).find((prog) => prog.id === obj.muc) || {}).nhan ||
		(obj.muc === 'custom' ? window.t('app.saving_custom') : '?');
	const achieved = obj.do_duoc || {};
	const estimate = ((obj.uoc_tinh || {}).muc || {})[obj.muc] || {};
	// Prefer MEASURED figures; use an estimate only when data is insufficient, and
	// label it as an estimate.
	let extraNote;
	if (achieved.du_du_lieu) extraNote = window.t('app.saving_measured', { p: achieved.phan_tram });
	else if (obj.muc === 'off') extraNote = window.t('app.saving_off');
	else if (estimate.phan_tram) extraNote = window.t('app.saving_est', { p: estimate.phan_tram });
	else extraNote = window.t('app.saving_unknown');
	const markup =
		`<div style="display:flex;justify-content:space-between;gap:6px;font-size:11px;padding:3px 0 0;margin-top:3px;border-top:1px solid var(--hairline);cursor:pointer" data-usage-goto="usage" title="${window.t('app.open_usage_page')}">` +
		`<span style="color:var(--text2)">${window.t('app.saving_label')} <b>${escapeHtml(nameKey)}</b></span>` +
		`<span style="color:#7aa2ff;white-space:nowrap">${escapeHtml(extraNote)}</span></div>`;
	savingRowCache = { at: nowTs, html: markup };
	return markup;
}

// Clicking that line jumps straight to the Usage page, no hunting in the rail.
document.addEventListener('click', (ev) => {
	const gotoEl = ev.target && ev.target.closest && ev.target.closest('[data-usage-goto]');
	if (!gotoEl) return;
	try {
		window.Alpine.store('nav').go(gotoEl.dataset.usageGoto);
	} catch (failure) {}
});

// Collapse / expand button for the USAGE box (state remembered in localStorage).
(function wireUsageToggle() {
	const panel = document.getElementById('usageFloat'),
		button = document.getElementById('usageToggle');
	if (!panel || !button) return;
	const applyColor = (color) => {
		panel.classList.toggle('collapsed', color);
		button.textContent = color ? '▸' : '▾';
	};
	applyColor(localStorage.getItem('naota.usageCollapsed') === '1');
	button.onclick = () => {
		const color = !panel.classList.contains('collapsed');
		applyColor(color);
		try {
			localStorage.setItem('naota.usageCollapsed', color ? '1' : '0');
		} catch (err) {}
	};
})();

// == Auth (sign-in) + Settings ==
const authOverlay = document.getElementById('authOverlay');
const settingsOverlay = document.getElementById('settingsOverlay');
let settingsSnapshot = null;

async function setupAuthPanel() {
	try {
		const str = await (await fetch('/auth/status')).json();
		if (str.auth_required && !str.authed) {
			authOverlay.classList.add('open'); // block until signed in
		}
	} catch (err) {}
}

// Call /auth/status with a few retries: the iPhone "Add to Home Screen" app
// cold-starts on every reopen (a brand new network process, unlike a warm Safari
// tab), so the first call often times out or fails before the network is ready.
// Returns null (NOT {}) when every attempt fails, so the caller can tell
// "unknown" apart from "definitely signed out".
async function fetchAuthState(attempts = 3, waitMs2 = 500) {
	for (let idx = 0; idx < attempts; idx++) {
		try {
			const resp2 = await fetch('/auth/status');
			if (resp2.ok) return await resp2.json();
		} catch (err) {}
		if (idx < attempts - 1) await new Promise((response) => setTimeout(response, waitMs2));
	}
	return null;
}

// UNIFIED sign-in gate (replaces runSetupWizard+setupAuthPanel at boot): - signed in (or
// local with no requirement) -> optional onboarding. - public or password set
// but NO account yet -> FORCE the account wizard (password required). - account
// exists but not signed in -> sign-in screen.
let wizardRequired = false;
async function setupAuthGate() {
	const str = await fetchAuthState();
	// null = the server query failed outright (real network loss). Do NOT push the
	// sign-in screen while the session cookie is quite likely still valid and simply
	// unconfirmed. Leave the UI as is; any real API call (chat, files...) will
	// expose an actually expired session.
	if (!str) return;
	if (str.authed) {
		signedInHere = true;
		runSetupWizard();
		return;
	}
	if (str.needs_setup && str.setup_locked) {
		// The owner's password was lost: the server will not create a new account from
		// here, so show the sign-in page with the recovery path rather than a form
		// anyone could fill. One brief line stays visible; the steps to regain access
		// fold into the (i) button (docs/quy-uoc-dev.md, "Chữ giải thích gập vào nút
		// (i)").
		authOverlay.classList.add('open');
		const failure = document.getElementById('authErr');
		if (failure) {
			const escapeText = (str) =>
				String(str).replace(
					/[&<>"']/g,
					(each) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[each],
				);
			failure.innerHTML =
				escapeText(window.t('app.setup_locked')) +
				(window.NaotaInfo
					? ' ' +
						window.NaotaInfo.pair(
							escapeText(window.t('app.setup_locked_how')),
							window.t('info.more'),
						)
					: '');
		}
		return;
	}
	if (str.needs_setup) {
		wizardRequired = !!str.require_login;
		const wizardEl = document.getElementById('setupWizard');
		if (!wizardEl) {
			authOverlay.classList.add('open');
			return;
		}
		if (wizardRequired) {
			// A public server MUST have the admin account. State that beside the fields in
			// normal text, not as "(recommended) ... leave blank" up top plus a red line
			// under the button that looks like an error and only shows after scrolling.
			// Swapping the i18n key rather than just the text keeps the wording right when
			// the language changes.
			const swapText = (elm, attrName, labelKey) => {
				if (!elm) return;
				elm.setAttribute(attrName, labelKey);
				if (attrName === 'data-i18n-ph') elm.placeholder = window.t(labelKey);
				else elm.textContent = window.t(labelKey);
			};
			swapText(wizardEl.querySelector('[data-i18n="wz.s2_rec"]'), 'data-i18n', 'wz.s2_req');
			swapText(
				wizardEl.querySelector('[data-i18n="wz.pass_note"]'),
				'data-i18n',
				'app.wz_mandatory',
			);
			const passEl = document.getElementById('wzPass');
			if (passEl) {
				passEl.required = true;
				swapText(passEl, 'data-i18n-ph', 'wz.pass_ph_req');
			}
			const passAgainEl = document.getElementById('wzPass2');
			if (passAgainEl) passAgainEl.required = true;
		}
		wizardEl.classList.add('open');
	} else {
		authOverlay.classList.add('open');
	}
}
document.getElementById('authSubmit').addEventListener('click', async () => {
	const codeBox = document.getElementById('authCodeWrap');
	const codeInput = document.getElementById('authCode');
	const form = new FormData();
	form.append('username', document.getElementById('authUser').value.trim());
	form.append('password', document.getElementById('authPass').value);
	if (codeInput && codeInput.value.trim()) form.append('code', codeInput.value.trim());
	const rememberBox = document.getElementById('authRemember');
	form.append('remember', rememberBox && !rememberBox.checked ? '0' : '1');
	const failure = document.getElementById('authErr');
	failure.textContent = '';
	try {
		const resp2 = await fetch('/auth/login', { method: 'POST', body: form });
		const obj = await resp2.json();
		if (obj.ok) {
			// The server accepted the password. If the browser dropped the session cookie,
			// reloading would show the same blank form with no error, which looks like "the
			// correct password fails". Verify before reloading.
			const str = await fetchAuthState(2, 300);
			if (str && str.authed === false) {
				failure.textContent = window.t('app.login_cookie_lost');
				return;
			}
			location.reload();
			return;
		}
		// needs_2fa = the password is CORRECT and only the code is missing. Reveal the
		// code field and focus it right away, rather than leaving users to notice a new
		// field appeared below.
		if (obj.needs_2fa && codeBox) {
			codeBox.style.display = '';
			if (codeInput) {
				codeInput.value = '';
				codeInput.focus();
			}
		}
		failure.textContent = obj.error || window.t('app.login_failed');
	} catch (err) {
		failure.textContent = window.t('app.err_net');
	}
});
// "Keep me signed in" checkbox: the device remembers the last choice, so on a
// borrowed device unticked once it stays unticked. Only the checkbox state is
// stored, never a name or password.
(() => {
	const panel = document.getElementById('authRemember');
	if (!panel) return;
	try {
		if (localStorage.getItem('naota.rememberLogin') === '0') panel.checked = false;
	} catch (err) {}
	panel.addEventListener('change', () => {
		try {
			localStorage.setItem('naota.rememberLogin', panel.checked ? '1' : '0');
		} catch (err) {}
	});
})();
// Eye button: shows what was typed (a Hostinger customer could not tell a typo
// from a wrong env password). Focus remains in the field so Enter still submits.
(() => {
	const eyeBtn = document.getElementById('authPassEye'),
		passInput = document.getElementById('authPass');
	if (!eyeBtn || !passInput) return;
	eyeBtn.addEventListener('mousedown', (ev) => ev.preventDefault());
	eyeBtn.addEventListener('click', () => {
		const reveal = passInput.type === 'password';
		passInput.type = reveal ? 'text' : 'password';
		eyeBtn.setAttribute('aria-pressed', reveal ? 'true' : 'false');
	});
})();
// Welcome wizard: a single eye toggle for both password fields, so they can be
// compared side by side.
(() => {
	const pwInputs = ['wzPass', 'wzPass2']
		.map((sessId) => document.getElementById(sessId))
		.filter(Boolean);
	const eyeBtns = Array.from(document.querySelectorAll('#setupWizard .wz-pw-eye'));
	if (!pwInputs.length || !eyeBtns.length) return;
	eyeBtns.forEach((eyeBtn) => {
		eyeBtn.addEventListener('mousedown', (ev) => ev.preventDefault());
		eyeBtn.addEventListener('click', () => {
			const reveal = pwInputs[0].type === 'password';
			pwInputs.forEach((node) => {
				node.type = reveal ? 'text' : 'password';
			});
			eyeBtns.forEach((node) => node.setAttribute('aria-pressed', reveal ? 'true' : 'false'));
		});
	});
	// Typing again removes the "do not match" message so it does not linger after
	// the fix.
	pwInputs.forEach((node) =>
		node.addEventListener('input', () => {
			const failure = document.getElementById('wzErr');
			if (failure && failure.textContent === window.t('app.pw_mismatch')) failure.textContent = '';
		}),
	);
})();
['authPass', 'authCode'].forEach((sessId) => {
	const elm = document.getElementById(sessId);
	if (elm)
		elm.addEventListener('keydown', (ev) => {
			if (ev.key === 'Enter') document.getElementById('authSubmit').click();
		});
});

// ---- Settings ---- The "Claude model (when using CLI)" field loads its list
// from the server instead of three options hard-coded in index.html. Hard-coding
// was a silent trap: a new model line (Fable) was missing, and setting
// `select.value` to an absent option quietly yields "", so opening Settings and
// clicking Save reset the running model to Default with no warning.
async function loadClaudeModels(current) {
	const selection = document.getElementById('setClaudeModel');
	if (!selection) return;
	let idList = [];
	try {
		const obj = await (await fetch('/provider/models?provider=anthropic-cli')).json();
		idList = obj.models || [];
	} catch (err) {}
	if (current && idList.indexOf(current) < 0) idList.unshift(current); // the running model must always be listed
	const titleCase = (sessId) => sessId.charAt(0).toUpperCase() + sessId.slice(1);
	selection.innerHTML =
		'<option value="">' +
		window.t('common.default') +
		'</option>' +
		idList.map((sessId) => `<option value="${sessId}">${titleCase(sessId)}</option>`).join('');
	selection.value = current || '';
}

async function showSettings() {
	settingsOverlay.classList.add('open');
	try {
		const str = await (await fetch('/settings')).json();
		settingsSnapshot = str;
		document.getElementById('setWsName').value = str.workspace_name || '';
		document.getElementById('setEngine').value = (str.model && str.model.engine) || 'cli';
		await loadClaudeModels((str.model && str.model.claude_model) || '');
		fetchOrModels((str.model && str.model.openrouter_model) || '');
		document.getElementById('setKeyHint').textContent =
			str.model && str.model.openrouter_key_set
				? window.t('app.saved_paren', { v: str.model.openrouter_key })
				: window.t('app.none_paren');
		document.getElementById('setTgEnabled').checked = !!(str.telegram && str.telegram.enabled);
		document.getElementById('setTgChat').value = (str.telegram && str.telegram.chat_id) || '';
		document.getElementById('setTgHint').textContent =
			str.telegram && str.telegram.token_set
				? window.t('app.saved_paren', { v: str.telegram.token })
				: window.t('app.none_paren');
		updateTelegramStatus();
		await reloadAuthRow();
	} catch (err) {}
}
// Fill the #quickSet block with account status. Read /auth/status rather than
// settingsSnapshot: the block is also EMBEDDED in the console Settings page
// (console.js renderSettings), which skips showSettings(), so the cache is empty
// there, and an empty cache makes Save think there is no account, call
// /auth/setup by mistake, and get 400 "account already exists". That was the
// Save-does-nothing bug.
async function reloadAuthRow() {
	const snap = document.getElementById('setAuthState');
	if (!snap) return false;
	let item = {};
	try {
		item = await (await fetch('/auth/status')).json();
	} catch (err) {
		return false;
	}
	const ready = !item.needs_setup;
	snap.innerHTML = ready
		? ic('check', { cls: 'ic-ok' }) + ' ' + window.t('app.pw_set')
		: ic('triangle-alert', { cls: 'ic-warn' }) + ' ' + window.t('app.pw_unset');
	const entry = document.getElementById('setAuthUser');
	if (entry && item.username) entry.value = item.username;
	const current = document.getElementById('setAuthCur');
	const currentLabel = document.getElementById('setAuthCurLbl');
	if (current) {
		current.hidden = !ready;
		if (!ready) current.value = '';
	}
	if (currentLabel) currentLabel.hidden = !ready;
	const prog = document.getElementById('setAuthPass');
	if (prog) prog.placeholder = ready ? window.t('app.pw_ph_change') : window.t('app.pw_ph_set');
	// The server will not disable login on a public server, so do not offer the
	// option there.
	const disableBtn = document.getElementById('disableAuthBtn');
	if (disableBtn) disableBtn.hidden = !ready || !!item.require_login;
	return ready;
}
window.__naotaRefreshAuthRow = reloadAuthRow;

// Disable login (security report C2): the server requires the current password,
// plus a code when 2FA is on. Used by both account screens (this settings block
// and console.js renderAccount). Returns {ok, error}; ok=false without an error
// means the user cancelled.
async function turnOffLogin(pwd) {
	if (!pwd) return { ok: false, error: window.t('app.pw_need_cur') };
	if (!confirm(window.t('app.disable_auth_confirm'))) return { ok: false };
	const submitCode = async (errCode) => {
		const form = new FormData();
		form.append('password', pwd);
		if (errCode) form.append('code', errCode);
		return (await fetch('/auth/disable', { method: 'POST', body: form })).json();
	};
	try {
		let resp2 = await submitCode('');
		if (!resp2.ok && resp2.needs_2fa) {
			const errCode = (prompt(window.t('app.disable_auth_code')) || '').trim();
			if (!errCode) return { ok: false };
			resp2 = await submitCode(errCode);
		}
		return resp2.ok ? { ok: true } : { ok: false, error: resp2.error || window.t('app.err_low') };
	} catch (err) {
		return { ok: false, error: window.t('app.err_net_low') };
	}
}
window.__naotaDisableLogin = turnOffLogin;
function postSetting(part, values, button) {
	const form = new FormData();
	form.append('section', part);
	form.append('data', JSON.stringify(values));
	const prevTurn = button.textContent;
	button.disabled = true;
	button.textContent = window.t('settings.saving');
	return fetch('/settings', { method: 'POST', body: form })
		.then((resp2) => resp2.json())
		.then((obj) => {
			button.innerHTML = obj.ok
				? ic('check', { cls: 'ic-ok' }) + ' ' + window.t('proj.instr_saved')
				: ic('triangle-alert', { cls: 'ic-warn' }) +
					' ' +
					escapeHtml(obj.error || window.t('app.err_low'));
			setTimeout(() => {
				button.textContent = prevTurn;
				button.disabled = false;
			}, 1500);
			return obj;
		})
		.catch(() => {
			button.textContent = prevTurn;
			button.disabled = false;
		});
}
if (document.getElementById('settingsBtn')) {
	document.getElementById('settingsBtn').addEventListener('click', showSettings);
	document
		.getElementById('settingsClose')
		.addEventListener('click', () => settingsOverlay.classList.remove('open'));
	settingsOverlay.addEventListener('click', (ev) => {
		if (ev.target === settingsOverlay) settingsOverlay.classList.remove('open');
	});

	document.getElementById('saveGeneral').addEventListener('click', (ev) => {
		postSetting(
			'general',
			{ workspace_name: document.getElementById('setWsName').value.trim() },
			ev.target,
		).then(() => {
			const wsNameEl = document.getElementById('workspaceName');
			if (wsNameEl)
				wsNameEl.textContent = document.getElementById('setWsName').value.trim() || 'NAOTA';
		});
	});
	document.getElementById('saveModel').addEventListener('click', (ev) => {
		const selection = document.getElementById('setOrModelSel');
		const orModelId =
			selection.value === '__custom__'
				? document.getElementById('setOrModel').value.trim()
				: selection.value;
		const obj = {
			engine: document.getElementById('setEngine').value,
			claude_model: document.getElementById('setClaudeModel').value,
			openrouter_model: orModelId,
		};
		const keyName = document.getElementById('setOrKey').value.trim();
		if (keyName) obj.openrouter_key = keyName;
		postSetting('model', obj, ev.target).then(() => {
			document.getElementById('setOrKey').value = '';
			showSettings();
		});
	});
	// OpenRouter model dropdown: picking custom reveals a manual input field.
	document.getElementById('setOrModelSel').addEventListener('change', (ev) => {
		document.getElementById('setOrModel').style.display =
			ev.target.value === '__custom__' ? 'block' : 'none';
	});
	document.getElementById('loadModelsBtn').addEventListener('click', (ev) => {
		ev.preventDefault();
		const current = document.getElementById('setOrModelSel').value;
		fetchOrModels(
			current === '__custom__' ? document.getElementById('setOrModel').value.trim() : current,
			true,
		);
	});
	document.getElementById('saveTelegram').addEventListener('click', (ev) => {
		document.getElementById('setTgEnabled').checked = true; // "Save & enable" always enables
		const obj = { enabled: true, chat_id: document.getElementById('setTgChat').value.trim() };
		const run = document.getElementById('setTgToken').value.trim();
		if (run) obj.token = run;
		postSetting('telegram', obj, ev.target).then(() => {
			document.getElementById('setTgToken').value = '';
			setTimeout(() => {
				showSettings();
				updateTelegramStatus();
			}, 600);
		});
	});
	// Instant on/off toggle (off stops the bot, on starts it again).
	document.getElementById('setTgEnabled').addEventListener('change', async (evt) => {
		const form = new FormData();
		form.append('section', 'telegram');
		form.append('data', JSON.stringify({ enabled: evt.target.checked }));
		try {
			await fetch('/settings', { method: 'POST', body: form });
		} catch (err) {}
		setTimeout(updateTelegramStatus, 600);
	});
	document.getElementById('testTelegram').addEventListener('click', async (ev) => {
		const button = ev.target;
		button.disabled = true;
		const prevTurn = button.textContent;
		button.textContent = window.t('app.sending');
		try {
			const resp2 = await (await fetch('/telegram/test', { method: 'POST' })).json();
			button.innerHTML = resp2.ok
				? resp2.total > 1
					? `${ic('check', { cls: 'ic-ok' })} ${window.t('app.tg_sent_n', { sent: Number(resp2.sent) || 0, total: Number(resp2.total) || 0 })}` +
						(resp2.error ? ' ' + window.t('app.tg_has_err') : '')
					: ic('check', { cls: 'ic-ok' }) + ' ' + window.t('app.tg_sent')
				: ic('triangle-alert', { cls: 'ic-warn' }) +
					' ' +
					escapeHtml(resp2.error || window.t('app.err_low'));
		} catch (err) {
			button.innerHTML =
				ic('triangle-alert', { cls: 'ic-warn' }) + ' ' + window.t('app.err_net_low');
		}
		setTimeout(() => {
			button.textContent = prevTurn;
			button.disabled = false;
		}, 2500);
	});
	document.getElementById('savePassword').addEventListener('click', async (ev) => {
		const userName = document.getElementById('setAuthUser').value.trim();
		const passEl = document.getElementById('setAuthPass').value;
		// The new password is entered twice so a single typo cannot lock the owner out.
		const confirmEl = document.getElementById('setAuthPass2');
		const passAgainEl = confirmEl ? confirmEl.value : passEl;
		const currentEl = document.getElementById('setAuthCur');
		const button = ev.target;
		const prevTurn = button.textContent;
		const report = (passed, note) => {
			button.innerHTML =
				(passed ? ic('check', { cls: 'ic-ok' }) : ic('triangle-alert', { cls: 'ic-warn' })) +
				' ' +
				escapeHtml(note);
			button.disabled = false;
			setTimeout(() => {
				button.textContent = prevTurn;
			}, 3000);
		};
		// Fetch FRESH status at click time. The console Settings page embeds this block
		// without calling showSettings(), so trusting settingsSnapshot takes the wrong
		// branch and Save does nothing.
		let hasPassword = false;
		try {
			hasPassword = !(await (await fetch('/auth/status')).json()).needs_setup;
		} catch (failure) {
			report(false, window.t('app.auth_status_err'));
			return;
		}
		button.disabled = true;
		button.textContent = window.t('settings.saving');
		if (!hasPassword) {
			// First-time password -> /auth/setup (which also issues the cookie).
			if (!passEl || passEl.length < 8) {
				report(false, window.t('app.pw_min8'));
				return;
			}
			if (passEl !== passAgainEl) {
				report(false, window.t('app.pw_mismatch'));
				return;
			}
			const form = new FormData();
			form.append('username', userName || 'admin');
			form.append('password', passEl);
			try {
				const obj = await (await fetch('/auth/setup', { method: 'POST', body: form })).json();
				report(!!obj.ok, obj.ok ? window.t('app.pw_set_ok') : obj.error || window.t('app.err_low'));
				if (obj.ok) {
					document.getElementById('setAuthPass').value = '';
					if (confirmEl) confirmEl.value = '';
					showSettings();
				}
			} catch (failure) {
				report(false, window.t('app.err_net_low'));
			}
			return;
		}
		// Account already exists -> CHANGE it via /auth/password (requires the current
		// password). /auth/setup is the first-time path; calling it here only returns
		// "account already exists, please sign in".
		const current = currentEl ? currentEl.value : '';
		if (!current) {
			report(false, window.t('app.pw_need_cur'));
			return;
		}
		if (passEl && passEl.length < 8) {
			report(false, window.t('app.pw_new_min8'));
			return;
		}
		if (passEl !== passAgainEl) {
			report(false, window.t('app.pw_mismatch'));
			return;
		}
		if (!passEl && !userName) {
			report(false, window.t('app.nothing_changed'));
			return;
		}
		const form = new FormData();
		form.append('current_password', current);
		form.append('username', userName);
		if (passEl) form.append('password', passEl);
		try {
			const obj = await (await fetch('/auth/password', { method: 'POST', body: form })).json();
			report(
				!!obj.ok,
				obj.ok
					? passEl
						? window.t('app.pw_changed')
						: window.t('app.user_changed')
					: obj.error || window.t('app.err_low'),
			);
			if (obj.ok) {
				document.getElementById('setAuthPass').value = '';
				if (confirmEl) confirmEl.value = '';
				if (currentEl) currentEl.value = '';
				reloadAuthRow();
			}
		} catch (failure) {
			report(false, window.t('app.err_net_low'));
		}
	});
	document.getElementById('logoutBtn').addEventListener('click', async () => {
		await fetch('/auth/logout', { method: 'POST' });
		location.reload();
	});
	document.getElementById('disableAuthBtn').addEventListener('click', async (ev) => {
		const currentEl = document.getElementById('setAuthCur');
		const button = ev.target;
		const prevTurn = button.textContent;
		const resp2 = await turnOffLogin(currentEl ? currentEl.value : '');
		if (resp2.ok) {
			location.reload();
			return;
		}
		if (!resp2.error) return;
		button.innerHTML = ic('triangle-alert', { cls: 'ic-warn' }) + ' ' + escapeHtml(resp2.error);
		setTimeout(() => {
			button.textContent = prevTurn;
		}, 4000);
	});
}
// Escape route for a forgotten password (on the sign-in screen).
if (document.getElementById('authForgot')) {
	document.getElementById('authForgot').addEventListener('click', () => {
		const resp2 = document.getElementById('authResetInfo');
		resp2.style.display = resp2.style.display === 'none' ? 'block' : 'none';
	});
}

// ---- OpenRouter: load the model list dynamically ----
let orModelsReady = false;
async function fetchOrModels(storedVal, forced) {
	const selection = document.getElementById('setOrModelSel');
	const modelInput = document.getElementById('setOrModel');
	if (!selection) return;
	if (!orModelsReady || forced) {
		selection.innerHTML = `<option value="__custom__">${window.t('app.or_custom_model')}</option><option disabled>${window.t('models.mp_loading_tag')}</option>`;
		try {
			const obj = await (await fetch('/openrouter/models')).json();
			selection.innerHTML = `<option value="__custom__">${window.t('app.or_custom_model')}</option>`;
			(obj.models || []).forEach((msg) => {
				const opt2 = document.createElement('option');
				opt2.value = msg.id;
				opt2.textContent = msg.id;
				selection.appendChild(opt2);
			});
			orModelsReady = (obj.models || []).length > 0;
		} catch (err) {
			selection.innerHTML = `<option value="__custom__">${window.t('app.or_custom_model')}</option>`;
		}
	}
	// Select the saved model if it is in the list, otherwise use custom.
	if (storedVal && [...selection.options].some((opt2) => opt2.value === storedVal)) {
		selection.value = storedVal;
		modelInput.style.display = 'none';
	} else if (storedVal) {
		selection.value = '__custom__';
		modelInput.value = storedVal;
		modelInput.style.display = 'block';
	} else {
		selection.value = '__custom__';
		modelInput.style.display = 'block';
	}
}

// ---- First-run setup ----
function formFromObject(frame) {
	const fileObj = new FormData();
	Object.entries(frame).forEach(([keyName, val2]) => fileObj.append(keyName, val2));
	return fileObj;
}
async function runSetupWizard() {
	try {
		const str = await (await fetch('/settings')).json();
		// Setup already done, an account exists, or auth is blocking (sign-in screen
		// showing) -> skip the wizard.
		if (str.setup_done || (str.auth && str.auth.has_password) || str.auth_required) return false;
		document.getElementById('wzWsName').value = str.workspace_name || '';
		document.getElementById('setupWizard').classList.add('open');
		return true;
	} catch (err) {
		return false;
	}
}
if (document.getElementById('wzFinish')) {
	document.getElementById('wzFinish').addEventListener('click', async () => {
		const failure = document.getElementById('wzErr');
		failure.textContent = '';
		const chatSocket = document.getElementById('wzWsName').value.trim();
		const userName = document.getElementById('wzUser').value.trim();
		const passEl = document.getElementById('wzPass').value;
		const provider =
			(document.querySelector('input[name="wzprov"]:checked') || {}).value || 'anthropic-cli';
		const button = document.getElementById('wzFinish');
		button.disabled = true;
		button.textContent = window.t('settings.saving');
		// The setup code field is in section 2 while the button and error line are far
		// below. Clicking with it empty showed only a red line at the bottom, not which
		// field was blank, and some users did not even know the field existed. So on
		// error, SCROLL to that exact field.
		const probeEmptyAnswer = (opt2, sentence) => {
			failure.textContent = sentence;
			button.disabled = false;
			button.textContent = window.t('app.wz_start');
			if (opt2) {
				try {
					opt2.scrollIntoView({ block: 'center', behavior: 'smooth' });
					opt2.focus();
				} catch (err) {}
			}
		};
		if (wizardRequired && !passEl) {
			return probeEmptyAnswer(document.getElementById('wzPass'), window.t('app.wz_pw_required'));
		}
		// The password is entered twice and compared before anything is sent, so a typo
		// never becomes the password of a new install. A deliberately blank password
		// (personal machine) requires both fields blank.
		const confirmEl = document.getElementById('wzPass2');
		if (confirmEl && passEl !== confirmEl.value) {
			return probeEmptyAnswer(
				passEl ? confirmEl : document.getElementById('wzPass'),
				window.t('app.pw_mismatch'),
			);
		}
		try {
			if (passEl) {
				const obj = await (
					await fetch('/auth/setup', {
						method: 'POST',
						body: formFromObject({ username: userName || 'admin', password: passEl }),
					})
				).json();
				// The setup code is gone: first run needs only a name and password. Any
				// remaining error concerns the password (too short...), so scroll back to the
				// password field.
				if (!obj.ok) {
					return probeEmptyAnswer(
						document.getElementById('wzPass'),
						obj.error || window.t('app.wz_pw_err'),
					);
				}
			}
			// Timezone: defines "today" for every report and reminder from the first chat
			// onward. Saved after the account so the request is authorised. Not blocking:
			// the account exists by this point, and a rejection (a name missing from the
			// server's tz database, very unlikely given the browser list) keeps the default,
			// which Settings can still change.
			const tzSelect = document.getElementById('wzTz');
			if (tzSelect && tzSelect.value) {
				await fetch('/settings', {
					method: 'POST',
					body: formFromObject({ section: 'locale', data: JSON.stringify({ tz: tzSelect.value }) }),
				});
			}
			await fetch('/settings', {
				method: 'POST',
				body: formFromObject({
					section: 'general',
					data: JSON.stringify({ workspace_name: chatSocket, setup_done: true }),
				}),
			});
			const PROVIDER_DEFAULT_MODEL = {
				'anthropic-cli': 'sonnet',
				'openai-oauth': 'gpt-5.5',
				'openrouter': 'openai/gpt-4o-mini',
			};
			const modelPrefs = {
				main: { provider: provider, model: PROVIDER_DEFAULT_MODEL[provider] || 'sonnet' },
			};
			const orKeyValue = (document.getElementById('wzOrKeyInput') || {}).value;
			if (provider === 'openrouter' && orKeyValue && orKeyValue.trim())
				modelPrefs.openrouter_key = orKeyValue.trim();
			await fetch('/settings', {
				method: 'POST',
				body: formFromObject({ section: 'model', data: JSON.stringify(modelPrefs) }),
			});
			location.reload();
		} catch (err) {
			failure.textContent = window.t('app.err_net');
			button.disabled = false;
			button.textContent = window.t('app.wz_start');
		}
	});
}

// Wizard timezone step. Defaults to the browser's timezone, correct for nearly
// everyone installing on their own computer; on a VPS the server clock is
// usually UTC, which is precisely why the browser is asked instead of the
// server.
(() => {
	const selection = document.getElementById('wzTz');
	if (!selection || !window.NaotaTz) return;
	const nowTs = document.getElementById('wzTzNow');
	function showImmediately() {
		if (nowTs)
			nowTs.textContent = selection.value
				? window.t('tz.now_there').replace('{time}', NaotaTz.nowIn(selection.value))
				: '';
	}
	function fillFields() {
		const rememberBox = selection.value || NaotaTz.detect() || 'Asia/Ho_Chi_Minh';
		selection.innerHTML = NaotaTz.options(rememberBox);
		selection.value = rememberBox;
		showImmediately();
	}
	selection.addEventListener('change', showImmediately);
	// Build the list when the wizard opens, not at every app start. Building it
	// queries the browser for the clock of about 420 timezones (roughly 100 ms on
	// desktop, several times more on a phone), and it used to run at each start and
	// again when the dictionary loaded, for a wizard an installed Naota never shows
	// again.
	const wizardEl = document.getElementById('setupWizard');
	const isShown = () => !!(wizardEl && wizardEl.classList.contains('open'));
	let wasFilled = false;
	function fillWhenShown() {
		if (isShown()) {
			wasFilled = true;
			fillFields();
		}
	}
	fillWhenShown();
	if (wizardEl && typeof MutationObserver === 'function') {
		new MutationObserver(() => {
			if (!wasFilled) fillWhenShown();
		}).observe(wizardEl, { attributes: true, attributeFilter: ['class'] });
	}
	window.addEventListener('naota:i18n', () => {
		if (wasFilled) fillFields();
	});
})();

// Wizard: provider choice (radio cards), showing the OpenRouter key field and
// connection tips.
(() => {
	const providerCards = document.querySelectorAll('#wzProv .wz-card');
	if (!providerCards.length) return;
	const orKeyBox = document.getElementById('wzOrKey');
	const hintEl = document.getElementById('wzProvHint');
	const PROVIDER_HINTS = {
		'anthropic-cli': () =>
			window.t('app.wz_hint_cli_1') +
			'<b>' +
			window.t('page.models.label') +
			'</b>' +
			window.t('app.wz_hint_cli_2'),
		'openai-oauth': () =>
			window.t('app.wz_hint_gpt_1') +
			'<b>' +
			window.t('page.models.label') +
			'</b>' +
			window.t('app.wz_hint_gpt_2'),
		'openrouter': () =>
			window.t('app.wz_hint_or_1') +
			"<a href='https://openrouter.ai/keys' target='_blank' style='color:var(--link-ink)'>openrouter.ai/keys</a>" +
			window.t('app.wz_hint_or_2'),
	};
	function choose(provider) {
		providerCards.forEach((each) => each.classList.toggle('sel', each.dataset.prov === provider));
		const resp2 = document.querySelector('input[name="wzprov"][value="' + provider + '"]');
		if (resp2) resp2.checked = true;
		if (orKeyBox) orKeyBox.style.display = provider === 'openrouter' ? '' : 'none';
		if (hintEl) hintEl.innerHTML = PROVIDER_HINTS[provider] ? PROVIDER_HINTS[provider]() : '';
	}
	providerCards.forEach((each) => each.addEventListener('click', () => choose(each.dataset.prov)));
	choose('anthropic-cli');
	window.addEventListener('naota:i18n', () => {
		const checkedInput = document.querySelector('input[name="wzprov"]:checked');
		choose((checkedInput && checkedInput.value) || 'anthropic-cli');
	});
})();

// == Boot ==
setupAuthGate();
updateUsage();
dialSocket();
startStarfield();
setTimeout(graphIfHome, 4000); // graph starts from NaotaCockpit.firstPage / veManChinh
pumpLevel();
fetchMemoryStats();
loadBrainStats();
probeVault();
// By default, reloading the page (or opening another tab) RETURNS TO THE
// CONVERSATION IN PROGRESS. It briefly always opened an empty chat, but in real
// use every F5 lost the thread and you had to reopen it from History. Press +
// (new conversation) for an empty chat. Restoration reads localStorage so it
// appears instantly, keeping attached images and answer-choice chips, which
// reloading from the server (/sessions) does not provide. activeSid is
// revived too, so a background turn for this session keeps streaming into the
// right panel after reload.
reloadSession();
// The pinned file also survives F5: losing the working file on reload is exactly
// the annoyance the conversation restore above exists to prevent.
restorePinState();
drawChips();

// == "Open as app" (PWA install), on desktop and Android, not only mobile ==
// Chrome/Edge fire beforeinstallprompt once the manifest qualifies (square PNG
// icon with sizes, see manifest.json). Hold the event and show a button in the
// status bar; only a click opens the browser's install dialog. Safari/Firefox
// lack the event so the button stays hidden, and iOS still uses Share -> Add to
// Home Screen.
(() => {
	const button = document.getElementById('installAppBtn');
	if (!button) return;
	let installPrompt = null;
	const isInstalled = () => {
		try {
			return (
				window.matchMedia('(display-mode: standalone)').matches ||
				window.navigator.standalone === true
			); // legacy iOS standalone
		} catch (err) {
			return false;
		}
	};
	window.addEventListener('beforeinstallprompt', (ev) => {
		ev.preventDefault(); // suppress Android mini-infobar, our button decides
		installPrompt = ev;
		if (!isInstalled()) button.hidden = false;
	});
	button.addEventListener('click', async () => {
		if (!installPrompt) return;
		installPrompt.prompt();
		try {
			await installPrompt.userChoice;
		} catch (err) {}
		installPrompt = null;
		button.hidden = true; // if declined, browser re-fires next session, button returns
	});
	window.addEventListener('appinstalled', () => {
		installPrompt = null;
		button.hidden = true;
	});
	// Exposed so install-nudge.js shares this SAME beforeinstallprompt event. The
	// browser fires it only ONCE per session and it can be used only once, so two
	// separate listeners means one loses out; both must go through a single holder.
	window.NaotaInstall = {
		daLaApp: isInstalled,
		coHopCai: () => !!installPrompt,
		async moHopCai() {
			if (!installPrompt) return false;
			installPrompt.prompt();
			let result = null;
			try {
				result = await installPrompt.userChoice;
			} catch (err) {}
			installPrompt = null;
			button.hidden = true;
			return !!(result && result.outcome === 'accepted');
		},
	};
})();
