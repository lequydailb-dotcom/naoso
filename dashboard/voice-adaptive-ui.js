/* voice-adaptive-ui.js: wires the adaptive voice controller into the app (window.NaotaAdaptiveUI).
   The DOM work happens here; every decision stays in the pure controller (voice-adaptive.js).

   The adaptive conversation pace was REMOVED from the interface (spec section 5): the mode is
   always 'off', even on a machine that once stored 'natural' in localStorage. The remaining
   control code only waits for its own PR to be deleted for good. */
((host) => {
	'use strict';

	const DRAFT_STATES = ['DRAFT', 'HOLD', 'READY'];
	const MAX_RESUMABLE = 4000; // characters; a longer saved draft cannot be resumed
	const TICK_MS = 100;
	const WAKE_RE = /^(?:naota|nauta)(?:\s|[,!?]|$)/i;
	const WAKE_PREFIX_RE = /^(?:naota|nauta)(?:\s+ơi)?[\s,!?]*/i;
	const BOX_ID = 'adaptiveDraftControls';

	host.NaotaAdaptiveUI = function (deps) {
		const controller = new host.NaotaVoiceAdaptive.Controller();
		const mode = 'off';
		let carried = ''; // text of a resumed draft that new speech is appended to
		let paintedState = '';
		let warmedUp = false;

		const configured = () => mode !== 'off' && deps.browserMode();
		const enabled = () => configured() && mode === 'natural' && deps.capable();
		const running = () => enabled() && deps.handsFree();
		const draftLive = () => DRAFT_STATES.includes(controller.state);
		const observing = () => mode === 'observe';

		function statusKey(state) {
			if (state === 'SAVED_DRAFT') return 'saved';
			if (state === 'READY') return 'ready';
			if (state === 'HOLD') return 'hold';
			return 'listen';
		}

		function repaint() {
			const state = controller.state;
			if (!running() && state !== 'SAVED_DRAFT') return;
			if (controller.text && state !== 'COMMITTED') deps.draft(controller.text);
			const panel = document.getElementById(BOX_ID);
			if (!panel) return;
			panel.hidden = !controller.text || state === 'COMMITTED';
			panel.querySelector('[data-status]').textContent = host.t('app.adaptive_' + statusKey(state));
			const resumeButton = panel.querySelector('[data-resume]');
			resumeButton.hidden = state !== 'SAVED_DRAFT';
			resumeButton.disabled = controller.text.length >= MAX_RESUMABLE;
			if (paintedState === state) return;
			paintedState = state;
			deps.state(draftLive());
		}

		function commit(action, manual) {
			if (!manual && !deps.accept(action.text)) {
				apply(controller.save('attention_expired', true));
				return;
			}
			carried = '';
			// deps.commit hands the recording to the ear for a second listen before sending;
			// without it the draft text goes out as is.
			if (deps.commit) {
				deps.state(false);
				deps.commit(action.text);
				return;
			}
			deps.cancelCapture();
			deps.state(false);
			deps.send(action.text);
		}

		function discardDraft() {
			deps.stop();
			deps.cancelCapture();
			carried = '';
			controller.reset();
			deps.draft('');
		}

		function apply(steps, manual = false) {
			for (const step of steps) {
				if (observing()) continue;
				if (step.type === 'commit') commit(step, manual);
				else if (step.type === 'cancel') discardDraft();
				else if (step.type === 'save_draft') {
					deps.cancelCapture();
					deps.expireAttention();
					deps.state(false);
				}
			}
			repaint();
		}

		function hear(text) {
			if (!configured()) return false;
			// A saved draft only wakes on the final transcript.
			if (!text || controller.state === 'SAVED_DRAFT') return running();
			const joined = carried ? host.NaotaVoice.ghepDuoiTam(carried, text) : text;
			if (running() && joined !== controller.text) deps.interrupt();
			const learn = !document.hidden && deps.connected() && !deps.speaking();
			apply(controller.update(joined, { learn }));
			return running();
		}

		function save(reason) {
			if (running()) apply(controller.save(reason));
		}

		function hidePanel() {
			const panel = document.getElementById(BOX_ID);
			if (panel) panel.hidden = true;
		}

		function cancel(preserve = true) {
			const unsent = controller.text && controller.state !== 'COMMITTED';
			if (preserve && unsent && deps.preserve) deps.preserve(controller.text);
			warmedUp = false;
			carried = '';
			controller.reset();
			deps.managed(false);
			hidePanel();
		}

		function resumeDraft() {
			if (controller.state !== 'SAVED_DRAFT') return;
			carried = controller.text;
			apply(controller.resume());
			if (controller.state === 'SAVED_DRAFT') return;
			deps.openAttention();
			deps.listen();
		}

		function buildPanel() {
			const panel = document.createElement('div');
			Object.assign(panel, { id: BOX_ID, className: 'adaptive-draft-controls', hidden: true });
			const status = document.createElement('span');
			status.dataset.status = '';
			status.setAttribute('role', 'status');
			panel.appendChild(status);
			const buttons = {
				send: () => apply(controller.submit(), true),
				resume: resumeDraft,
				discard: () => {
					deps.cancelCapture();
					cancel(false);
					deps.draft('');
				},
			};
			for (const [key, onClick] of Object.entries(buttons)) {
				const button = document.createElement('button');
				button.type = 'button';
				button.dataset[key] = '';
				button.className = 'js-btn';
				button.textContent = host.t('app.adaptive_' + key);
				button.onclick = onClick;
				panel.appendChild(button);
			}
			return panel;
		}

		function tick() {
			if (observing() && deps.handsFree() && deps.browserMode()) {
				controller.tick();
				return;
			}
			const on = running();
			deps.managed(on);
			if (!on) {
				warmedUp = false;
				return;
			}
			if (document.hidden) return save('hidden');
			if (!warmedUp) {
				warmedUp = true;
				controller.resetLearning();
			}
			if (draftLive()) {
				deps.keepAttention();
				apply(controller.tick());
			}
			repaint();
		}

		function manual(text) {
			if (observing()) {
				controller.reset();
				return false;
			}
			if (!running()) return false;
			if (controller.state !== 'SAVED_DRAFT') {
				hear(text);
				apply(controller.submit(), true);
				return true;
			}
			const spoken = text.trim();
			if (WAKE_RE.test(spoken)) {
				const rest = spoken.replace(WAKE_PREFIX_RE, '');
				resumeDraft();
				if (rest) hear(rest);
			}
			return true;
		}

		document.getElementById('chatArea').after(buildPanel());
		controller.pace = 'balanced';
		document.addEventListener('visibilitychange', () => {
			if (document.hidden) save('hidden');
		});
		setInterval(tick, TICK_MS);

		return {
			input: hear,
			save,
			cancel,
			resume: resumeDraft,
			running,
			enabled,
			controller,
			blocked: () => running() && controller.state === 'SAVED_DRAFT',
			holding: () => running() && draftLive(),
			manual,
			start: () => {
				deps.managed(running());
				if (running()) repaint();
			},
			canListen: () => !document.hidden,
		};
	};
})(window);
