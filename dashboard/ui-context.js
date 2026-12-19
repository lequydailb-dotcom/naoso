/* ui-context.js: the [NGỮ CẢNH GIAO DIỆN: ...] block the dashboard puts before a question
   (Voice V1, spec section 5).

   Naota has to know what the user is LOOKING AT so that "this", "this part" or "scroll down"
   make sense without a follow-up question. Three things travel: the open page (except chat and
   home, which say nothing), the highlighted text (cut to 600 characters), and the sentence
   Naota was reading when it got interrupted (so it does not start over). With nothing to say
   the result is an EMPTY string, so no tokens go to an empty block.

   The block is stripped from the shown bubble (app.js chuNguoiGo) and from the chat title
   (sessions.py), the same way as the open-file block. Pure code, testable under node. */
(() => {
	'use strict';

	const PREFIX = '[NGỮ CẢNH GIAO DIỆN:';
	const MAX_SEL = 600;
	const MAX_INTERRUPTED = 240;
	const SILENT_PAGES = new Set(['chat', 'home']);

	const asText = (value) => String(value ?? '');

	// Collapse whitespace and cut to `limit` characters, ending with an ellipsis when cut.
	function shorten(value, limit) {
		const flat = asText(value).replace(/\s+/g, ' ').trim();
		return flat.length <= limit ? flat : `${flat.slice(0, limit - 1)}…`;
	}

	// Brackets and line breaks inside user data would break the block's edges: blank them out.
	const neutralize = (value) =>
		asText(value)
			.replace(/[[\]]/g, ' ')
			.replace(/[\r\n]+/g, ' ');

	function build(ctx) {
		const input = ctx || {};
		const fields = [];
		const page = asText(input.page || '').trim();
		if (page && !SILENT_PAGES.has(page)) fields.push(`trang=${neutralize(page)}`);
		const quoted = [
			['chọn', shorten(input.selection, MAX_SEL)],
			['ngắt_lời', shorten(input.interruptedAt, MAX_INTERRUPTED)],
		];
		for (const [name, text] of quoted) {
			if (text) fields.push(`${name}="${neutralize(text)}"`);
		}
		// Speaking by voice (mic on, the answer will be READ aloud): the model should answer like
		// someone talking, short and without layout (V3). channel_context.py explains this key.
		if (input.voice) fields.push('kênh=giọng');
		return fields.length ? `${PREFIX} ${fields.join('; ')}]` : '';
	}

	const api = { build, PREFIX, MAX_SEL };
	if (typeof window !== 'undefined') window.NaotaUiContext = api;
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
