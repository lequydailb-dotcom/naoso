/* Timezone picker used by both the first-run setup and the Settings page.
 *
 * The timezone used to appear only through the `datetime-vn` plugin, and nothing let the owner set it. Naota reads
 * `locale.tz` for "today", "yesterday", "tomorrow", reminders and report periods, so the owner chooses it once during
 * setup and may change it later in Settings.
 *
 * The list is built by the browser (`Intl.supportedValuesOf("timeZone")`) rather than the server: setup opens before
 * an admin account exists, so it cannot count on an authenticated call. Before saving, the server still checks each
 * name against its own tz database, so a name the browser knows but the server does not is refused rather than stored.
 *
 *   NaotaTz.detect()               the browser's own timezone in current IANA spelling, e.g. "Asia/Ho_Chi_Minh" ("" if unknown)
 *   NaotaTz.offsetLabel(name)      "UTC+07:00"
 *   NaotaTz.options(selected)      <option> HTML: a short "suggested" group (the selected one, the browser's, a few common ones), then all
 *   NaotaTz.nowIn(name)            "21:34" in that timezone, for a "time there now" line
 */
(function () {
	// Only for browsers that cannot list timezones (old Safari); it covers the people Naota serves today.
	var FALLBACK = [
		'Asia/Ho_Chi_Minh',
		'Asia/Bangkok',
		'Asia/Jakarta',
		'Asia/Singapore',
		'Asia/Kuala_Lumpur',
		'Asia/Manila',
		'Asia/Shanghai',
		'Asia/Hong_Kong',
		'Asia/Taipei',
		'Asia/Seoul',
		'Asia/Tokyo',
		'Asia/Kolkata',
		'Asia/Dubai',
		'Australia/Sydney',
		'Europe/London',
		'Europe/Paris',
		'Europe/Berlin',
		'Europe/Moscow',
		'America/New_York',
		'America/Chicago',
		'America/Denver',
		'America/Los_Angeles',
		'America/Sao_Paulo',
		'UTC',
	];
	var COMMON = [
		'Asia/Ho_Chi_Minh',
		'Asia/Bangkok',
		'Asia/Singapore',
		'Asia/Tokyo',
		'Europe/London',
		'America/New_York',
		'America/Los_Angeles',
		'UTC',
	];

	// Browsers list CLDR canonical names, which are often OLD IANA spellings ("Asia/Saigon", "Asia/Calcutta",
	// "Europe/Kiev"), and they report the device's zone the same way. Naota stores the current IANA name (its default
	// is "Asia/Ho_Chi_Minh"); without this map a Vietnamese owner would see "Saigon" and a saved "Ho Chi Minh" as two
	// separate choices.
	var RENAMED = {
		'Asia/Saigon': 'Asia/Ho_Chi_Minh',
		'Asia/Calcutta': 'Asia/Kolkata',
		'Asia/Katmandu': 'Asia/Kathmandu',
		'Asia/Rangoon': 'Asia/Yangon',
		'Europe/Kiev': 'Europe/Kyiv',
		'America/Godthab': 'America/Nuuk',
		'Atlantic/Faeroe': 'Atlantic/Faroe',
		'Pacific/Truk': 'Pacific/Chuuk',
		'Pacific/Ponape': 'Pacific/Pohnpei',
		'Pacific/Enderbury': 'Pacific/Kanton',
		'Asia/Ulan_Bator': 'Asia/Ulaanbaatar',
		'Etc/UTC': 'UTC',
		'Etc/GMT': 'UTC',
	};
	var ESCAPES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function knownZone(name) {
		try {
			new Intl.DateTimeFormat('en-US', { timeZone: name });
			return true;
		} catch (e) {
			return false;
		}
	}
	// The current spelling, except on a browser too old to know it, where the old one stays so the zone is not lost.
	function canon(name) {
		var newer = RENAMED[name];
		return newer && knownZone(newer) ? newer : name;
	}

	function esc(value) {
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return ESCAPES[ch];
		});
	}
	function tr(key, fallback) {
		try {
			var text = window.t ? window.t(key) : '';
			return text && text !== key ? text : fallback;
		} catch (e) {
			return fallback;
		}
	}

	function detect() {
		try {
			return canon(Intl.DateTimeFormat().resolvedOptions().timeZone || '');
		} catch (e) {
			return '';
		}
	}

	var CLOCK_PARTS = {
		hourCycle: 'h23',
		year: 'numeric',
		month: 'numeric',
		day: 'numeric',
		hour: 'numeric',
		minute: 'numeric',
	};

	// Minutes east of UTC at this moment (daylight saving included); NaN for a name this browser does not know.
	function offsetMinutes(name) {
		try {
			var format = new Intl.DateTimeFormat('en-US', Object.assign({ timeZone: name }, CLOCK_PARTS));
			var wall = {};
			format.formatToParts(new Date()).forEach(function (part) {
				wall[part.type] = +part.value;
			});
			var wallAsUtc = Date.UTC(wall.year, wall.month - 1, wall.day, wall.hour % 24, wall.minute);
			var minute = new Date();
			minute.setSeconds(0, 0);
			return Math.round((wallAsUtc - minute.getTime()) / 60000);
		} catch (e) {
			return NaN;
		}
	}

	function pad2(n) {
		return String(n).padStart(2, '0');
	}

	// `known` is an offset the caller already holds (the list keeps one per zone), so the browser is not asked again.
	function offsetLabel(name, known) {
		var minutes = typeof known === 'number' ? known : offsetMinutes(name);
		if (isNaN(minutes)) return '';
		var size = Math.abs(minutes);
		return 'UTC' + (minutes < 0 ? '-' : '+') + pad2(Math.floor(size / 60)) + ':' + pad2(size % 60);
	}

	function browserZones() {
		try {
			return (Intl.supportedValuesOf && Intl.supportedValuesOf('timeZone')) || [];
		} catch (e) {
			return [];
		}
	}

	var zoneList = null;
	function all() {
		if (zoneList) return zoneList;
		var listed = browserZones();
		var names = (listed.length ? listed : FALLBACK.slice()).map(canon);
		if (names.indexOf('UTC') < 0) names.push('UTC');
		var unique = names.filter(function (name, index) {
			return names.indexOf(name) === index;
		});
		zoneList = unique
			.map(function (name) {
				return { name: name, off: offsetMinutes(name) };
			})
			.filter(function (zone) {
				return !isNaN(zone.off);
			})
			.sort(function (a, b) {
				return a.off - b.off || a.name.localeCompare(b.name);
			});
		return zoneList;
	}

	// 2026-11-12: the label reuses the offset stored in the list. Before, every draw asked the browser again for every
	// zone (around 420 Intl.DateTimeFormat objects, roughly 50 ms on a desktop).
	function label(zone) {
		return '(' + offsetLabel(zone.name, zone.off) + ') ' + zone.name.replace(/_/g, ' ');
	}

	function group(title, html) {
		return '<optgroup label="' + esc(title) + '">' + html + '</optgroup>';
	}

	function options(selected) {
		var zones = all();
		var lookup = {};
		zones.forEach(function (zone) {
			lookup[zone.name] = zone;
		});
		var current = selected || '';
		// A saved name this browser does not list (an older browser's spelling) still shows, so the picker always
		// tells the truth about what is saved.
		if (current && !lookup[current])
			lookup[current] = { name: current, off: offsetMinutes(current) };
		var suggested = {};
		var picks = [current, detect()].concat(COMMON).filter(function (name) {
			if (!name || suggested[name] || !lookup[name]) return false;
			suggested[name] = true;
			return true;
		});
		var option = function (zone) {
			var text = isNaN(zone.off) ? zone.name : label(zone);
			var mark = zone.name === current ? ' selected' : '';
			return '<option value="' + esc(zone.name) + '"' + mark + '>' + esc(text) + '</option>';
		};
		var top = picks
			.map(function (name) {
				return option(lookup[name]);
			})
			.join('');
		// The chosen zone is already in the suggested group; marking it twice makes the browser pick the last one.
		var others = zones
			.filter(function (zone) {
				return !suggested[zone.name];
			})
			.map(option)
			.join('');
		return (
			group(tr('tz.group_suggested', 'Suggested'), top) +
			group(tr('tz.group_all', 'All timezones'), others)
		);
	}

	function nowIn(name) {
		try {
			var clock = { timeZone: name, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
			return new Intl.DateTimeFormat('en-GB', clock).format(new Date());
		} catch (e) {
			return '';
		}
	}

	window.NaotaTz = {
		detect: detect,
		offsetLabel: offsetLabel,
		offsetMinutes: offsetMinutes,
		options: options,
		nowIn: nowIn,
	};
})();
