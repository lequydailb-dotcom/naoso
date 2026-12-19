/* note-images.js - images inside a .md note.

   Paste (Ctrl+V), drop, or pick files from the toolbar: each image is shrunk in the browser,
   uploaded into the brain's `images/` folder and embedded at the caret as
   `![[images/2026-09-11-15-04-22.webp]]`. A grip on an image in the rendered pane resizes
   it, saved Obsidian style as `|300`.

   One set of document-level listeners serves both .md editors (the Files page tree editor in
   console.js and the chat file editor in file-editor.js): both use the .ne-wys / .ne-src
   classes, so nothing needs installing when an editor opens.

   Why `images/` and not `attachments/`: media_gc.media_dirs() treats `attachments/` and
   `inbox/` as a cache and deletes files older than 30 days or past 300MB. A note image is
   referenced by the note, so sweeping it would leave a grey "image is gone" box with no
   warning. `images/` is outside the sweeper.

   Shrinking uses a canvas in the browser: the server deliberately has no Pillow (see
   requirements.txt), and a smaller upload saves bandwidth as well.

   Node tests require this file, so the pure helpers are defined first and the DOM wiring only
   runs when `document` exists. No em dash characters anywhere in this file. */
(function () {
	'use strict';

	var MAX_EDGE = 1920; // longest side after shrinking, plenty for a 2K screen
	var QUALITY = 0.82; // webp/jpeg quality, loss not visible
	var MAX_MB = 25; // refused before decoding: too heavy to shrink inside a tab

	function tw(key, params) {
		if (typeof window !== 'undefined' && window.t) return window.t(key, params);
		try {
			var text = require('./i18n/vi.json')[key] || key;
			Object.keys(params || {}).forEach(function (name) {
				text = text.split('{' + name + '}').join(params[name]);
			});
			return text;
		} catch (err) {
			return key;
		}
	}

	// ------------------------------------------------------------ pure helpers

	function twoDigits(n) {
		return n < 10 ? '0' + n : String(n);
	}

	// yyyy-mm-dd-hh-mm-ss in LOCAL time. UTC would date an evening photo in Vietnam to the day
	// before, and the folder sorted by name would be a day off.
	function timestampName(when, ext) {
		var d = when || new Date();
		var date = [d.getFullYear(), twoDigits(d.getMonth() + 1), twoDigits(d.getDate())];
		var time = [twoDigits(d.getHours()), twoDigits(d.getMinutes()), twoDigits(d.getSeconds())];
		return date.concat(time).join('-') + (ext || '.png');
	}

	var TYPE_TO_EXT = {
		'image/webp': '.webp',
		'image/jpeg': '.jpg',
		'image/jpg': '.jpg',
		'image/png': '.png',
		'image/gif': '.gif',
		'image/bmp': '.bmp',
		'image/avif': '.avif',
		'image/heic': '.heic',
		'image/heif': '.heif',
	};
	// What the server accepts into images/ (files_upload in server/main.py uses the same list).
	var STORABLE = ['.webp', '.jpg', '.jpeg', '.png', '.gif', '.avif', '.bmp'];

	function isStorable(ext) {
		return STORABLE.indexOf(ext) !== -1;
	}

	// Extension from the MIME type. The clipboard sometimes sends no type, and then the file
	// name's extension is trusted only when it is storable. null means unknown.
	function knownExt(mime, fileName) {
		var type = String(mime == null ? '' : mime)
			.toLowerCase()
			.split(';')[0]
			.trim();
		if (TYPE_TO_EXT[type]) return TYPE_TO_EXT[type];
		var tail = /(\.[a-z0-9]{2,5})$/i.exec(String(fileName == null ? '' : fileName));
		var ext = tail ? tail[1].toLowerCase() : '';
		return isStorable(ext) ? ext : null;
	}

	function extForType(mime, fileName) {
		return knownExt(mime, fileName) || '.png';
	}

	// Extension to upload the untouched file under, or null when it may not be kept as is
	// (HEIC, or anything we cannot vouch for).
	function storableExt(mime, fileName) {
		var ext = knownExt(mime, fileName);
		return ext && isStorable(ext) ? ext : null;
	}

	// SVG never counts: it can carry script, so it is never stored.
	function isImage(mime, fileName) {
		var type = String(mime || '');
		if (/^image\/svg/i.test(type)) return false;
		return (
			/^image\//i.test(type) ||
			/\.(png|jpe?g|gif|webp|bmp|avif|heic|heif)$/i.test(String(fileName || ''))
		);
	}

	// iPhone HEIC/HEIF. Safari decodes it (and it is shrunk to webp as usual), Chrome and Edge
	// on Windows cannot. A raw .heic would be a grey box everywhere but Safari, so when decoding
	// fails it is refused with a clear message instead of being stored unviewable.
	function isHeic(mime, fileName) {
		return (
			/^image\/hei[cf]/i.test(String(mime || '')) || /\.hei[cf]$/i.test(String(fileName || ''))
		);
	}

	// A gif must skip the canvas, which would flatten its animation.
	function skipCompress(mime, fileName) {
		return (
			String(mime || '').toLowerCase() === 'image/gif' || /\.gif$/i.test(String(fileName || ''))
		);
	}

	// Size after scaling the longest side down to `limit`. Small images are never enlarged.
	function fitBox(width, height, limit) {
		var w = Math.max(1, Math.round(width || 0));
		var h = Math.max(1, Math.round(height || 0));
		var cap = limit || MAX_EDGE;
		var longest = Math.max(w, h);
		if (longest <= cap) return { w: w, h: h, resized: false };
		var scale = cap / longest;
		return {
			w: Math.max(1, Math.round(w * scale)),
			h: Math.max(1, Math.round(h * scale)),
			resized: true,
		};
	}

	// Which file to keep. An already optimized small PNG can come out heavier after
	// re-encoding, and then the original wins; shrinking is meant to save space.
	function pickSmaller(originalBytes, compressedBytes, shrunk) {
		if (!compressedBytes) return 'original';
		if (shrunk || compressedBytes < originalBytes) return 'compressed';
		return 'original';
	}

	// Width while dragging the grip, whole pixels, kept between 40 and the editor width.
	function dragWidth(startWidth, deltaX, frameWidth) {
		var wanted = Math.round((startWidth || 0) + (deltaX || 0));
		var widest = Math.max(80, Math.round(frameWidth || 0) || 2000);
		return Math.min(Math.max(wanted, 40), widest);
	}

	var api = {
		timestampName: timestampName,
		extForType: extForType,
		storableExt: storableExt,
		isImage: isImage,
		skipCompress: skipCompress,
		isHeic: isHeic,
		fitBox: fitBox,
		pickSmaller: pickSmaller,
		dragWidth: dragWidth,
		MAX_EDGE: MAX_EDGE,
		MAX_MB: MAX_MB,
	};

	// ------------------------------------------------------------ browser wiring

	function wireBrowser() {
		function brainName() {
			try {
				return (window.currentBrainPath && window.currentBrainPath()) || 'brain';
			} catch (err) {
				return 'brain';
			}
		}

		// The editor under an element, found the same way the toolbar commands find it.
		function editorAt(target) {
			var EC = window.NaotaEditorCmds;
			return EC && EC.contextFor ? EC.contextFor(target) : null;
		}

		function fireInput(el) {
			try {
				el.dispatchEvent(new Event('input', { bubbles: true }));
			} catch (err) {}
		}

		// Corner status line. Errors stay up longer so there is time to read why.
		var statusBox = null;
		var statusTimer = null;
		function flash(text, kind) {
			if (!statusBox) {
				statusBox = document.createElement('div');
				statusBox.className = 'ni-status';
				document.body.appendChild(statusBox);
			}
			statusBox.textContent = text;
			statusBox.className = 'ni-status show' + (kind ? ' ni-' + kind : '');
			clearTimeout(statusTimer);
			statusTimer = setTimeout(
				function () {
					if (statusBox) statusBox.className = 'ni-status';
				},
				kind === 'err' ? 5000 : 1800,
			);
		}

		// ---- decoding and shrinking

		// Fallback decoder: an <img> tag, which also honours EXIF rotation (CSS image-orientation
		// defaults to from-image).
		function decodeViaImgTag(file) {
			return new Promise(function (resolve, reject) {
				var objectUrl = URL.createObjectURL(file);
				var picture = new Image();
				picture.onload = function () {
					resolve({
						source: picture,
						w: picture.naturalWidth,
						h: picture.naturalHeight,
						close: function () {
							URL.revokeObjectURL(objectUrl);
						},
					});
				};
				picture.onerror = function () {
					URL.revokeObjectURL(objectUrl);
					reject(new Error('decode'));
				};
				picture.src = objectUrl;
			});
		}

		function decodeOriented(file) {
			if (!window.createImageBitmap) return decodeViaImgTag(file);
			// imageOrientation 'from-image' applies the EXIF rotation tag. Phones store an upright
			// photo as landscape pixels plus that tag, and the canvas drops EXIF, so ignoring it
			// here would leave the image on its side for good. (The canvas also drops GPS data,
			// which is welcome when a note gets shared.)
			function viaBitmap(options) {
				return window.createImageBitmap(file, options).then(function (bitmap) {
					return {
						source: bitmap,
						w: bitmap.width,
						h: bitmap.height,
						close: function () {
							try {
								bitmap.close();
							} catch (err) {}
						},
					};
				});
			}
			return viaBitmap({ imageOrientation: 'from-image' })
				.catch(function () {
					return viaBitmap();
				})
				.catch(function () {
					return decodeViaImgTag(file);
				});
		}

		function canvasBlob(canvas, type, quality) {
			return new Promise(function (resolve) {
				if (!canvas.toBlob) return resolve(null);
				canvas.toBlob(resolve, type, quality);
			});
		}

		// Resolves to { blob, ext, original } (original = the untouched file is used), or to
		// { heic: true } / { unsupported: true } when the image cannot go in.
		function shrinkImage(file) {
			// null: the original may not be stored as is, only a re-encoded copy can go up.
			var storedExt = storableExt(file.type, file.name);
			var keepOriginal = { blob: file, ext: storedExt, original: true };
			if (skipCompress(file.type, file.name)) {
				return Promise.resolve({ blob: file, ext: '.gif', original: true });
			}
			return decodeOriented(file)
				.then(function (decoded) {
					var box = fitBox(decoded.w, decoded.h, MAX_EDGE);
					var canvas = document.createElement('canvas');
					canvas.width = box.w;
					canvas.height = box.h;
					canvas.getContext('2d').drawImage(decoded.source, 0, 0, box.w, box.h);
					decoded.close();
					return canvasBlob(canvas, 'image/webp', QUALITY).then(function (blob) {
						if (!blob) return storedExt ? keepOriginal : { unsupported: true };
						// Without webp support the browser quietly hands back a png, so the
						// extension follows the blob's real type, never the requested one.
						var ext = extForType(blob.type, '') || '.webp';
						// An original that may not be stored as is (HEIC...) always goes re-encoded.
						if (storedExt && pickSmaller(file.size, blob.size, box.resized) === 'original') {
							return keepOriginal;
						}
						return { blob: blob, ext: ext, original: false };
					});
				})
				.catch(function () {
					// Not decodable. HEIC is refused (see isHeic); anything else goes up untouched
					// only with a storable extension, otherwise not at all.
					if (isHeic(file.type, file.name)) return { heic: true };
					if (!storedExt) return { unsupported: true };
					return keepOriginal;
				});
		}

		// ---- upload

		function uploadToImages(blob, name) {
			var form = new FormData();
			form.append('file', blob, name);
			form.append('brain', brainName());
			form.append('folder', 'images'); // the server resolves the real folder
			return fetch('/files/upload', { method: 'POST', body: form })
				.then(function (response) {
					return response.json().catch(function () {
						return {};
					});
				})
				.then(function (reply) {
					if (reply && reply.ok && reply.path) return reply.path;
					throw new Error((reply && reply.error) || tw('nimg.upload_failed'));
				});
		}

		// ---- placing the link

		// For the rendered pane use exactly the markup mdToHtml makes for ![[..]], so the
		// turndown rule "wikiimg" turns it back into the same ![[..]] on save.
		function embedMarkup(path) {
			var holder = document.createElement('div');
			holder.innerHTML = window.mdToHtml ? window.mdToHtml('![[' + path + ']]') : '';
			// mdToHtml wraps the image in a <p>; dropping a whole <p> mid-paragraph would split it.
			var only = holder.children.length === 1 ? holder.firstElementChild : null;
			var markup = only && only.tagName === 'P' ? only.innerHTML : holder.innerHTML;
			return markup || null;
		}

		// Kept self-contained (only document, window, Event and embedMarkup) so a test can run it
		// on its own.
		function placeLink(ctx, path) {
			if (!ctx) return false;
			var inSource = ctx.mode() === 'source';
			// The upload took a while. If the note was closed or another opened meanwhile, the
			// editor was rebuilt and this element is detached: give up so the link cannot land
			// in a different note, and report no success.
			var target = inSource ? ctx.ta : ctx.wys;
			if (!target || !target.isConnected) return false;

			if (inSource) {
				var link = '![[' + path + ']]';
				try {
					target.focus();
				} catch (err) {}
				var typed = false;
				try {
					typed = document.execCommand('insertText', false, link);
				} catch (err) {}
				if (!typed) {
					var from = target.selectionStart;
					var to = target.selectionEnd;
					target.value = target.value.slice(0, from) + link + target.value.slice(to);
					var caret = from + link.length;
					try {
						target.setSelectionRange(caret, caret);
					} catch (err) {}
					try {
						target.dispatchEvent(new Event('input', { bubbles: true }));
					} catch (err) {}
				}
				return true;
			}

			var html = embedMarkup(path);
			if (!html) return false;
			try {
				target.focus();
			} catch (err) {}
			// A toolbar click may have taken the caret out of the note; then put it at the end
			// so the image still lands somewhere.
			try {
				var selection = window.getSelection();
				var anchor = selection && selection.rangeCount ? selection.anchorNode : null;
				var inside = anchor && (anchor === target || target.contains(anchor));
				if (!inside) {
					var range = document.createRange();
					range.selectNodeContents(target);
					range.collapse(false);
					selection.removeAllRanges();
					selection.addRange(range);
				}
			} catch (err) {}
			try {
				document.execCommand('insertHTML', false, html + '&nbsp;');
			} catch (err) {
				return false;
			}
			// Trigger autosave now; otherwise closing the editor loses the link while the file
			// stays orphaned in images/.
			try {
				target.dispatchEvent(new Event('input', { bubbles: true }));
			} catch (err) {}
			return true;
		}

		// ---- one file, then many

		function addOne(ctx, file) {
			if (!isImage(file.type, file.name)) return Promise.resolve(false);
			if (file.size > MAX_MB * 1024 * 1024) {
				flash(tw('nimg.too_large', { mb: MAX_MB }), 'err');
				return Promise.resolve(false);
			}
			flash(tw('nimg.working'));
			return shrinkImage(file)
				.then(function (packed) {
					if (packed.heic) return refuse('nimg.heic');
					if (packed.unsupported) return refuse('nimg.unsupported');
					return uploadToImages(packed.blob, timestampName(new Date(), packed.ext)).then(
						function (path) {
							if (!placeLink(ctx, path)) throw new Error(tw('nimg.no_place'));
							var kb = Math.max(1, Math.round(packed.blob.size / 1024));
							flash(tw('nimg.done', { kb: kb }), 'ok');
							return true;
						},
					);
				})
				.catch(function (err) {
					flash(tw('nimg.failed', { error: (err && err.message) || '?' }), 'err');
					return false;
				});
		}

		function refuse(key) {
			flash(tw(key), 'err');
			return false;
		}

		function onlyImages(files) {
			return Array.prototype.filter.call(files, function (file) {
				return isImage(file.type, file.name);
			});
		}

		// One after another, so images land in the order picked and names stamped to the
		// second cannot collide inside one batch.
		function handleFiles(ctx, files) {
			var queue = onlyImages(files);
			if (!queue.length) return Promise.resolve(0);
			var placed = 0;
			return queue
				.reduce(function (previous, file) {
					return previous.then(function () {
						return addOne(ctx, file).then(function (ok) {
							if (ok) placed++;
						});
					});
				}, Promise.resolve())
				.then(function () {
					return placed;
				});
		}

		// ---- paste, drop, picker

		document.addEventListener(
			'paste',
			function (event) {
				var ctx = editorAt(event.target);
				var data = ctx && event.clipboardData;
				if (!data) return;
				var files = [];
				if (data.files && data.files.length) {
					files = Array.prototype.slice.call(data.files);
				} else if (data.items) {
					// Some Firefox versions leave data.files empty for a pasted screenshot.
					Array.prototype.forEach.call(data.items, function (item) {
						var file = item.kind === 'file' ? item.getAsFile() : null;
						if (file) files.push(file);
					});
				}
				var images = onlyImages(files);
				if (!images.length) return; // plain text: the editor pastes it as usual
				event.preventDefault();
				handleFiles(ctx, images);
			},
			true,
		);

		document.addEventListener('dragover', function (event) {
			if (!editorAt(event.target)) return;
			var data = event.dataTransfer;
			var carriesFiles =
				data && data.types && Array.prototype.indexOf.call(data.types, 'Files') >= 0;
			if (!carriesFiles) return;
			event.preventDefault();
			try {
				data.dropEffect = 'copy';
			} catch (err) {}
		});

		document.addEventListener(
			'drop',
			function (event) {
				var ctx = editorAt(event.target);
				var data = ctx && event.dataTransfer;
				if (!data || !data.files || !data.files.length) return;
				var images = onlyImages(data.files);
				if (!images.length) return;
				event.preventDefault();
				// Browsers differ on placing the caret at the drop point, so the image goes to
				// the current caret: click where it belongs, then drop.
				handleFiles(ctx, images);
			},
			true,
		);

		function chooseFiles(ctx) {
			var chooser = document.createElement('input');
			chooser.type = 'file';
			chooser.accept = 'image/*';
			chooser.multiple = true;
			chooser.style.display = 'none';
			document.body.appendChild(chooser);
			chooser.addEventListener('change', function () {
				var chosen = chooser.files;
				chooser.remove();
				if (chosen && chosen.length) handleFiles(ctx, chosen);
			});
			chooser.click();
		}

		// ---- resize grip
		// Chromium dropped its built-in image handles in contenteditable (Firefox still has them
		// through enableObjectResizing), so a floating grip of our own sits on the image.

		var grip = null;
		var hovered = null;
		var dragging = null;

		function noteImage(el) {
			if (!el || el.tagName !== 'IMG') return null;
			return el.closest && el.closest('.ne-wys') ? el : null;
		}

		function gripOff() {
			hovered = null;
			if (grip) grip.classList.remove('show');
		}

		function gripFollow() {
			if (!hovered || !hovered.isConnected) return gripOff();
			var rect = hovered.getBoundingClientRect();
			if (!rect.width && !rect.height) return gripOff();
			grip.style.left = rect.right - 7 + 'px';
			grip.style.top = rect.bottom - 7 + 'px';
			grip.classList.add('show');
		}

		function saveSize(img) {
			try {
				var pane = img.closest('.ne-wys');
				if (pane) fireInput(pane);
			} catch (err) {}
		}

		function resetSize(event) {
			// Double-click: back to the natural size (drops "|300") without editing by hand.
			event.preventDefault();
			if (!hovered) return;
			hovered.style.width = '';
			hovered.style.height = '';
			hovered.removeAttribute('data-img-size');
			saveSize(hovered);
			gripFollow();
		}

		function makeGrip() {
			grip = document.createElement('div');
			grip.className = 'ni-grip';
			grip.title = tw('nimg.resize_grip');
			document.body.appendChild(grip);
			grip.addEventListener('mousedown', beginDrag);
			grip.addEventListener('dblclick', resetSize);
		}

		function gripOn(img) {
			if (!grip) makeGrip();
			hovered = img;
			gripFollow();
		}

		function beginDrag(event) {
			if (!hovered) return;
			event.preventDefault();
			event.stopPropagation();
			var pane = hovered.closest('.ne-wys');
			dragging = {
				img: hovered,
				x: event.clientX,
				w: hovered.getBoundingClientRect().width,
				cap: pane ? pane.clientWidth - 28 : 0,
			};
			document.body.classList.add('ni-dragging');
			document.addEventListener('mousemove', followDrag, true);
			document.addEventListener('mouseup', finishDrag, true);
		}

		function followDrag(event) {
			if (!dragging) return;
			event.preventDefault();
			var width = dragWidth(dragging.w, event.clientX - dragging.x, dragging.cap);
			dragging.img.style.width = width + 'px';
			dragging.img.style.height = ''; // one side only, so the aspect ratio holds
			dragging.img.setAttribute('data-img-size', String(width));
			gripFollow();
		}

		function finishDrag() {
			document.removeEventListener('mousemove', followDrag, true);
			document.removeEventListener('mouseup', finishDrag, true);
			document.body.classList.remove('ni-dragging');
			if (dragging) saveSize(dragging.img); // new width -> autosave
			dragging = null;
			gripFollow();
		}

		document.addEventListener('mouseover', function (event) {
			if (dragging) return;
			var onGrip =
				grip && (event.target === grip || (grip.contains && grip.contains(event.target)));
			if (onGrip) return;
			var img = noteImage(event.target);
			if (img) gripOn(img);
			else if (hovered) gripOff();
		});
		// The grip is fixed-position, so scrolling moves the image away from it: redraw.
		window.addEventListener(
			'scroll',
			function () {
				if (hovered && !dragging) gripFollow();
			},
			true,
		);
		window.addEventListener('resize', function () {
			if (hovered) gripOff();
		});

		api.pickFiles = chooseFiles;
		api.handleFiles = handleFiles;
		window.NaotaNoteImages = api;
	}

	if (typeof document !== 'undefined') wireBrowser();
	if (typeof module !== 'undefined' && module.exports) module.exports = api;
})();
