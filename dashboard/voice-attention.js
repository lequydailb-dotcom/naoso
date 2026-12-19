// Rào chú ý miễn phí của trình duyệt. Nó không nhận ra ai đang nói và không lọc tạp âm.
//
// Không có công tắc "Tập trung", cũng không có luật phải gọi tên. Rào chỉ bật ở đường Live (app.js
// đặt enabled theo đường gọi): im lặng IDLE_MS thì ngắt nhà cung cấp cho đỡ tốn hạn mức, rồi CÂU NÓI
// THẬT đầu tiên (wakes) thì nối lại. Đường Cơ bản không có gì để ngắt nên nghe suốt cuộc gọi. Không
// dùng Groq: trình duyệt hay chép "Naota" thành "Nau ta", và việc bắt gọi tên chính là khâu từng làm
// cuộc gọi không nối lại được.
((root) => {
	'use strict';

	const GREETING = String.raw`(?:(?:hey|hi|hello|ê|này|alo|chào)\s+)?`;
	const WORD_END = String.raw`(?=$|[\s,.!?:;])`;
	const wake = new RegExp(`^${GREETING}(?:naota|nauta|naôta)${WORD_END}`, 'iu');
	// Câu mở đầu GẦN GIỐNG tên mà Web Speech hay chép lệch ("Nau ta ơi", "Nota"). Cái này KHÔNG mở
	// rào: nó chỉ cho đưa âm thanh sang tai nghe lại, rồi rào xét lần nữa trên chữ của tai.
	const nearWake = new RegExp(
		`^${GREETING}(?:nau\\s+ta|nota|nô\\s*ta|na\\s+ô\\s*ta|nao\\s+ta)${WORD_END}`,
		'iu',
	);
	const IDLE_MS = 30000; // 20 giây thì hơi ít
	const WAKE_MIN_WORDS = 2; // "ừ" hay tiếng ho không đủ; "mở lịch" là đủ

	const clean = (text) => String(text || '').trim();
	const calledByName = (text) => wake.test(clean(text));

	class Attention {
		constructor({ now = Date.now, idleMs = IDLE_MS, candidateMs = 120000 } = {}) {
			this.now = now;
			this.idleMs = idleMs;
			this.candidateMs = candidateMs;
			this.enabled = true;
			this.stop();
		}

		keepUntil() {
			this.until = this.now() + this.idleMs;
		}

		start() {
			this.running = true;
			this.keepUntil();
			this.candidateUntil = 0;
		}

		stop() {
			this.running = false;
			this.until = 0;
			this.candidateUntil = 0;
		}

		waiting() {
			if (!this.running || !this.enabled) return false;
			return this.now() >= Math.max(this.until, this.candidateUntil);
		}

		keepActive() {
			if (this.running && !this.waiting()) this.keepUntil();
		}

		preview(text) {
			if (!clean(text)) {
				this.candidateUntil = 0;
				return false;
			}
			if (!this.running) return false;
			// Đang chờ thì chữ tạm phải có tên gọi, và tên đó còn phải có lại trong chữ CHỐT mới mở rào.
			if (this.waiting()) return calledByName(text);
			// Chỉ chốt mốc lúc bắt đầu, không theo từng chữ tạm: bộ nhận giọng bị kẹt không giữ được mãi.
			if (!this.candidateUntil) this.candidateUntil = this.now() + this.candidateMs;
			return true;
		}

		wakeCandidate(text) {
			return this.running && nearWake.test(clean(text));
		}

		// Có phải câu nói THẬT để nối lại phiên Live đã ngắt vì im lâu: gọi tên, hay ít nhất WAKE_MIN_WORDS chữ.
		wakes(text) {
			const said = clean(text);
			if (wake.test(said)) return true;
			const words = said.match(/\p{L}+/gu) || [];
			return words.length >= WAKE_MIN_WORDS;
		}

		accept(text) {
			const heard = Boolean(clean(text));
			const ok = this.running && heard && (!this.waiting() || calledByName(text));
			this.candidateUntil = 0;
			if (ok) this.keepUntil();
			return ok;
		}
	}

	// Dự phòng khi máy không có bộ nhận giọng của trình duyệt (hay bị chặn): đo âm lượng mic, tiếng to
	// hơn nền đủ lâu nghĩa là có người nói. Nền chỉ học từ mẫu YÊN và có trần: lấy mẫu đầu (lúc đang
	// nói) làm nền thì bộ đo tê liệt, đúng cái bẫy đã gặp ở bộ rình ngắt lời.
	class SpeechLevel {
		constructor({ now = Date.now, minRms = 0.02, ratio = 3, holdMs = 350, floorCap = 0.03 } = {}) {
			Object.assign(this, { now, minRms, ratio, holdMs, floorCap });
			this.floor = 0.004;
			this.since = 0;
		}

		feed(rms) {
			const moment = this.now();
			const threshold = Math.max(this.minRms, this.floor * this.ratio);
			if (rms > threshold) {
				if (!this.since) this.since = moment;
				return moment - this.since >= this.holdMs;
			}
			const learned = this.floor * 0.95 + rms * 0.05;
			this.floor = Math.min(this.floorCap, learned);
			this.since = 0;
			return false;
		}
	}

	const api = { Attention, SpeechLevel, IDLE_MS };
	if (typeof module === 'object' && module.exports) module.exports = api;
	else root.NaotaVoiceAttention = api;
})(typeof window !== 'undefined' ? window : globalThis);
