/* voice-lang.js - the "Auto by language" Edge voice of the basic call path. A pure module.

   The voice follows the language of the TEXT being read, recognised by its script: Vietnamese diacritics, kana,
   Han, Hangul, Thai, Cyrillic, otherwise Latin. Whisper's language is no use here: recognition is pinned to the UI
   language (vi-VN or en-US) so Whisper never mistranslates a short Vietnamese sentence, and so its "language" field
   only ever repeats that hint. Besides, the speaker has to pronounce the reply, not the question.

   Against flapping: a chunk of fewer than 3 words never changes the voice ("OK.", "Dạ."), and a new language has to
   hold for 2 chunks in a row unless the chunk is long (6 words or more). */
(function () {
	'use strict';

	// language -> Edge voice. Latin text that is not Vietnamese goes to Emma, a multilingual voice that also reads
	// French, Spanish and German properly.
	var VOICES = {
		vi: 'vi-VN-HoaiMyNeural',
		en: 'en-US-EmmaMultilingualNeural',
		ja: 'ja-JP-NanamiNeural',
		zh: 'zh-CN-XiaoxiaoNeural',
		ko: 'ko-KR-SunHiNeural',
		th: 'th-TH-PremwadeeNeural',
		ru: 'ru-RU-SvetlanaNeural',
	};
	var MIN_WORDS = 3;
	var STRONG_WORDS = 6;
	var VI_SHARE = 0.06;

	// letters no Latin-script language but Vietnamese uses (đ, ư, ơ and the stacked tone marks)
	var VI_ONLY = /[đĐưƯơƠăĂ]|[ạảấầẩẫậắằẳẵặẹẻẽếềểễệỉĩịọỏốồổỗộớờởỡợụủũứừửữựỳỵỷỹ]/i;
	// marks Vietnamese has in common with French or Spanish ("Chào anh, em là Naota." carries only à); dense
	// enough, and with no letter those languages have and Vietnamese lacks, they still point to Vietnamese
	var VI_SHARED = /[àáâãèéêìíòóôõùúý]/gi;
	var NOT_VI = /[çœëïÿñßüöä¿¡]/i;
	var LATIN_LETTER = /[A-Za-z\u00c0-\u024f\u1e00-\u1eff]/g;
	// script -> language, checked in this order; kana appears only in Japanese, so it goes before Han
	var SCRIPTS = [
		[/[぀-ヿ]/g, 'ja'],
		[/[가-힯]/g, 'ko'],
		[/[฀-๿]/g, 'th'],
		[/[㐀-鿿]/g, 'zh'],
	];

	function count(re, text) {
		var found = text.match(re);
		return found ? found.length : 0;
	}

	// An estimate of spoken words: Latin words, plus CJK and Thai characters counted two to a word.
	function words(text) {
		var plain = String(text || '');
		var dense = count(/[぀-ヿ㐀-鿿가-힯฀-๿]/g, plain);
		var latin = count(/[A-Za-zÀ-ɏḀ-ỿЀ-ӿ]+/g, plain);
		return latin + Math.ceil(dense / 2);
	}

	function looksVietnamese(text) {
		if (VI_ONLY.test(text)) return true;
		var letters = count(LATIN_LETTER, text);
		return !!letters && !NOT_VI.test(text) && count(VI_SHARED, text) / letters >= VI_SHARE;
	}

	function detect(text) {
		var plain = String(text || '');
		for (var i = 0; i < SCRIPTS.length; i++) {
			if (count(SCRIPTS[i][0], plain)) return SCRIPTS[i][1];
		}
		if (count(/[Ѐ-ӿ]/g, plain) > count(/[A-Za-z]/g, plain)) return 'ru';
		if (looksVietnamese(plain)) return 'vi';
		return count(LATIN_LETTER, plain) ? 'en' : '';
	}

	// The language of a WHOLE message, for read aloud (owner): an answer written in English is read in English, one
	// written in Vietnamese keeps the Vietnamese way of saying English words. The server applies the same rule
	// (phien_am.is_english_text). Words missing from the list also stand alone in Vietnamese: "to", "in", "do",
	// "so", "no", "an", "a", "me", "he".
	var ENGLISH_MARKERS = {};
	[
		'the is are was were been will would can could should does did have has had not',
		'of for with from and but if than then that this these those there here',
		"you your yours we our they their them it's its i'm i've i'll don't doesn't can't",
		'what when where why how who which please just also very about into over',
	]
		.join(' ')
		.split(' ')
		.forEach(function (word) {
			ENGLISH_MARKERS[word] = 1;
		});

	function messageLang(text) {
		var plain = String(text || '');
		var tokens = plain.match(/[A-Za-z\u00c0-\u024f\u1e00-\u1eff]+(?:['\u2019][A-Za-z]+)*/g) || [];
		var accented = 0;
		var markers = 0;
		tokens.forEach(function (token) {
			if (/[^\x00-\x7f]/.test(token)) accented++;
			if (ENGLISH_MARKERS[token.toLowerCase().replace('\u2019', "'")]) markers++;
		});
		if (markers >= 2 && markers >= accented) return 'en';
		return accented && detect(plain) === 'vi' ? 'vi' : '';
	}

	// The `en` value read aloud sends to /tts: "1" for an English message, "0" for Vietnamese, "" when unsure.
	var FLAGS = { en: '1', vi: '0' };
	function englishFlag(text) {
		return FLAGS[messageLang(text)] || '';
	}

	function voiceFor(lang, fallback) {
		return VOICES[lang] || fallback || VOICES.en;
	}

	// One tracker per NaotaVoice. `start` is the language used until something is detected.
	function Tracker(start) {
		this.lang = VOICES[start] ? start : 'vi';
		this.candidate = '';
		// the same chunk is asked for twice in a row (preload, then play): work it out once
		this._lastKey = null;
		this._lastVoice = '';
	}

	Tracker.prototype.reset = function (start) {
		if (VOICES[start]) this.lang = start;
		this.candidate = '';
		this._lastKey = null;
	};

	Tracker.prototype.pick = function (text) {
		var key = String(text || '');
		if (key === this._lastKey) return this._lastVoice;
		var heard = detect(key);
		var size = words(key);
		if (heard === this.lang) {
			this.candidate = '';
		} else if (heard && size >= MIN_WORDS) {
			if (size >= STRONG_WORDS || this.candidate === heard) {
				this.lang = heard;
				this.candidate = '';
			} else {
				this.candidate = heard;
			}
		}
		this._lastKey = key;
		this._lastVoice = voiceFor(this.lang);
		return this._lastVoice;
	};

	var api = {
		VOICES: VOICES,
		detect: detect,
		messageLang: messageLang,
		englishFlag: englishFlag,
		words: words,
		voiceFor: voiceFor,
		Tracker: Tracker,
	};
	if (typeof window !== 'undefined') window.NaotaVoiceLang = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
