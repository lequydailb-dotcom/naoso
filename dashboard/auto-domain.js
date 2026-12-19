/* auto-domain.js: opened by IP, hop to this VPS's own https link.

   The install should hand the customer a link that just works, like a Hostinger catalog app
   opening on <app>.srv<id>.hstgr.cloud. A pasted compose file cannot learn the VPS name while
   installing, so hPanel's Open button lands on http://<ip>:7777. From there this script asks
   /domain/auto, and the server only returns the https link once that link already answers as
   THIS Naota with a valid certificate (routes/domain.py), so the hop never ends on a dead or
   foreign page. It acts only on a bare IP over http, never on localhost or a real domain.
   Adding ?stay=1 keeps the visitor on the IP for the rest of the tab session. */
(() => {
	'use strict';

	const STAY_KEY = 'naota.stayIp';
	const SAFE_TARGET = /^https:\/\/[a-z0-9.-]+$/i;

	// sessionStorage throws in some private modes; treat that as "no preference".
	function remembered() {
		try {
			return Boolean(sessionStorage.getItem(STAY_KEY));
		} catch (e) {
			return false;
		}
	}

	function remember() {
		try {
			sessionStorage.setItem(STAY_KEY, '1');
		} catch (e) {}
	}

	function onBareIp() {
		const host = location.hostname || '';
		const literal = /^\d{1,3}(\.\d{1,3}){3}$/.test(host) || host.includes(':');
		return literal && location.protocol === 'http:' && host !== '127.0.0.1';
	}

	function hop(answer) {
		const target = answer && answer.url;
		if (typeof target !== 'string' || !SAFE_TARGET.test(target)) return;
		location.replace(target + location.pathname + location.search + location.hash);
	}

	try {
		if (!onBareIp()) return;
		if (/[?&]stay=1(&|$)/.test(location.search)) {
			remember();
			return;
		}
		if (remembered()) return;
		fetch('/domain/auto', { cache: 'no-store' })
			.then((response) => (response.ok ? response.json() : null))
			.then(hop)
			// Any failure simply leaves the visitor on the IP.
			.catch(() => {});
	} catch (e) {}
})();
