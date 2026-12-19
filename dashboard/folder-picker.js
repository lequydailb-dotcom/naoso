/* Shared folder chooser for the whole dashboard.

   The brain chooser in app.js (#folderModal) is hard-wired to one job: its confirm button
   adds a brain and reloads the graph. Reusing that dialog for the Coding page would switch
   the user's brain every time they picked a code folder. So this file only reuses the CSS
   classes (.folder-modal, .fm-*) and the GET /browse endpoint, and hands the chosen path to
   a callback.

   Usage:

     NaotaFolderPicker.open({
       tieuDe: 'Add folder',        // dialog title
       ghiChu: '...',               // footer hint shown when there is nothing else to say
       nhanDung: 'Use this folder', // confirm button label
       batDau: '/home/me/code',     // folder to open first (empty = list of starting points)
       brain: 'brain',              // current brain, so the server picks the right starts
       demMd: false,                // true counts .md files per folder (brain picking only)
       chon: async function (path) { return 'error text' or nothing to close; },
     });

   All visible text comes from the window.t dictionary. */
(function () {
	'use strict';

	var host = typeof window !== 'undefined' ? window : {};

	function translate(key, vars) {
		return host.t ? host.t(key, vars) : key;
	}

	function icon(name) {
		return host.ic ? host.ic(name) : '';
	}

	var HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };

	function escapeHtml(value) {
		var text = value === null || value === undefined ? '' : String(value);
		return text.replace(/[&<>"']/g, function (ch) {
			return HTML_ENTITIES[ch];
		});
	}

	// Each i18n key is written out in full (no 'fp.start_' + kind) so the dictionary scanner
	// can see it: a key deleted by mistake would otherwise only show up as raw text on screen.
	var START_KIND_KEYS = {
		brain: 'fp.start_brain',
		brains: 'fp.start_brains',
		home: 'fp.start_home',
		drive: 'fp.start_drive',
	};

	function startKindLabel(kind) {
		return Object.prototype.hasOwnProperty.call(START_KIND_KEYS, kind)
			? translate(START_KIND_KEYS[kind])
			: '';
	}

	function buildShell(title, confirmLabel) {
		var homeButton =
			'<button type="button" class="fm-close" data-nha title="' +
			escapeHtml(translate('fp.starts')) +
			'">' +
			icon('house') +
			'</button>';
		var closeButton = '<button type="button" class="fm-close" data-dong>' + icon('x') + '</button>';
		var parts = [
			'<div class="folder-modal" role="dialog" aria-modal="true">',
			'<div class="fm-head">',
			'<span>' + icon('folder-open') + ' ' + escapeHtml(title) + '</span>',
			'<span class="fp-nut">' + homeButton + closeButton + '</span>',
			'</div>',
			// The path box both shows where we are and accepts a pasted path (Enter jumps there),
			// so someone who already has the path does not click through ten levels.
			'<div class="fm-path">',
			'<input type="text" class="fp-go" spellcheck="false" autocomplete="off"' +
				' aria-label="' +
				escapeHtml(translate('fp.path_label')) +
				'" placeholder="' +
				escapeHtml(translate('fp.path_ph')) +
				'">',
			'</div>',
			'<div class="fm-list"></div>',
			'<div class="fm-foot">',
			'<span class="fm-hint"></span>',
			'<button type="button" class="fm-use" data-dung>' + escapeHtml(confirmLabel) + '</button>',
			'</div>',
			'</div>',
		];
		return parts.join('');
	}

	function open(options) {
		var opts = options || {};
		dong();

		var currentPath = '';
		var busy = false;
		var cachedStarts = null;

		var overlay = document.createElement('div');
		overlay.className = 'modal-overlay open';
		overlay.id = 'fpModal';
		overlay.innerHTML = buildShell(
			opts.tieuDe || translate('fp.title'),
			opts.nhanDung || translate('fp.use'),
		);
		document.body.appendChild(overlay);

		var list = overlay.querySelector('.fm-list');
		var pathInput = overlay.querySelector('.fp-go');
		var hint = overlay.querySelector('.fm-hint');
		var confirmButton = overlay.querySelector('[data-dung]');

		function isOpen() {
			return !!overlay.parentNode;
		}

		function setHint(text, isError) {
			hint.textContent = text || '';
			hint.classList.toggle('fm-hint-loi', !!isError);
		}

		// Never overwrite the box while the user is typing in it: that steals their keystrokes.
		function showPath(text) {
			if (document.activeElement !== pathInput) pathInput.value = text;
		}

		function addRow(extraClass, label, onPick, tag, isGit, fullPath) {
			var row = document.createElement('div');
			row.className = extraClass ? 'fm-row ' + extraClass : 'fm-row';
			if (fullPath) row.title = fullPath;
			var iconName = 'folder';
			if (extraClass === 'up') iconName = 'arrow-up';
			else if (isGit) iconName = 'folder-git';
			var html = '<span class="fm-name">' + icon(iconName) + ' ' + escapeHtml(label) + '</span>';
			if (tag) html += '<span class="fm-md">' + escapeHtml(tag) + '</span>';
			row.innerHTML = html;
			row.onclick = onPick;
			list.appendChild(row);
		}

		// Starting points are fetched once per dialog. A failure counts as "none", which falls
		// back to the old behaviour of browsing the home folder.
		async function loadStarts() {
			if (cachedStarts) return cachedStarts;
			try {
				var res = await fetch('/browse/starts?brain=' + encodeURIComponent(opts.brain || ''));
				var body = await res.json();
				cachedStarts = (body && body.diem) || [];
			} catch (err) {
				cachedStarts = [];
			}
			return cachedStarts;
		}

		// The starting-points screen. On a VPS the home folder often holds only hidden files,
		// which /browse filters out, so opening there showed an empty list.
		async function showStarts() {
			var starts = await loadStarts();
			if (!isOpen()) return;
			// No starts (older server, or none exist): browse home directly. Calling
			// browseFolder rather than navigate('') matters, navigate('') would come straight back.
			if (starts.length === 0) return browseFolder('');
			currentPath = '';
			showPath('');
			list.innerHTML = '';
			starts.forEach(function (start) {
				addRow(
					'',
					start.ten,
					function () {
						navigate(start.duong_dan);
					},
					startKindLabel(start.ghi_chu),
					start.git,
					start.duong_dan,
				);
			});
			confirmButton.disabled = true; // not standing in any folder yet
			setHint(translate('fp.starts_note'));
		}

		// Single entry point: an empty path means the starting points.
		function navigate(target) {
			if (!target) return showStarts();
			return browseFolder(target);
		}

		function folderTag(entry) {
			if (entry.git) return translate('fp.git');
			return entry.md ? entry.md + ' .md' : '';
		}

		async function browseFolder(target) {
			busy = true;
			setHint(translate('common.loading'));
			var countFlag = opts.demMd ? '1' : '0';
			try {
				var res = await fetch(
					'/browse?md=' + countFlag + '&path=' + encodeURIComponent(target || ''),
				);
				var listing = await res.json();
				if (!isOpen()) return; // closed while we were waiting
				var dirs = listing.dirs || [];
				currentPath = listing.path || '';
				showPath(currentPath);
				list.innerHTML = '';
				var parent = listing.parent;
				if (parent !== null && parent !== undefined) {
					addRow(
						'up',
						translate('fp.up'),
						function () {
							navigate(parent);
						},
						'',
					);
				}
				dirs.forEach(function (entry) {
					addRow(
						'',
						entry.name,
						function () {
							navigate(entry.path);
						},
						folderTag(entry),
						entry.git,
						entry.path,
					);
				});
				confirmButton.disabled = !currentPath;
				if (listing.error) setHint(listing.error, true);
				else if (dirs.length === 0) setHint(translate('fp.empty'));
				else setHint(opts.ghiChu || translate('fp.pick'));
			} catch (err) {
				if (isOpen()) setHint(translate('app.err_net'), true);
			}
			busy = false;
		}

		function close() {
			if (overlay.parentNode) overlay.parentNode.removeChild(overlay);
		}

		async function confirmChoice() {
			// Read the box, not currentPath: the user may have pasted a path and clicked
			// straight away without pressing Enter, and ignoring that would quietly do the wrong thing.
			var chosen = (pathInput.value || '').trim() || currentPath;
			if (!chosen) return;
			confirmButton.disabled = true;
			setHint(translate('common.loading'));
			var problem;
			try {
				problem = opts.chon ? await opts.chon(chosen) : '';
			} catch (err) {
				problem = translate('app.err_net');
			}
			confirmButton.disabled = false;
			if (problem) {
				setHint(problem, true);
			} else {
				close();
			}
		}

		overlay.onclick = function (ev) {
			if (ev.target === overlay) close();
		};
		overlay.querySelector('[data-dong]').onclick = close;
		overlay.querySelector('[data-nha]').onclick = function () {
			if (!busy) showStarts();
		};
		overlay.addEventListener('keydown', function (ev) {
			if (ev.key === 'Escape') close();
		});
		pathInput.onkeydown = function (ev) {
			if (busy || ev.key !== 'Enter') return;
			ev.preventDefault();
			navigate((pathInput.value || '').trim());
		};
		confirmButton.onclick = confirmChoice;

		navigate(opts.batDau || '');
		setTimeout(function () {
			try {
				confirmButton.focus();
			} catch (err) {}
		}, 0);
	}

	// Remove any picker that is still on the page.
	function dong() {
		var existing = document.getElementById('fpModal');
		if (existing && existing.parentNode) existing.parentNode.removeChild(existing);
	}

	host.NaotaFolderPicker = { open: open, dong: dong };
	// Node tests build a fake DOM and call open() for real.
	if (typeof module !== 'undefined' && module.exports) {
		module.exports = { open: open, dong: dong };
	}
})();
