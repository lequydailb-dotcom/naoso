/* code-term.js - the Code group on the rail.

   console.js calls window.NaotaCode.render(el, id) when a Code page opens and
   window.NaotaCode.roi() when the user leaves it.

   "Code" is an area of the rail, not a single page: each tool in it is one rail item. Today
   that is the Terminal. A new tool (editor, git, test runner) is one more entry in FEATURES
   below plus its id in console.js (RAIL_ITEMS, RAIL_GROUPS, VIEW_META, CODE_PAGES); the frame
   stays as it is.

   xterm.js (about 285KB) loads lazily on the first visit and is reused afterwards, so the
   dashboard start-up does not pay for it when the Code group is never opened. */
(function () {
	'use strict';

	var SOCKET_ORIGIN = (location.protocol === 'https:' ? 'wss' : 'ws') + '://' + location.host;
	// Terminal tabs of THIS browser tab, stored as JSON { ds: [session ids], chon: index }.
	var TABS_KEY = 'naota.code.tabs';
	// Older single-session key, only read once to carry that session over into TABS_KEY.
	var LEGACY_SESSION_KEY = 'naota.code.phien';

	// Tools of the Code group; `id` must match the rail item (console.js RAIL_ITEMS + CODE_PAGES).
	var FEATURES = [{ id: 'terminal', label: 'Terminal', icon: 'terminal', mount: mountTerminal }];

	function tw(key, params) {
		return window.t(key, params);
	}

	function esc(value) {
		var map = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
		return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
			return map[ch];
		});
	}

	function icon(name, options) {
		return window.ic ? window.ic(name, options) : '';
	}

	function brainPath() {
		try {
			return (window.currentBrainPath && window.currentBrainPath()) || 'brain';
		} catch (err) {
			return 'brain';
		}
	}

	function emptyBox(inner) {
		return '<div class="code-empty">' + inner + '</div>';
	}

	// Saved tabs of this browser tab as { ds, chon }, or null. An older build remembered a single
	// session under LEGACY_SESSION_KEY; it becomes the first tab so a command left running
	// across an update is not lost.
	function readSavedTabs() {
		try {
			var stored = JSON.parse(sessionStorage.getItem(TABS_KEY) || 'null');
			if (stored && Array.isArray(stored.ds) && stored.ds.length) {
				return { ds: stored.ds, chon: stored.chon | 0 };
			}
		} catch (err) {}
		var legacy = '';
		try {
			legacy = sessionStorage.getItem(LEGACY_SESSION_KEY) || '';
		} catch (err) {}
		if (!legacy) return null;
		try {
			sessionStorage.removeItem(LEGACY_SESSION_KEY);
		} catch (err) {}
		return { ds: [legacy], chon: 0 };
	}

	// ------------------------------------------------------------ page frame

	var running = null; // { stop } of the open tool, so leaving the page can clean it up

	function render(el, id) {
		// Code pages fill the whole viewport and scroll inside (the terminal needs a real
		// height to count its rows). console.js removes this class again on leaving.
		el.classList.add('cview-flush');
		el.innerHTML = '<div class="code-page"><div class="code-panel" id="codePanel"></div></div>';
		openFeature(el, id || FEATURES[0].id);
	}

	function openFeature(el, id) {
		closeFeature();
		var panel = el.querySelector('#codePanel');
		if (!panel) return;
		var feature = null;
		FEATURES.forEach(function (item) {
			if (!feature && item.id === id) feature = item;
		});
		if (!feature) {
			panel.innerHTML = emptyBox(esc(tw('term.no_feature', { id: id })));
			return;
		}
		try {
			running = feature.mount(panel) || null;
		} catch (err) {
			panel.innerHTML = emptyBox(esc(tw('term.load_err', { loi: err.message })));
		}
	}

	function closeFeature() {
		var open = running;
		running = null;
		if (!open || typeof open.stop !== 'function') return;
		try {
			open.stop();
		} catch (err) {}
	}

	// console.js calls this before it overwrites #cviewBody.
	function leave() {
		closeFeature();
	}

	// ------------------------------------------------------------ Terminal

	var xtermLoading = null; // the library promise, kept so later visits skip the download

	function loadScript(src) {
		return new Promise(function (resolve, reject) {
			var tag = document.createElement('script');
			tag.src = src;
			tag.onload = resolve;
			tag.onerror = function () {
				reject(new Error(tw('term.script_err', { src: src })));
			};
			document.head.appendChild(tag);
		});
	}

	function loadXterm() {
		if (window.Terminal && window.FitAddon) return Promise.resolve();
		if (!xtermLoading) {
			var sheet = document.createElement('link');
			sheet.rel = 'stylesheet';
			sheet.href = '/static/vendor/xterm-5.5.0.css?v=1';
			document.head.appendChild(sheet);
			xtermLoading = loadScript('/static/vendor/xterm-5.5.0.min.js?v=1').then(function () {
				return loadScript('/static/vendor/xterm-addon-fit-0.10.0.min.js?v=1');
			});
		}
		return xtermLoading;
	}

	var LIGHT_THEME = {
		background: '#ffffff',
		foreground: '#1c1a24',
		cursor: '#c2410c',
		cursorAccent: '#ffffff',
		selectionBackground: 'rgba(232,93,31,0.22)',
		black: '#3b3b46',
		red: '#c62828',
		green: '#15803d',
		yellow: '#96590a',
		blue: '#1d4ed8',
		magenta: '#7c3aed',
		cyan: '#0e7490',
		white: '#55505f',
		brightBlack: '#6e6878',
		brightRed: '#d11f1f',
		brightGreen: '#16a34a',
		brightYellow: '#b45309',
		brightBlue: '#2563eb',
		brightMagenta: '#9333ea',
		brightCyan: '#0891b2',
		brightWhite: '#1c1a24',
	};
	var DARK_THEME = {
		background: '#0b0b12',
		foreground: '#e8e8f4',
		cursor: '#ff7a3c',
		cursorAccent: '#0b0b12',
		selectionBackground: 'rgba(255,122,60,0.28)',
		black: '#2a2a38',
		red: '#f4565a',
		green: '#34d36b',
		yellow: '#f0c020',
		blue: '#5b9cff',
		magenta: '#b98cff',
		cyan: '#4dd6d6',
		white: '#c0c0da',
		brightBlack: '#5a5a72',
		brightRed: '#ff7b7e',
		brightGreen: '#6ce89a',
		brightYellow: '#ffd85c',
		brightBlue: '#8ab8ff',
		brightMagenta: '#d0b0ff',
		brightCyan: '#7fe6e6',
		brightWhite: '#ffffff',
	};

	// xterm paints on a canvas and cannot read CSS variables, so the colours are handed over
	// explicitly and swapped whenever the light/dark theme flips. Each call returns a fresh copy.
	function terminalTheme() {
		var light = !!(window.naotaTheme && window.naotaTheme.isLight());
		return Object.assign({}, light ? LIGHT_THEME : DARK_THEME);
	}

	function loadingBox(text) {
		var spinner = icon('loader', { cls: 'ic-xl ic-spin' });
		return emptyBox(spinner + '<div>' + esc(text || tw('term.opening')) + '</div>');
	}

	function disabledBox() {
		return emptyBox(
			icon('lock', { cls: 'ic-xl ic-dim' }) +
				'<div><b>' +
				esc(tw('term.off_title')) +
				'</b></div>' +
				'<div class="code-dim">' +
				esc(tw('term.off_env')) +
				' <code>NAOTA_TERMINAL=0</code>. ' +
				esc(tw('term.off_hint')) +
				'</div>',
		);
	}

	function failureBox(message) {
		return emptyBox(
			icon('triangle-alert', { cls: 'ic-xl ic-warn' }) +
				'<div>' +
				esc(tw('term.open_err')) +
				'</div><div class="code-dim">' +
				esc(message) +
				'</div>',
		);
	}

	function mountTerminal(panel) {
		var visible = true; // guards against a late response drawing into a page that is gone
		var teardown = function () {
			visible = false;
		};
		panel.innerHTML = loadingBox();
		fetch('/terminal/status?brain=' + encodeURIComponent(brainPath()))
			.then(function (response) {
				// An HTTP error still carries valid JSON ({"detail":"Not Found"}), so without this
				// check `bat` would be undefined and the page would wrongly claim an admin set
				// NAOTA_TERMINAL=0. Usually it means the server runs older code: restart Naota.
				if (!response.ok) throw new Error(tw('term.http_err', { status: response.status }));
				return response.json();
			})
			.then(function (status) {
				if (!visible) return;
				if (!status.bat) {
					panel.innerHTML = disabledBox();
					return;
				}
				return loadXterm().then(function () {
					if (!visible) return;
					var terminal = buildTerminal(panel, status);
					teardown = function () {
						visible = false;
						terminal.stop();
					};
				});
			})
			.catch(function (err) {
				if (visible) panel.innerHTML = failureBox(err.message);
			});
		return {
			stop: function () {
				teardown();
			},
		};
	}

	function barButton(id, tipKey, iconName, labelKey) {
		return (
			'<button class="term-btn" id="' +
			id +
			'" title="' +
			esc(tw(tipKey)) +
			'">' +
			icon(iconName) +
			' ' +
			esc(tw(labelKey)) +
			'</button>'
		);
	}

	function pipeModeNote() {
		return (
			'<div class="term-note">' +
			icon('triangle-alert', { cls: 'ic-warn' }) +
			' <b>' +
			esc(tw('term.simple_title')) +
			'</b> ' +
			esc(tw('term.simple_note')) +
			' <code>vim</code> ' +
			esc(tw('term.simple_or')) +
			' <code>htop</code>.' +
			'</div>'
		);
	}

	function closeServerSession(sessionId) {
		var form = new FormData();
		form.append('session', sessionId);
		return fetch('/terminal/close', { method: 'POST', body: form });
	}

	// Several tabs, each its own shell session on the server (the cap comes from the server as
	// `max_phien`). Switching tabs never kills a session: hidden tabs keep their own WebSocket,
	// so their commands keep running and their output keeps arriving. Returns { stop }.
	function buildTerminal(panel, status) {
		// Windows has no pty: the server pipes plain lines ("ong" mode).
		var pipeMode = status.che_do === 'ong';
		var tabLimit = Math.max(1, status.max_phien | 0 || 4);
		panel.innerHTML =
			'<div class="term-wrap">' +
			'<div class="term-tabs" id="termTabs"></div>' +
			'<div class="term-bar">' +
			'<span class="term-dot" id="termDot"></span>' +
			'<span class="term-st" id="termSt">' +
			esc(tw('ol.connecting')) +
			'</span>' +
			'<span class="term-cwd" title="' +
			esc(tw('term.cwd')) +
			'">' +
			icon('folder-tree') +
			' ' +
			esc(status.cwd) +
			'</span>' +
			'<span class="term-sp"></span>' +
			barButton('termClear', 'term.clear_tip', 'eraser', 'term.clear') +
			barButton('termNew', 'term.restart_tip', 'rotate-cw', 'term.restart') +
			'</div>' +
			(pipeMode ? pipeModeNote() : '') +
			'<div class="term-hosts" id="termHosts"></div>' +
			'</div>';

		var tabStrip = panel.querySelector('#termTabs');
		var hostArea = panel.querySelector('#termHosts');
		var statusText = panel.querySelector('#termSt');
		var statusDot = panel.querySelector('#termDot');
		var tabs = [];
		var active = -1; // index into `tabs` of the tab on screen
		var opened = 0; // tab numbers follow opening order and survive other tabs closing

		function current() {
			return tabs[active];
		}

		function refit(tab) {
			try {
				tab.fit.fit();
			} catch (err) {}
		}

		function saveTabs() {
			var sessions = tabs.map(function (tab) {
				return tab.sid || '';
			});
			try {
				sessionStorage.setItem(TABS_KEY, JSON.stringify({ ds: sessions, chon: active }));
			} catch (err) {}
		}

		function showStatus(tab) {
			if (statusText) statusText.textContent = tab.statusText;
			if (statusDot) statusDot.className = 'term-dot ' + tab.statusTone;
		}

		// Each tab connects and drops on its own; the bar only mirrors the tab on screen.
		function setStatus(tab, text, tone) {
			tab.statusText = text;
			tab.statusTone = tone || '';
			if (current() === tab) showStatus(tab);
		}

		function send(tab, message) {
			var socket = tab.ws;
			if (!socket || socket.readyState !== 1) return false;
			socket.send(JSON.stringify(message));
			return true;
		}

		// Detach the handlers BEFORE closing. Otherwise the old socket's onclose (which
		// reconnects) still fires, and a well-timed Restart leaves two sockets writing two
		// different shells into one screen.
		function dropSocket(tab) {
			var socket = tab.ws;
			if (!socket) return;
			socket.onclose = socket.onmessage = socket.onerror = null;
			try {
				socket.close();
			} catch (err) {}
			tab.ws = null;
		}

		function endSession(tab, statusLine, tone, banner) {
			setStatus(tab, statusLine, tone);
			tab.term.write(banner);
			tab.sid = '';
			tab.closed = true;
			saveTabs();
		}

		function handleMessage(tab, message) {
			if (message.type === 'out') {
				tab.term.write(message.data || '');
			} else if (message.type === 'hello') {
				tab.sid = message.session || '';
				saveTabs();
				var mode = message.che_do === 'ong' ? tw('term.st_simple') : tw('kanban.st_running');
				setStatus(tab, mode + ' · ' + (message.shell || 'shell'), 'ok');
				send(tab, { type: 'resize', cols: tab.term.cols, rows: tab.term.rows });
				if (current() === tab) tab.term.focus();
			} else if (message.type === 'exit') {
				var codeNote =
					message.code == null ? '' : ' (' + tw('term.exit_code', { ma: message.code }) + ')';
				endSession(
					tab,
					tw('term.st_exit') + codeNote,
					'off',
					'\r\n\x1b[2m[' + tw('term.session_done') + ']\x1b[0m\r\n',
				);
			} else if (message.type === 'error') {
				// Session cap (counted across browser tabs too) or the shell would not start: the
				// old id is useless now, so drop it and the next attempt opens a clean session.
				var text = String(message.error || tw('term.err_unknown')).replace(/\n/g, '\r\n');
				endSession(tab, tw('app.err_cap'), 'err', '\r\n\x1b[31m' + text + '\x1b[0m\r\n');
			}
		}

		function connect(tab) {
			var query = [
				'brain=' + encodeURIComponent(brainPath()),
				'cols=' + tab.term.cols,
				'rows=' + tab.term.rows,
				'session=' + encodeURIComponent(tab.sid || ''),
			].join('&');
			setStatus(tab, tw('ol.connecting'), '');
			var socket = new WebSocket(SOCKET_ORIGIN + '/ws/terminal?' + query);
			tab.ws = socket;
			socket.onmessage = function (event) {
				var message;
				try {
					message = JSON.parse(event.data);
				} catch (err) {
					return;
				}
				handleMessage(tab, message);
			};
			socket.onclose = function () {
				if (tab.closed) return;
				setStatus(tab, tw('term.reconnect'), 'err');
				// Browser tab closed, laptop asleep, network switched: the shell is still alive
				// on the server, so reconnecting shows it exactly as it was.
				tab.retryTimer = setTimeout(function () {
					connect(tab);
				}, 1500);
			};
			socket.onerror = function () {
				try {
					socket.close();
				} catch (err) {}
			};
		}

		// Pipe mode has no tty driver in between, so its work happens here: echo what is
		// typed, honour Backspace, and send a whole line at a time.
		function typeInPipeMode(tab, input) {
			Array.prototype.forEach.call(input, function (ch) {
				if (ch === '\r') {
					tab.term.write('\r\n');
					send(tab, { type: 'in', data: tab.lineBuffer + '\n' });
					tab.lineBuffer = '';
				} else if (ch === '\x7f') {
					if (!tab.lineBuffer) return;
					tab.lineBuffer = tab.lineBuffer.slice(0, -1);
					tab.term.write('\b \b');
				} else if (ch === '\x03') {
					tab.term.write('^C\r\n');
					tab.lineBuffer = '';
					send(tab, { type: 'sig', name: 'int' });
				} else if (ch >= ' ') {
					tab.lineBuffer += ch;
					tab.term.write(ch);
				}
			});
		}

		// A new tab, not yet connected: its own xterm, keyboard handling and line buffer.
		function createTab(sessionId) {
			opened += 1;
			var tab = {
				number: opened,
				sid: sessionId || '',
				host: document.createElement('div'),
				term: null,
				fit: null,
				ws: null,
				closed: false,
				retryTimer: null,
				lineBuffer: '',
				statusText: tw('ol.connecting'),
				statusTone: '',
			};
			tab.host.className = 'term-host';
			hostArea.appendChild(tab.host);
			tab.term = new window.Terminal({
				fontFamily:
					"'JetBrains Mono','SF Mono','Fira Code',Consolas,'Liberation Mono',ui-monospace,monospace",
				fontSize: 13,
				lineHeight: 1.2,
				cursorBlink: true,
				scrollback: 5000,
				theme: terminalTheme(),
				// Line endings are where the two modes really differ. With a pty the OS tty
				// driver turns "\n" into "\r\n" (ONLCR) before the text leaves the shell. In pipe
				// mode nothing does, and to xterm a bare "\n" only moves down a row without
				// returning to column 0, so output drifts into a staircase (the scattered
				// `git help` bug). convertEol makes xterm treat "\n" as "\r\n"; it is on for pipe
				// mode only, because full-screen programs under a pty rely on a bare "\n".
				convertEol: pipeMode,
				// The wheel scrolls the screen and only reaches the shell when a program asks.
				macOptionIsMeta: true,
			});
			tab.fit = new window.FitAddon.FitAddon();
			tab.term.loadAddon(tab.fit);
			tab.term.open(tab.host);
			refit(tab);

			tab.term.onData(function (input) {
				if (pipeMode) typeInPipeMode(tab, input);
				else send(tab, { type: 'in', data: input });
			});
			tab.term.onResize(function (size) {
				send(tab, { type: 'resize', cols: size.cols, rows: size.rows });
			});
			tabs.push(tab);
			return tab;
		}

		function drawTabs() {
			var markup = tabs
				.map(function (tab, index) {
					return (
						'<span class="term-tab' +
						(index === active ? ' act' : '') +
						'" data-i="' +
						index +
						'">' +
						icon('terminal') +
						'<span class="term-tab-nhan">' +
						esc(tw('term.tab_n', { n: tab.number })) +
						'</span>' +
						'<button class="term-tab-x" data-x="' +
						index +
						'" title="' +
						esc(tw('term.tab_close_tip')) +
						'">' +
						icon('x') +
						'</button>' +
						'</span>'
					);
				})
				.join('');
			var full = tabs.length >= tabLimit;
			var addTip = full ? tw('term.tab_max', { count: tabLimit }) : tw('term.tab_add_tip');
			markup +=
				'<button class="term-tab-add" id="termTabAdd"' +
				(full ? ' disabled' : '') +
				' title="' +
				esc(addTip) +
				'">' +
				icon('plus') +
				'</button>';
			tabStrip.innerHTML = markup;
		}

		function selectTab(index) {
			var target = Math.min(Math.max(index, 0), tabs.length - 1);
			active = target;
			tabs.forEach(function (tab, position) {
				tab.host.classList.toggle('act', position === target);
			});
			drawTabs();
			var tab = tabs[target];
			showStatus(tab);
			// A hidden tab is not refitted (the ResizeObserver only handles the visible one), so
			// catch up the moment it shows.
			refit(tab);
			tab.term.focus();
			saveTabs();
		}

		function addTab() {
			if (tabs.length >= tabLimit) return; // the "+" button is disabled already
			var tab = createTab('');
			selectTab(tabs.length - 1);
			connect(tab);
		}

		// Closing a TAB ends its session for good (kills the shell), unlike leaving the page,
		// which only stops watching. The x means "done with this shell"; leaving it orphaned for
		// another 30 minutes would only hold a slot under the session cap.
		function closeTab(index) {
			var tab = tabs[index];
			if (!tab) return;
			tab.closed = true;
			clearTimeout(tab.retryTimer);
			dropSocket(tab);
			if (tab.sid) closeServerSession(tab.sid).catch(function () {});
			try {
				tab.term.dispose();
			} catch (err) {}
			try {
				hostArea.removeChild(tab.host);
			} catch (err) {}
			tabs.splice(index, 1);
			if (!tabs.length) {
				addTab(); // there is always at least one tab
				return;
			}
			selectTab(index < active ? active - 1 : Math.min(active, tabs.length - 1));
		}

		tabStrip.addEventListener('click', function (event) {
			var el = event.target;
			if (!el.closest) return;
			var closer = el.closest('.term-tab-x');
			if (closer) return closeTab(closer.getAttribute('data-x') | 0);
			if (el.closest('#termTabAdd')) return addTab();
			var pill = el.closest('.term-tab');
			if (pill) selectTab(pill.getAttribute('data-i') | 0);
		});

		// The frame changes size when the sidebar folds, a phone rotates or the window is dragged.
		var observer = null;
		if (window.ResizeObserver) {
			var settle = null;
			observer = new ResizeObserver(function () {
				clearTimeout(settle);
				settle = setTimeout(function () {
					if (current()) refit(current());
				}, 80);
			});
			observer.observe(hostArea);
		}
		function applyTheme() {
			var colours = terminalTheme();
			tabs.forEach(function (tab) {
				tab.term.options.theme = colours;
			});
		}
		window.addEventListener('naota-theme-change', applyTheme);

		panel.querySelector('#termClear').onclick = function () {
			var tab = current();
			if (!tab) return;
			tab.term.clear();
			tab.term.focus();
		};
		// Restart: end the visible tab's session and open a clean one in the same tab, for a
		// stuck shell or a fresh start without losing the tab's place.
		panel.querySelector('#termNew').onclick = function () {
			var tab = current();
			if (!tab) return;
			var previous = tab.sid;
			tab.closed = true;
			dropSocket(tab);
			clearTimeout(tab.retryTimer);
			tab.sid = '';
			tab.lineBuffer = '';
			var reopen = function () {
				saveTabs();
				tab.term.reset();
				tab.closed = false;
				connect(tab);
			};
			if (previous) closeServerSession(previous).then(reopen, reopen);
			else reopen();
		};
		hostArea.addEventListener('mousedown', function () {
			setTimeout(function () {
				if (current()) current().term.focus();
			}, 0);
		});

		// Bring back the tabs from last time (F5, or leaving the page and coming back).
		var saved = readSavedTabs();
		var sessions = saved ? saved.ds.slice(0, tabLimit) : [''];
		sessions.forEach(function (sessionId) {
			createTab(sessionId);
		});
		selectTab(saved ? saved.chon : 0);
		tabs.forEach(connect);
		// One more fit once the browser has laid the frame out: the first fit ran while the panel
		// was still being built and can come up a few rows short.
		setTimeout(function () {
			if (current()) refit(current());
		}, 60);

		return {
			stop: function () {
				window.removeEventListener('naota-theme-change', applyTheme);
				if (observer) {
					try {
						observer.disconnect();
					} catch (err) {}
				}
				tabs.forEach(function (tab) {
					tab.closed = true;
					clearTimeout(tab.retryTimer);
					dropSocket(tab);
					try {
						tab.term.dispose();
					} catch (err) {}
				});
				tabs = [];
				// No /terminal/close here: leaving the page only stops watching. Every tab's shell
				// keeps running, so a long npm install or git clone survives and is there on return.
			},
		};
	}

	window.NaotaCode = { render: render, roi: leave, CHUC_NANG: FEATURES };
})();
