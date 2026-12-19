// NAOTA light / dark tone, picked by hand or switched by the clock.
// The choice lives per device in localStorage "naota.theme": "light", "dark" or "auto".
// A device that never chose gets light (the 1.0.0 default); any stored value wins over that.
// "auto" uses the window in "naota.theme.schedule" ("06:00-18:00"): light from the first time
// up to the second, dark otherwise. The window may wrap past midnight.
// Light sets data-theme="light" on <html>; dark removes the attribute, so the :root defaults
// stay dark even before this script loads. The pre-paint snippet at the top of index.html
// repeats the same rule to avoid a flash; change both together.
// The retired "dim" value reads as dark and is rewritten once at start-up.
// Canvas layers cannot read CSS variables, so they listen for "naota-theme-change".
(function () {
	var STORE_MODE = 'naota.theme';
	var STORE_WINDOW = 'naota.theme.schedule';
	var FALLBACK_WINDOW = { light: '06:00', dark: '18:00' };
	var html = document.documentElement;

	function load(key) {
		try {
			return localStorage.getItem(key) || '';
		} catch (err) {
			return '';
		}
	}

	function save(key, value) {
		try {
			localStorage.setItem(key, value);
		} catch (err) {
			/* private mode or quota: the choice just does not persist */
		}
	}

	// "HH:MM" to minutes after midnight, or -1 when the text is not a valid time.
	function minutesOf(text) {
		var hit = /^(\d{1,2}):(\d{2})$/.exec(String(text || '').trim());
		if (!hit) return -1;
		var hours = Number(hit[1]);
		var mins = Number(hit[2]);
		return hours <= 23 && mins <= 59 ? hours * 60 + mins : -1;
	}

	function twoDigits(n) {
		return n < 10 ? '0' + n : String(n);
	}

	function clockText(total) {
		return twoDigits(Math.floor(total / 60)) + ':' + twoDigits(total % 60);
	}

	// "auto" only when the user picked it; old "dim" counts as dark; anything else is light.
	function mode() {
		var stored = load(STORE_MODE);
		switch (stored) {
			case 'auto':
				return 'auto';
			case 'dark':
			case 'dim':
				return 'dark';
			default:
				return 'light';
		}
	}

	function schedule() {
		var ends = load(STORE_WINDOW).split('-');
		var start = minutesOf(ends[0]);
		var stop = minutesOf(ends[1]);
		if (start >= 0 && stop >= 0) return { light: clockText(start), dark: clockText(stop) };
		return { light: FALLBACK_WINDOW.light, dark: FALLBACK_WINDOW.dark };
	}

	// Equal times leave no light span at all, so the whole day is dark.
	function lightAt(date, win) {
		var start = minutesOf(win.light);
		var stop = minutesOf(win.dark);
		if (start === stop) return false;
		var current = date.getHours() * 60 + date.getMinutes();
		if (start < stop) return current >= start && current < stop;
		return current >= start || current < stop; // overnight window
	}

	function shouldBeLight() {
		var current = mode();
		return current === 'auto' ? lightAt(new Date(), schedule()) : current === 'light';
	}

	function isLight() {
		return html.getAttribute('data-theme') === 'light';
	}

	// Mobile browser bar colour, matching the header background (--bg2) of each tone.
	function updateThemeColor(light) {
		var tag = document.querySelector('meta[name="theme-color"]');
		if (!tag) {
			tag = document.createElement('meta');
			tag.setAttribute('name', 'theme-color');
			document.head.appendChild(tag);
		}
		tag.setAttribute('content', light ? '#ffffff' : '#161a21');
	}

	// English stand-ins used until the i18n dictionary has loaded (this file runs very early).
	var EARLY_LABELS = {
		'top.theme_auto_light': 'Auto by time, light now - click to pick dark by hand',
		'top.theme_auto_dark': 'Auto by time, dark now - click to pick light by hand',
		'top.theme_light': 'Light theme is on - click to switch to dark',
		'top.theme_dark': 'Dark theme is on - click to switch to light',
	};

	function labelKey(light) {
		var tone = light ? 'light' : 'dark';
		return mode() === 'auto' ? 'top.theme_auto_' + tone : 'top.theme_' + tone;
	}

	function updateToggle(light) {
		var button = document.getElementById('themeToggle');
		if (!button) return;
		button.setAttribute('aria-pressed', String(!!light));
		var key = labelKey(light);
		var label = window.t ? window.t(key) : key;
		if (label === key) label = EARLY_LABELS[key];
		button.title = label;
		button.setAttribute('aria-label', button.title);
	}
	// Re-label once the dictionary arrives.
	window.addEventListener('naota:i18n', function () {
		updateToggle(isLight());
	});

	function announce(light) {
		try {
			window.dispatchEvent(
				new CustomEvent('naota-theme-change', { detail: { light: light, mode: mode() } }),
			);
			return;
		} catch (err) {
			/* no CustomEvent constructor: fall through to the legacy API */
		}
		try {
			var legacy = document.createEvent('Event');
			legacy.initEvent('naota-theme-change', false, false);
			window.dispatchEvent(legacy);
		} catch (err2) {
			/* nothing else to try */
		}
	}

	// Apply a tone. Without `always`, repainting the current tone stays silent, so the 30 s
	// auto check does not make the graph and mascot redraw twice a minute.
	function render(light, always) {
		var switched = light !== isLight();
		if (light) html.setAttribute('data-theme', 'light');
		else html.removeAttribute('data-theme');
		updateThemeColor(light);
		updateToggle(light);
		if (switched || always) announce(light);
	}

	// Old public signature apply(light, persist): a call from outside is a manual pick.
	function apply(light, persist) {
		if (persist) save(STORE_MODE, light ? 'light' : 'dark');
		render(!!light, true);
	}

	function setMode(choice) {
		var picked = choice === 'light' || choice === 'dark' ? choice : 'auto';
		save(STORE_MODE, picked);
		render(shouldBeLight(), true);
	}

	function setSchedule(light, dark) {
		var start = minutesOf(light);
		var stop = minutesOf(dark);
		if (start < 0 || stop < 0) return false;
		save(STORE_WINDOW, clockText(start) + '-' + clockText(stop));
		if (mode() === 'auto') render(shouldBeLight(), true);
		else announce(isLight()); // Settings listens to refresh its status line
		return true;
	}

	// Next switch time ("HH:MM"), meaningful only in auto mode.
	function nextChange() {
		if (mode() !== 'auto') return '';
		var win = schedule();
		if (win.light === win.dark) return '';
		return isLight() ? win.dark : win.light;
	}

	// The top-bar button always picks the other tone by hand, even from auto; going back to
	// auto is done in Settings, so one click always gives the tone the user wants.
	function toggle() {
		apply(!isLight(), true);
	}

	// Register a redraw callback; it also runs right away with the current tone.
	function on(callback) {
		if (typeof callback !== 'function') return;
		window.addEventListener('naota-theme-change', function (evt) {
			var light = evt && evt.detail ? evt.detail.light : isLight();
			callback(!!light);
		});
		try {
			callback(isLight());
		} catch (err) {
			/* a broken listener must not stop start-up */
		}
	}

	window.naotaTheme = {
		isLight: isLight,
		apply: apply,
		toggle: toggle,
		mode: mode,
		setMode: setMode,
		schedule: schedule,
		setSchedule: setSchedule,
		nextChange: nextChange,
		lightAt: lightAt,
		on: on,
	};

	// Auto mode re-checks every 30 s and whenever the tab returns. A timer aimed at the exact
	// switch time would be delayed by sleep or background throttling; comparing two numbers is cheap.
	function recheck() {
		if (mode() === 'auto') render(shouldBeLight(), false);
	}

	function start() {
		if (load(STORE_MODE) === 'dim') save(STORE_MODE, 'dark'); // one-time migration
		render(shouldBeLight(), true);

		var button = document.getElementById('themeToggle');
		if (button) button.addEventListener('click', toggle);

		setInterval(recheck, 30000);
		document.addEventListener('visibilitychange', function () {
			if (!document.hidden) recheck();
		});
		window.addEventListener('focus', recheck);

		// Several open tabs follow a change made in any one of them.
		window.addEventListener('storage', function (evt) {
			if (evt.key === STORE_MODE || evt.key === STORE_WINDOW) render(shouldBeLight(), true);
		});
	}

	if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start);
	else start();
})();
