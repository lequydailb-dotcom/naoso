/* call-bar.js: the CALL BAR sitting right above the chat box (voice-call-spec section 4).

   Pressing the mic calls Naota. This bar shows where the call stands (listening, Naota speaking,
   working, waiting for its name, reconnecting), counts the time and carries two buttons: mute the
   mic (Naota can still talk) and hang up. Both sides' words still arrive as ordinary chat bubbles,
   so tables, files and job results show in full; the bar is only the controls.

   The bar is listed in CHAT_NODE_IDS (console.js), so it travels with the chat box to the Chat
   page. It never reads state on its own: app.js works out the real state (turn director,
   attention gate, Live session) and calls setState, the same rule as the orb, which only draws
   through capNhatOrb(). */
((host) => {
	'use strict';

	// Call state -> i18n key of its label.
	const STATE_KEYS = {
		connecting: 'call.connecting',
		listening: 'call.listening',
		speaking: 'call.speaking',
		working: 'call.working_plain',
		waiting_wake: 'call.waiting_wake',
		reconnecting: 'call.reconnecting',
		muted: 'call.muted',
	};
	const TICK_MS = 1000;

	const twoDigits = (value) => String(value).padStart(2, '0');

	// Elapsed seconds as m:ss, or h:mm:ss past an hour.
	function clock(seconds) {
		const total = Math.max(0, Math.floor(seconds));
		const hours = Math.floor(total / 3600);
		const minutes = Math.floor((total % 3600) / 60);
		const head = hours ? hours + ':' + twoDigits(minutes) : twoDigits(minutes);
		return head + ':' + twoDigits(total % 60);
	}

	function create(options) {
		const opts = options || {};
		const box = opts.el;
		const doc = opts.document || host.document;
		const translate = opts.t || ((key) => key);
		const now = opts.now || Date.now;
		const startTicking = opts.setInterval || host.setInterval;
		const stopTicking = opts.clearInterval || host.clearInterval;

		const call = {
			state: 'connecting',
			detail: '',
			engine: '',
			muted: false,
			startedAt: 0,
			ticker: null,
		};

		const make = (tag, className) => {
			const node = doc.createElement(tag);
			node.className = className;
			return node;
		};
		const dot = make('span', 'call-dot');
		const engineLabel = make('span', 'call-engine');
		const stateLabel = make('span', 'call-state');
		const timeLabel = make('span', 'call-clock');
		const muteButton = make('button', 'call-btn call-mute');
		const hangupButton = make('button', 'call-btn call-hangup');
		muteButton.type = 'button';
		hangupButton.type = 'button';
		muteButton.onclick = () => {
			if (opts.onMute) opts.onMute(!call.muted);
		};
		hangupButton.onclick = () => {
			if (opts.onHangup) opts.onHangup();
		};
		if (box) {
			box.innerHTML = '';
			for (const part of [dot, engineLabel, stateLabel, timeLabel, muteButton, hangupButton]) {
				box.appendChild(part);
			}
			box.setAttribute('role', 'status');
		}

		const visibleState = () => (call.muted ? 'muted' : call.state);

		function stateText(shown) {
			if (shown === 'working' && call.detail)
				return translate('call.working', { tool: call.detail });
			return translate(STATE_KEYS[shown] || STATE_KEYS.listening);
		}

		function render() {
			if (!box) return;
			const shown = visibleState();
			box.dataset.state = shown;
			engineLabel.textContent = call.engine;
			engineLabel.hidden = !call.engine;
			stateLabel.textContent = stateText(shown);
			timeLabel.textContent = call.startedAt ? clock((now() - call.startedAt) / 1000) : '';
			muteButton.textContent = translate(call.muted ? 'call.unmute' : 'call.mute');
			muteButton.setAttribute('aria-pressed', String(call.muted));
			hangupButton.textContent = translate('call.hangup');
		}

		function stopClock() {
			if (call.ticker) stopTicking(call.ticker);
		}

		return {
			show(label) {
				Object.assign(call, {
					engine: label || '',
					state: 'connecting',
					detail: '',
					muted: false,
					startedAt: now(),
				});
				if (box) box.hidden = false;
				stopClock();
				call.ticker = startTicking(render, TICK_MS);
				render();
			},
			hide() {
				stopClock();
				Object.assign(call, { ticker: null, startedAt: 0, muted: false });
				if (box) box.hidden = true;
			},
			setState(next, info) {
				call.state = STATE_KEYS[next] ? next : 'listening';
				call.detail = info || '';
				render();
			},
			setEngine(label) {
				call.engine = label || '';
				render();
			},
			setMuted(value) {
				call.muted = !!value;
				render();
			},
			isVisible: () => !!box && !box.hidden,
			state: visibleState,
			clock,
		};
	}

	const api = { create, clock };
	if (typeof module === 'object' && module.exports) module.exports = api;
	else host.NaotaCallBar = api;
})(typeof window !== 'undefined' ? window : globalThis);
