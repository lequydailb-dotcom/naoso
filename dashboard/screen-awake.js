/* screen-awake.js - keeps the screen on while the user is in a voice call with Naota.

   On an iPhone home-screen app, the screen turning itself off mid-call means Naota stops
   hearing and answering: the phone browser suspends the page and cuts the mic once it locks.
   The fix is a Screen Wake Lock held for the whole call. Browsers drop that lock by themselves
   whenever the page is hidden (another app, the power button), so when the page comes back and
   the call is still going we ask for it again. Devices without the API are left alone, with no
   prompt of any kind, and the call works exactly as it did before. */
(function (scope) {
	'use strict';

	function create(options) {
		const settings = options || {};
		const browser = settings.navigator || scope.navigator;
		const page = settings.document || scope.document;
		const state = { wanted: false, sentinel: null, inflight: null };

		const supported = () => Boolean(browser && browser.wakeLock && browser.wakeLock.request);

		const pageHidden = () =>
			Boolean(page && page.visibilityState && page.visibilityState !== 'visible');

		// Drop a sentinel quietly; some browsers throw when it is already gone.
		function letGo(sentinel) {
			try {
				sentinel.release();
			} catch (ignored) {
				/* already released */
			}
		}

		function adopt(sentinel) {
			state.inflight = null;
			if (!state.wanted) {
				// The call ended while the lock was still being granted.
				letGo(sentinel);
				return false;
			}
			state.sentinel = sentinel;
			try {
				sentinel.addEventListener('release', () => {
					if (state.sentinel === sentinel) state.sentinel = null;
				});
			} catch (ignored) {
				/* no release event on this browser */
			}
			return true;
		}

		function acquire() {
			const busy = !state.wanted || state.sentinel || state.inflight || !supported();
			if (busy) return state.inflight || Promise.resolve(Boolean(state.sentinel));
			if (pageHidden()) return Promise.resolve(false);
			// The request must start synchronously inside hold() (still within the mic tap),
			// because some browsers only grant it during a user gesture.
			let asked;
			try {
				asked = browser.wakeLock.request('screen');
			} catch (refused) {
				return Promise.resolve(false);
			}
			state.inflight = Promise.resolve(asked).then(adopt, () => {
				state.inflight = null;
				return false;
			});
			return state.inflight;
		}

		function hold() {
			state.wanted = true;
			return acquire();
		}

		function release() {
			state.wanted = false;
			const held = state.sentinel;
			state.sentinel = null;
			if (held) letGo(held);
		}

		if (page && page.addEventListener) {
			page.addEventListener('visibilitychange', () => {
				if (state.wanted && page.visibilityState === 'visible') acquire();
			});
		}

		return {
			hold,
			release,
			active: () => Boolean(state.sentinel),
			supported,
		};
	}

	const exported = { create };
	if (typeof module === 'object' && module.exports) module.exports = exported;
	else scope.NaotaScreenAwake = create();
})(typeof window !== 'undefined' ? window : globalThis);
