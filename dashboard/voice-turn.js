/* voice-turn.js: the turn director of a voice conversation (Voice V1, voice-call-spec appendix A1).

   Pure logic. It never touches the DOM, speech recognition or audio. voice.js and app.js feed it
   events and get back an ARRAY of actions to carry out themselves, so every rule about who is
   talking, whether a sentence is finished, whether Naota may be cut off and whether to send lives
   in one place and can be tested under node.

   Behaviour in short:
     - two endpoint delays: a sentence that looks unfinished waits long (maxDelay), the rest short;
     - a barge-in needs 500 ms of voice; Naota PAUSES first and only cancels once real words
       arrive; 2 seconds without words means a false barge-in (cough, outside noise), so resume;
     - an empty turn is never committed;
     - background messages are read aloud only while the user is not talking.
   End-of-turn detection for Vietnamese is rule based (phrases and conjunctions), no model.

   The state is DERIVED from flags (ws, error, interrupted, userSpeaking, waiting, speaking,
   processing, mic) by one priority list in _recompute(), instead of hand-written transitions
   between every pair of states. */
(function () {
	'use strict';

	const DEFAULTS = {
		minDelay: 800, // silence (ms) before sending a sentence that looks complete
		maxDelay: 2200, // silence (ms) when the sentence looks UNFINISHED (conjunction, comma)
		bargeMinTicks: 5, // consecutive 100 ms voice ticks that count as a barge-in (500 ms)
		falseInterruptMs: 2000, // after pausing, no words within this long means play on
		waitTimeoutMs: 90000, // "hold on" followed by 90 s of silence ends the wait
		slowMs: 2500, // a TTS chunk slower than this marks the network as slow
		fillerMs: 2500, // no audible words after this long of processing: say a progress line (V3)
		fillerToolMs: 1200, // while a tool runs, say it sooner: the turn is surely long
	};

	// Phrase lists, already normalised (lower case, no punctuation). Each chunk is a run of
	// phrases joined by "|", which keeps these data lists compact.
	const phraseList = (...chunks) => chunks.join('|').split('|');

	const WAIT_PHRASES = phraseList(
		'khoan|khoan da|khoan đã|đợi|đợi chút|đợi đã|đợi mình|đợi anh|đợi em|đợi tôi|đợi tí|đợi xíu',
		'từ từ|chờ chút|chờ tí|chờ xíu|chờ mình|chờ anh|chờ em|để mình nghĩ|để anh nghĩ|để em nghĩ',
		'để tôi nghĩ|chưa xong|chưa nói xong',
		'wait|hold on|hang on|one sec|one second|give me a second|give me a sec|let me think',
		'just a moment|just a sec|not yet',
	);
	const STOP_PHRASES = phraseList(
		'thôi|dừng|dừng lại|im|im đi|đủ rồi|ngừng|thôi đủ rồi|thôi khỏi|dừng đi',
		'stop|enough|never mind|nevermind|cancel|shut up|stop it',
	);
	// Trailing particles and forms of address that add no meaning: "khoan đã nhé", "đợi chút nào".
	const FILLER_TAILS = phraseList(
		'nhé|nha|nhá|đã|đi|chút|xíu|tí|nào|ạ|với|please|naota|ơi|nghen|nhen|hen|đây|cái',
	);
	// Wake words that may open a sentence. Order matters: the first match is stripped.
	const OPENERS = phraseList('naota ơi|ê naota|này naota|naota|ơi|ê|này|hey naota|hey|ok naota');

	// A sentence ending in one of these words probably continues. The last chunk is the hum of
	// someone THINKING ("ừm", "ờ", "kiểu", "cái"): a pause to think, not the end (V3, smart
	// endpointing). "à" is left out because "vậy à" is a finished question.
	const OPEN_ENDINGS = phraseList(
		'và|nhưng|thì|là|với|rồi|để|mà|hoặc|hay|nếu|vì|còn|cho|của|về|như|khi|lúc|nên|bằng|từ',
		'đến|tới|tại|bởi|trong|ngoài|trên|dưới|sau|trước|cùng|hãy|rằng|là',
		'the|and|but|then|so|with|to|a|an|of|or|if|because|that|when|for|in|on|at|is|are|was',
		'were|which|who|how|what|where',
		'ừm|ờ|ơ|kiểu|cái|um|uh|hmm|like',
	);

	// Every word used by a phrase list, plus the particles. Lets a stammered or repeated command
	// ("từ từ đợi đợi đợi chút") still count, provided at least one whole phrase is in it.
	function wordSetOf(phrases) {
		const words = new Set(FILLER_TAILS);
		phrases.forEach((phrase) => phrase.split(' ').forEach((word) => words.add(word)));
		return words;
	}
	const WAIT_WORDS = wordSetOf(WAIT_PHRASES);
	const STOP_WORDS = wordSetOf(STOP_PHRASES);

	const asText = (value) => String(value == null ? '' : value);

	function normalize(text) {
		// Punctuation becomes a space; Vietnamese letters with marks stay as they are.
		return asText(text)
			.toLowerCase()
			.replace(/[.,!?;:"'()\[\]{}…\-]+/g, ' ')
			.replace(/\s+/g, ' ')
			.trim();
	}

	function dropOpeners(sentence) {
		let rest = sentence;
		for (let pass = 0; pass < 3; pass++) {
			const opener = OPENERS.find((word) => rest === word || rest.startsWith(word + ' '));
			if (opener === undefined) break;
			if (rest === opener) return '';
			rest = rest.slice(opener.length + 1);
		}
		return rest;
	}

	function dropTails(sentence) {
		const words = sentence.split(' ');
		while (words.length > 1 && FILLER_TAILS.includes(words[words.length - 1])) words.pop();
		return words.join(' ');
	}

	function coreOf(text) {
		return dropTails(dropOpeners(normalize(text)));
	}

	// The core is made only of the list's words and contains one of its phrases whole.
	function matchesLoosely(core, phrases, words) {
		const parts = core.split(' ');
		if (!parts.every((word) => words.has(word))) return false;
		const padded = ` ${core} `;
		return phrases.some((phrase) => padded.includes(` ${phrase} `));
	}

	function isCommand(text, phrases, words) {
		const core = coreOf(text);
		if (!core) return false;
		return phrases.includes(core) || matchesLoosely(core, phrases, words);
	}

	const isWaitPhrase = (text) => isCommand(text, WAIT_PHRASES, WAIT_WORDS);
	const isStopPhrase = (text) => isCommand(text, STOP_PHRASES, STOP_WORDS);

	function looksUnfinished(text) {
		const trimmed = asText(text).trim();
		if (trimmed === '') return false;
		if (/[,;:]$/.test(trimmed)) return true;
		const lastWord = normalize(trimmed).split(' ').pop();
		return Boolean(lastWord) && OPEN_ENDINGS.includes(lastWord);
	}

	const hasWord = (text) => /[\p{L}\p{N}]/u.test(asText(text));

	// Flags checked from the top: the first one that is set names the state.
	const STATE_ORDER = [
		['error', 'error'],
		['interrupted', 'interrupted'],
		['userSpeaking', 'user_speaking'],
		['waiting', 'waiting_for_user'],
		['speaking', 'speaking'],
		['processing', 'processing'],
		['mic', 'listening'],
	];

	class VoiceTurn {
		constructor(opts) {
			const overrides = opts || {};
			this.opts = Object.assign({}, DEFAULTS);
			for (const key in overrides) {
				if (overrides[key] != null) this.opts[key] = overrides[key];
			}
			Object.assign(this, {
				state: 'idle',
				ws: true,
				mic: false,
				userSpeaking: false,
				waiting: false,
				processing: false,
				speaking: false,
				interrupted: false,
				tool: '',
				error: '',
				background: 0,
				slow: false,
				deferred: [],
				interruptedAt: '', // what Naota had read when cut off; rides on the next message
				history: [],
				turnAt: 0, // ms timestamp when the current turn began processing (V3 filler)
				spoke: false, // has real answer text reached the speaker this turn
				fillerDone: false, // the progress line is said at most ONCE per turn
			});
		}

		_deriveState() {
			if (!this.ws) return 'reconnecting';
			const hit = STATE_ORDER.find(([flag]) => this[flag]);
			return hit ? hit[1] : 'idle';
		}

		_recompute() {
			const prev = this.state;
			const next = this._deriveState();
			this.state = next;
			if (next !== prev) this.history.push(next);
			const actions = [{ type: 'state', state: next, prev, tool: this.tool }];
			if (this.deferred.length > 0 && this.canSpeakNow()) {
				actions.push({ type: 'flush_deferred', texts: this.takeDeferred() });
			}
			return actions;
		}

		// Set some flags, then report the new state after any actions that lead it.
		_apply(patch, leading) {
			Object.assign(this, patch);
			return (leading || []).concat(this._recompute());
		}

		canSpeakNow() {
			return ['idle', 'listening'].includes(this.state);
		}

		delayFor(text) {
			// Calling the name alone usually opens a command, so wait one long beat instead of
			// sending a bare "Naota"; if nothing follows, Naota still answers the call.
			const calledByName = /^(naota|nauta)( ơi)?$/.test(normalize(text));
			if (calledByName || looksUnfinished(text)) return this.opts.maxDelay;
			return this.opts.minDelay;
		}

		micOn() {
			return this._apply({ mic: true, error: '' });
		}

		micOff() {
			return this._apply({ mic: false, userSpeaking: false, waiting: false, interrupted: false });
		}

		// Interim words from recognition. While paused on a suspected barge-in, they are the proof.
		interim(text) {
			if (this.interrupted) return this.bargeText(text);
			if (!hasWord(text)) return [];
			return this._apply({ userSpeaking: true, waiting: false }, [
				{ type: 'arm_endpoint', ms: this.delayFor(text) },
			]);
		}

		// The silence timer fired (or recognition ended) with everything heard so far.
		endpoint(text) {
			const heard = asText(text).trim();
			// Never commit an empty turn.
			if (!hasWord(heard)) return this._apply({ userSpeaking: false });

			if (isWaitPhrase(heard)) {
				const lead = [{ type: 'hold' }];
				if (this.speaking) lead.push({ type: 'stop_tts' });
				return this._apply({ userSpeaking: false, waiting: true, speaking: false }, lead);
			}

			if (isStopPhrase(heard)) {
				// "thôi" / "dừng lại" only SILENCES Naota: the running turn still writes its answer
				// into the chat. During a call a turn stops only when the mic button is pressed.
				const silenced = { userSpeaking: false, speaking: false, waiting: false };
				return this._apply(silenced, [{ type: 'stop_tts' }]);
			}

			const commit = { type: 'commit', text: heard, interruptedAt: this.interruptedAt };
			const busy = { userSpeaking: false, waiting: false, processing: true, tool: '' };
			return this._apply(Object.assign(busy, { interruptedAt: '' }), [commit]);
		}

		turnStart(now) {
			return this._apply({
				processing: true,
				tool: '',
				turnAt: now || Date.now(),
				spoke: false,
				fillerDone: false,
			});
		}

		turnDone() {
			return this._apply({ processing: false, tool: '', turnAt: 0 });
		}

		// Real answer text has just been spoken: no progress line is needed any more.
		noteSpoke() {
			this.spoke = true;
		}

		// Progress line (V3, "talk about progress while results trickle in"): the turn has been
		// processing a while and the speaker is still silent, so say something short like "let me
		// look", once per turn. Sooner while a tool runs. This only decides WHEN; app.js picks the
		// words.
		fillerCheck(now) {
			if (!this.processing || !this.turnAt || this.spoke || this.fillerDone) return [];
			const patience = this.tool ? this.opts.fillerToolMs : this.opts.fillerMs;
			const elapsed = (now || Date.now()) - this.turnAt;
			const due = elapsed >= patience;
			this.fillerDone = due;
			return due ? [{ type: 'speak_filler' }] : [];
		}

		toolCall(name) {
			return this._apply({ processing: true, tool: String(name || '') });
		}

		ttsStart() {
			return this._apply({ speaking: true, interrupted: false });
		}

		ttsEnd() {
			return this._apply({ speaking: false, interrupted: false });
		}

		// The RMS watcher heard 500 ms of voice while Naota was reading.
		bargeStart() {
			if (this.interrupted || !this.speaking) return [];
			return this._apply({ interrupted: true }, [{ type: 'pause_tts' }, { type: 'listen' }]);
		}

		// Shared by both kinds of real barge-in: silence Naota for good and mark the user as talking.
		_takeFloor(spokenPrefix) {
			Object.assign(this, { interrupted: false, speaking: false, userSpeaking: true });
			if (spokenPrefix) this.interruptedAt = String(spokenPrefix);
		}

		// Real words during the pause: a REAL barge-in. Stop for good and remember what was read.
		bargeText(text, spokenPrefix) {
			if (!this.interrupted || !hasWord(text)) return [];
			this._takeFloor(spokenPrefix);
			const actions = [
				{ type: 'stop_tts', interrupted: true },
				{ type: 'arm_endpoint', ms: this.delayFor(text) },
			];
			return actions.concat(this._recompute());
		}

		// voice.js already DUCKED the audio and is sure a person is talking (an echo fades with the
		// volume, a voice does not): stop for good and listen, skipping the 2 s wait for words.
		// That wait is the only other way to tell a person from an echo, but recognition only opens
		// AFTER the pause, so a short "thôi" never got through and the answer kept playing.
		bargeConfirmed(spokenPrefix) {
			if (!this.speaking) return [];
			this._takeFloor(spokenPrefix);
			// Cutting in only SILENCES Naota; the running turn goes on. It used to stop the turn
			// too, and one spoken word then read "Turn stopped" while the model kept being cut
			// off. Now the turn finishes its answer in the chat (stop_tts marks the rest unread)
			// and the user's new sentence waits in app.js until the turn is done.
			const actions = [{ type: 'stop_tts', interrupted: true }, { type: 'listen' }];
			return actions.concat(this._recompute());
		}

		// No words within 2 s: a FALSE barge-in. Play on and close recognition.
		bargeTimeout() {
			if (!this.interrupted) return [];
			return this._apply({ interrupted: false }, [
				{ type: 'resume_tts' },
				{ type: 'abort_listen' },
			]);
		}

		setInterruptedAt(text) {
			this.interruptedAt = String(text || '');
		}

		wsDown() {
			return this._apply({ ws: false });
		}

		wsUp() {
			return this._apply({ ws: true });
		}

		waitTimeout() {
			if (!this.waiting) return [];
			return this._apply({ waiting: false });
		}

		errorMic(code) {
			return this._apply({ error: String(code || 'error'), mic: false, userSpeaking: false });
		}

		clearError() {
			return this._apply({ error: '' });
		}

		setBackground(n) {
			return this._apply({ background: Math.max(0, parseInt(n, 10) || 0) });
		}

		setSlow(v) {
			return this._apply({ slow: Boolean(v) });
		}

		// Background (pushed) messages wait here until the user is not talking.
		defer(text) {
			if (!text) return;
			this.deferred.push(String(text));
		}

		takeDeferred() {
			return this.deferred.splice(0);
		}
	}

	const api = {
		VoiceTurn,
		DEFAULTS,
		normalize,
		coreOf,
		isWaitPhrase,
		isStopPhrase,
		looksUnfinished,
	};
	if (typeof window !== 'undefined') window.NaotaVoiceTurn = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
