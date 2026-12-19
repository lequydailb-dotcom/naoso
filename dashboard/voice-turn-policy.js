/* voice-turn-policy.js: decides locally, and always the same way, what kind of utterance a
   voice turn is and how long to wait before treating it as finished. It never edits the
   transcript itself. */
((root) => {
	'use strict';

	const inNode = typeof module === 'object' && module.exports;
	const turn = inNode ? require('./voice-turn.js') : root.NaotaVoiceTurn;

	const THANKS_ONLY = /^(vâng )?anh hiểu rồi$|^(được rồi )?cảm ơn$|^vâng cảm ơn$/;
	const THINKING_PAUSE = /^(?:khoan|đợi chút) (?:để )?(?:anh|em|tôi|mình) nghĩ(?: đã| nhé)?$/;
	const WAKE_CALL = /^(naota|nauta)( ơi)?$/;
	const TRAILING_OFF =
		/^(em|anh|ý là|có phải là|anh muốn em|để anh)$|(?:muốn|nhờ|bảo) (?:anh|em|bạn)$/;
	const COMMAND = /^(?:naota(?: ơi)? )?(?:mở|đóng|chuyển|bật|tắt|tìm|đọc|xem|kiểm tra) .+/;

	// Ordered checks; the first that matches names the group.
	function classify(text) {
		const said = turn.normalize(text);
		if (THANKS_ONLY.test(said)) return 'normal';
		if (turn.isStopPhrase(text)) return 'stop';
		if (turn.isWaitPhrase(text) || THINKING_PAUSE.test(said)) return 'wait';
		if (WAKE_CALL.test(said)) return 'wake';
		if (turn.looksUnfinished(text) || TRAILING_OFF.test(said)) return 'unfinished';
		return COMMAND.test(said) ? 'command' : 'normal';
	}

	// Silence to wait per group, in ms: [default, lowest, highest].
	const bounds = {
		command: [900, 800, 1400],
		normal: [1200, 1000, 2200],
		unfinished: [2800, 2200, 4000],
		wake: [2200, 2200, 2200],
	};
	const PACE_SHIFT = { fast: -200, patient: 400 };
	const RECENT = 20;
	const MIN_SAMPLES = 5;
	const MARGIN_MS = 250;

	// Wait time for `group`: learned from the user's recent pauses (their 75th percentile plus
	// a margin) once there are enough of them, never under the default, then nudged by pace
	// and kept within the group's limits.
	function target(group, samples, pace) {
		const [standard, lowest, highest] = bounds[group] || bounds.normal;
		const recent = samples.slice(-RECENT).sort((x, y) => x - y);
		const learned =
			recent.length < MIN_SAMPLES
				? standard
				: recent[Math.ceil(recent.length * 0.75) - 1] + MARGIN_MS;
		const shift = Object.hasOwn(PACE_SHIFT, pace) ? PACE_SHIFT[pace] : 0;
		const wanted = Math.max(standard, learned) + shift;
		return Math.min(highest, Math.max(lowest, wanted));
	}

	const api = { classify, target, bounds };
	if (inNode) module.exports = api;
	else root.NaotaVoiceTurnPolicy = api;
})(typeof window !== 'undefined' ? window : globalThis);
