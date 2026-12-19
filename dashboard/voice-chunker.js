/* voice-chunker.js - groups streamed reply text into natural spoken pieces (Voice V3, appendix A2).

   Pure logic: no DOM, no TTS calls. app.js feeds every streamed fragment in and gets back
   pieces worth speaking, one TTS request each. Sending each tiny stream frame to TTS made the
   voice stutter and often tripped the "slow network" notice; every lane now goes through here.

   Cutting rules, strongest first:
     1. A line break, or the last sentence stop present (. ! ? and CJK stops), ends a piece;
        several short sentences travel together to save requests.
     2. The first piece of a turn is short so sound starts early: from `firstWords` words cut at
        a comma or a linking word, and at `firstMaxWords` cut at the last space regardless.
     3. Later pieces are longer; mid-sentence cuts happen only past `maxChars`.
     4. When nothing new arrives for `staleMs` while the speaker is silent, push out what is
        held (at least `minStaleWords` words) at the best nearby cut. A busy speaker loses
        nothing by waiting, so nothing is pushed then.
   Code fences are never spoken: an open ``` block is held until closed, then dropped. The
   NAOTA_ASK `<!-- ... -->` block always closes an answer, so everything from `<!--` on is dropped. */
(function () {
	'use strict';

	var DEFAULTS = {
		firstWords: 6, // first piece: cut at a comma or linking word once this many words are in
		firstMaxWords: 12, // first piece: cut at a space once this many words are in
		maxChars: 220, // later pieces: cut mid-sentence past this length (server SPEAK_MAX)
		staleMs: 400, // quiet time before a silent speaker gets the held text
		minStaleWords: 5, // ...but only once this many words are held
	};

	// A Latin stop counts only before whitespace or the end ("1.5" and "2.10.3" go on);
	// CJK stops (。！？) take no space after them and end a sentence by themselves.
	var SENTENCE_STOP = /[.!?…]+["'”’)\]]*(?=\s|$)|[。！？]+["'”’」』）)\]]*/g;

	// Linking words: a cut goes just BEFORE them. English "so" and "or" are left out on purpose,
	// they collide with Vietnamese ("so với", "hay").
	var LINK_WORDS = 'và nhưng rồi nên thì mà vì còn hoặc hay để tuy'
		.split(' ')
		.concat(['and', 'but', 'then', 'because', 'while', 'although']);

	var FENCE = '```';
	var MAX_PIECES_PER_PASS = 50;

	function asText(value) {
		return value == null ? '' : String(value);
	}

	function countWords(s) {
		var tokens = String(s || '')
			.trim()
			.match(/\S+/g);
		return tokens ? tokens.length : 0;
	}

	function hasWord(s) {
		return /[\p{L}\p{N}]/u.test(String(s || ''));
	}

	// Best cut in the first `limit` characters of `s`: right after , ; : followed by a space,
	// or right before a linking word. -1 when there is none.
	function lastNiceCut(s, limit) {
		var head = s.slice(0, limit);
		var cut = -1;
		var hit;
		var punct = /[,;:]\s/g;
		for (hit = punct.exec(head); hit; hit = punct.exec(head)) {
			if (hit.index + 1 > cut) cut = hit.index + 1;
		}
		var spaced = /\s(\S+)/g;
		for (hit = spaced.exec(head); hit; hit = spaced.exec(head)) {
			if (hit.index === 0) continue;
			var bare = hit[1].toLowerCase().replace(/[^\p{L}\p{N}]/gu, '');
			if (LINK_WORDS.indexOf(bare) !== -1 && hit.index > cut) cut = hit.index;
		}
		return cut;
	}

	// The first `n` words of `text` with their inner spacing and punctuation kept (V3 shows the
	// bubble text in step with speech). n <= 0 gives "", n beyond the word count gives everything.
	function takeWords(text, n) {
		var source = asText(text);
		if (n <= 0) return '';
		var wordRe = /\S+/g;
		var seen = 0;
		var stop = 0;
		var hit;
		while (seen < n && (hit = wordRe.exec(source))) {
			seen += 1;
			stop = hit.index + hit[0].length;
		}
		return source.slice(0, stop);
	}

	function lastSpace(s, limit) {
		return s.lastIndexOf(' ', Math.min(limit, s.length) - 1);
	}

	// End offset of the last sentence stop that begins before `limit`, or -1.
	function lastSentenceEnd(s, limit) {
		var end = -1;
		var hit;
		SENTENCE_STOP.lastIndex = 0;
		while ((hit = SENTENCE_STOP.exec(s)) && hit.index < limit) end = hit.index + hit[0].length;
		return end;
	}

	function Chunker(opts) {
		var merged = {};
		Object.keys(DEFAULTS).forEach(function (name) {
			merged[name] = DEFAULTS[name];
		});
		var given = opts || {};
		for (var name in given) {
			if (given[name] != null) merged[name] = given[name];
		}
		this.opts = merged;
		this.reset();
	}

	Chunker.prototype.reset = function () {
		this.held = '';
		this.first = true; // no piece handed out yet in this turn
		this.lastInputAt = 0; // ms timestamp of the newest fragment
		this.muted = false; // `<!--` seen: ignore the rest of the turn
	};

	Chunker.prototype.pending = function () {
		return this.held;
	};

	Chunker.prototype.hasPending = function () {
		return hasWord(this.held);
	};

	// A new stream fragment. Returns the pieces ready to speak now (often none).
	Chunker.prototype.push = function (delta, now) {
		if (this.muted) return [];
		var fragment = asText(delta);
		if (!fragment) return [];
		this.held += fragment;
		this.lastInputAt = now || Date.now();
		var askAt = this.held.indexOf('<!--');
		if (askAt !== -1) {
			this.held = this.held.slice(0, askAt);
			this.muted = true;
		}
		return this._collect(false);
	};

	// End of turn: hand out the tail, then start the next turn fresh (short first piece again).
	Chunker.prototype.flush = function () {
		var pieces = this._collect(true);
		this.reset();
		return pieces;
	};

	// Clock tick: a silent speaker gets the held text once it has gone quiet for staleMs.
	Chunker.prototype.tick = function (now, speakerIdle) {
		if (!speakerIdle || !hasWord(this.held)) return [];
		if ((now || Date.now()) - this.lastInputAt < this.opts.staleMs) return [];
		if (this._insideFence() || countWords(this.held) < this.opts.minStaleWords) return [];
		var size = this.held.length;
		var cut = lastNiceCut(this.held, size);
		if (cut < 0) cut = lastSpace(this.held, size);
		if (cut <= 0) return [];
		var piece = this.held.slice(0, cut);
		this.held = this.held.slice(cut);
		this.lastInputAt = now || Date.now();
		if (!hasWord(piece)) return [];
		this.first = false;
		return [piece];
	};

	Chunker.prototype._insideFence = function () {
		var marks = this.held.split(FENCE).length - 1;
		return marks % 2 === 1;
	};

	// Move the first `size` characters out of the buffer; keep them only if they hold a word.
	Chunker.prototype._take = function (pieces, size) {
		var piece = this.held.slice(0, size);
		this.held = this.held.slice(size);
		if (!hasWord(piece)) return;
		pieces.push(piece);
		this.first = false;
	};

	// Where the opening piece may end, or 0 when it should keep waiting.
	Chunker.prototype._openingCut = function () {
		var text = this.held;
		var words = countWords(text);
		if (words >= this.opts.firstWords) {
			var nice = lastNiceCut(text, text.length);
			if (nice > 0 && countWords(text.slice(0, nice)) >= 2) return nice;
		}
		if (words >= this.opts.firstMaxWords) {
			var space = lastSpace(text, text.length);
			if (space > 0) return space + 1;
		}
		return 0;
	};

	// Where an over-long later piece may end, or 0 when it can wait.
	Chunker.prototype._longCut = function () {
		var cap = this.opts.maxChars;
		if (this.held.length < cap) return 0;
		var cut = lastNiceCut(this.held, cap);
		if (cut <= 20) cut = lastSpace(this.held, cap) + 1;
		return cut > 20 ? cut : 0;
	};

	Chunker.prototype._collect = function (final) {
		var pieces = [];
		for (var pass = 0; pass < MAX_PIECES_PER_PASS && this.held; pass += 1) {
			var fenceAt = this.held.indexOf(FENCE);
			// A fence at the head: wait for it to close, then discard the whole block.
			// Text before a fence is spoken first; the fence is a hard boundary.
			if (fenceAt !== -1 && !this.held.slice(0, fenceAt).trim()) {
				var closeAt = this.held.indexOf(FENCE, fenceAt + FENCE.length);
				if (closeAt === -1) {
					if (final) this.held = '';
					break;
				}
				var after = closeAt + FENCE.length;
				if (this.held.charAt(after) === '\n') after += 1;
				this.held = this.held.slice(after);
				continue;
			}
			var boundary = fenceAt === -1 ? this.held.length : fenceAt;
			var lineEnd = this.held.indexOf('\n');
			if (lineEnd !== -1 && lineEnd < boundary) {
				this._take(pieces, lineEnd + 1);
				continue;
			}
			var sentenceEnd = lastSentenceEnd(this.held, boundary);
			if (sentenceEnd > 0) {
				this._take(pieces, sentenceEnd);
				continue;
			}
			if (fenceAt !== -1) {
				this._take(pieces, fenceAt);
				continue;
			}
			if (final) {
				this._take(pieces, this.held.length);
				break;
			}
			var cut = this.first ? this._openingCut() : this._longCut();
			if (!cut) break;
			this._take(pieces, cut);
		}
		return pieces;
	};

	// A finished text split into whole sentences, each keeping its stop and the spaces after it.
	// voice.js uses this for TTS, with the same sentence rule as the streaming path.
	function splitSentences(text) {
		var source = asText(text);
		var parts = [];
		var from = 0;
		var hit;
		SENTENCE_STOP.lastIndex = 0;
		while ((hit = SENTENCE_STOP.exec(source))) {
			var to = hit.index + hit[0].length;
			while (to < source.length && /\s/.test(source.charAt(to))) to += 1;
			parts.push(source.slice(from, to));
			from = to;
			SENTENCE_STOP.lastIndex = to;
		}
		if (from < source.length) parts.push(source.slice(from));
		return parts.filter(function (part) {
			return part !== '';
		});
	}

	var api = {
		Chunker: Chunker,
		DEFAULTS: DEFAULTS,
		countWords: countWords,
		lastNiceCut: lastNiceCut,
		takeWords: takeWords,
		splitSentences: splitSentences,
	};
	if (typeof window !== 'undefined') window.NaotaVoiceChunker = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
