/* incoming-call.js: Naota phones you at a set time (window.NaotaIncomingCall).

   The idea comes from OpenMausBot's calendar calls: a reminder made with the "call" option rings the
   open dashboard like an incoming phone call. The server tags the pushed message's NAOTA_VIEC block
   with "call": "1" (server/reminders.py). Answering starts the normal voice call (the mic button, so
   Live when it is set up and the basic voice path otherwise), whose first line asks Naota to read the
   reminder or report aloud and then keep talking. Declining, or 45 seconds without an answer, leaves
   the message in the chat as usual.

   With no Naota tab open nothing rings: Telegram still gets the text (plus the voice note when "read
   it aloud" is on). The ringtone is a short synthesized double beep, so no audio file ships.

   `parse` and `script` are pure (tested under node); `show` draws the card. */
(() => {
	'use strict';

	const TASK_BLOCK_RE = /<!--\s*NAOTA_VIEC:\s*(\{[\s\S]*?\})\s*-->/;
	const HIDDEN_BLOCK_RE = /<!--[\s\S]*?-->/g;
	const VOICE_LINK_RE = /\[[^\]]*\]\([^)]*\.(?:mp3|ogg|wav|m4a)\)/gi;
	const RING_MS = 45000;
	const TEXT_MAX = 1500;
	const TITLE_MAX = 160;
	const RING_EVERY_MS = 2500;
	const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	// Translate `key`, then fill any {name} placeholders the translator left from `vars`.
	function say(translate, key, vars) {
		const text = typeof translate === 'function' ? translate(key, vars) : key;
		if (!vars) return text;
		return String(text).replace(/\{(\w+)\}/g, (whole, name) =>
			Object.prototype.hasOwnProperty.call(vars, name) ? String(vars[name]) : whole,
		);
	}

	const escapeHtml = (value) =>
		String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);

	function readTask(raw) {
		const found = TASK_BLOCK_RE.exec(String(raw || ''));
		if (!found) return null;
		try {
			return JSON.parse(found[1]);
		} catch (err) {
			return null;
		}
	}

	// {title, text} for a reminder push marked as a call, otherwise null. `text` is what Naota will
	// read: hidden blocks and the voice-note link stripped, length capped.
	function parse(raw) {
		const task = readTask(raw);
		const ringable = task && task.kind === 'reminder' && task.call && task.status !== 'failed';
		if (!ringable) return null;
		let text = String(raw)
			.replace(HIDDEN_BLOCK_RE, '')
			.replace(VOICE_LINK_RE, '')
			.replace(/\n{3,}/g, '\n\n')
			.trim();
		if (text.length > TEXT_MAX) text = text.slice(0, TEXT_MAX - 1) + '…';
		return { title: String(task.title || '').slice(0, TITLE_MAX), text };
	}

	// The call's opening line: what Naota is asked to read out.
	const script = (c, t) =>
		say(t, 'call.in_script', { title: c.title || say(t, 'call.in_title_none'), text: c.text });

	let audio = null;
	let ringLoop = null;

	function tone(at) {
		const osc = audio.createOscillator();
		const gain = audio.createGain();
		const start = audio.currentTime + at;
		osc.frequency.value = 440;
		osc.connect(gain);
		gain.connect(audio.destination);
		gain.gain.setValueAtTime(0.0001, start);
		gain.gain.exponentialRampToValueAtTime(0.2, start + 0.03);
		gain.gain.exponentialRampToValueAtTime(0.0001, start + 0.35);
		osc.start(start);
		osc.stop(start + 0.4);
	}

	function ring() {
		try {
			const Ctor = window.AudioContext || window.webkitAudioContext;
			if (Ctor) {
				audio = audio || new Ctor();
				if (audio.state === 'suspended' && audio.resume) audio.resume();
				tone(0);
				tone(0.45);
			}
		} catch (err) {
			// Autoplay was blocked: the card still shows.
		}
		try {
			if (navigator.vibrate) navigator.vibrate([300, 150, 300]);
		} catch (err) {
			// No vibration on this device.
		}
	}

	function stopRinging() {
		clearInterval(ringLoop);
		ringLoop = null;
	}

	const CARD_STYLE = [
		'position:fixed;left:50%;top:16px;transform:translateX(-50%);z-index:9999;width:min(92vw,380px);',
		'padding:16px;border-radius:14px;background:var(--panel,#1e1e24);color:var(--text,#fff);font-size:16px;',
		'box-shadow:0 10px 30px rgba(0,0,0,.35);border:1px solid var(--hairline,#444)',
	].join('');
	const BUTTON_STYLE = 'flex:1;min-height:44px;font-size:16px;border-radius:10px;border:0;';

	function cardHtml(translate, title) {
		const button = (cls, colour, key) =>
			`<button type="button" class="${cls}" style="${BUTTON_STYLE}background:${colour};color:#fff">` +
			escapeHtml(say(translate, key)) +
			'</button>';
		const label = escapeHtml(say(translate, 'call.in_label'));
		const heading = escapeHtml(title || say(translate, 'call.in_title_none'));
		return (
			`<div style="font-size:14px;color:var(--text3,#aaa)">${label}</div>` +
			`<div style="font-size:18px;font-weight:600;margin:4px 0 14px">${heading}</div>` +
			'<div style="display:flex;gap:10px">' +
			button('nt-in-no', 'var(--red,#d33)', 'call.in_decline') +
			button('nt-in-yes', 'var(--green,#2a8)', 'call.in_answer') +
			'</div>'
		);
	}

	let active = null;

	// Draws the incoming-call card. opts: {title, t, onAnswer, onDecline, onMissed, timeoutMs}. One
	// call at a time: a new one replaces one still ringing. Returns {close}.
	function show(options) {
		const opts = options || {};
		if (active) active.close();
		const card = document.createElement('div');
		card.className = 'nt-incoming';
		card.setAttribute('role', 'alertdialog');
		card.style.cssText = CARD_STYLE;
		card.innerHTML = cardHtml(opts.t, opts.title);
		document.body.appendChild(card);

		let closed = false;
		let missTimer = 0;
		const close = () => {
			if (closed) return;
			closed = true;
			stopRinging();
			clearTimeout(missTimer);
			if (card.parentNode) card.parentNode.removeChild(card);
			if (active && active.box === card) active = null;
		};
		// Close the card, then run the caller's handler named `hook`, if it gave one.
		const closeThen = (hook) => () => {
			close();
			if (opts[hook]) opts[hook]();
		};
		card.querySelector('.nt-in-yes').onclick = closeThen('onAnswer');
		card.querySelector('.nt-in-no').onclick = closeThen('onDecline');
		missTimer = setTimeout(closeThen('onMissed'), opts.timeoutMs || RING_MS);
		ring();
		ringLoop = setInterval(ring, RING_EVERY_MS);
		active = { box: card, close };
		return active;
	}

	const API = { parse, script, show, RING_MS };
	if (typeof window !== 'undefined') window.NaotaIncomingCall = API;
	if (typeof module !== 'undefined' && module.exports) module.exports = API;
})();
