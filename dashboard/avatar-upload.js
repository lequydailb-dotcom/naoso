/* avatar-upload.js - uploading an avatar picture (lazy group "avatarupload").

   Split from agent-avatar.js, which every page loads at start-up just to draw avatars. This part is only needed once
   the owner picks a picture: NaotaAvatar.uploadImage loads the group, then calls NaotaAvatarUpload.upload. It holds
   the dialog that fits the picture to the round frame, the 256px square cut from that frame, the large uncropped copy
   used by the zoom view, and the POST itself. */
(function () {
	'use strict';
	const t = (key) => (window.t ? window.t(key) : key);
	const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (text) => String(text).replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);
	// The name the server gives a stored picture: a hash plus the type. agent-avatar.js and
	// server/avatar_upload.py use the same rule.
	const STORED_NAME = /^[0-9a-f]{20}\.(png|jpg|webp|gif)$/;
	const isStoredImage = (name) => typeof name === 'string' && STORED_NAME.test(name);

	const AVATAR_EDGE = 256; // the saved avatar is at most this square
	const FULL_EDGE = 2048; // long side of the copy kept for the zoom view
	const PREVIEW_EDGE = 1600; // long side of the picture drawn inside the frame dialog
	const ZOOM_MAX = 5;
	const ZOOM_STEP = 1.25;

	function makeCanvas(width, height) {
		const canvas = document.createElement('canvas');
		canvas.width = width;
		canvas.height = height;
		return canvas;
	}

	// A canvas holding the picture scaled so its long side is at most `edge` (never enlarged).
	function scaledCanvas(img, edge) {
		const w = img.naturalWidth,
			h = img.naturalHeight;
		const scale = Math.min(1, edge / Math.max(w, h));
		const canvas = makeCanvas(
			Math.max(1, Math.round(w * scale)),
			Math.max(1, Math.round(h * scale)),
		);
		const paint = canvas.getContext('2d');
		paint.drawImage(img, 0, 0, canvas.width, canvas.height);
		return { canvas, paint };
	}

	// Load the chosen file as an image. A file the browser cannot draw (no size) is an error "decode".
	function decodeImage(file) {
		return new Promise((resolve, reject) => {
			const url = URL.createObjectURL(file);
			const img = new Image();
			const failed = () => reject(new Error('decode'));
			img.onload = () => {
				URL.revokeObjectURL(url);
				if (img.naturalWidth && img.naturalHeight) resolve(img);
				else failed();
			};
			img.onerror = () => {
				URL.revokeObjectURL(url);
				failed();
			};
			img.src = url;
		});
	}

	// The avatar itself is cut and shrunk here in the browser before it is sent: a 5-10MB phone photo becomes a few
	// dozen KB, the EXIF data (where it was taken) is gone, and the server never has to touch the image.
	// `frame` is the square the owner fitted under the round frame ({sx, sy, size} in picture pixels, see
	// chooseFrame); without one, the middle square is used. Resolves the blob.
	function squareThumb(img, frame) {
		return new Promise((resolve, reject) => {
			const w = img.naturalWidth,
				h = img.naturalHeight;
			const side = Math.min(w, h);
			const cut = frame || { sx: (w - side) / 2, sy: (h - side) / 2, size: side };
			const edge = Math.max(1, Math.round(Math.min(AVATAR_EDGE, cut.size)));
			const canvas = makeCanvas(edge, edge);
			canvas.getContext('2d').drawImage(img, cut.sx, cut.sy, cut.size, cut.size, 0, 0, edge, edge);
			// A browser that cannot write WEBP (old Safari) hands back PNG instead. The server looks at the bytes, not the
			// asked-for type, so that is still fine.
			canvas.toBlob(
				(blob) => (blob ? resolve(blob) : reject(new Error('encode'))),
				'image/webp',
				0.9,
			);
		});
	}

	// The whole picture for the zoom view: uncropped, at most FULL_EDGE px on its long side, and redrawn so the EXIF is
	// gone as on the avatar. WEBP where the browser can write it; otherwise JPEG on a white ground, because a PNG of a
	// photo this size runs to several MB. Resolves null rather than failing the upload.
	function fullCopy(img) {
		return new Promise((resolve) => {
			try {
				const { canvas, paint } = scaledCanvas(img, FULL_EDGE);
				canvas.toBlob(
					(webp) => {
						if (webp && webp.type === 'image/webp') {
							resolve(webp);
							return;
						}
						// JPEG has no transparency: paint white behind what is already drawn.
						paint.globalCompositeOperation = 'destination-over';
						paint.fillStyle = '#fff';
						paint.fillRect(0, 0, canvas.width, canvas.height);
						canvas.toBlob((jpeg) => resolve(jpeg || null), 'image/jpeg', 0.9);
					},
					'image/webp',
					0.9,
				);
			} catch (err) {
				resolve(null);
			}
		});
	}

	// Pick a file's picture, let the owner frame it, then send both copies. Resolves the stored picture name.
	// `onUploading` (optional) runs once the frame is chosen, just before the network step, so the caller can show
	// "Uploading". Cancel in the frame dialog rejects Error("cancel"), and the caller only restores its button
	// (NaotaAvatar.isCancel).
	async function uploadImage(file, onUploading) {
		const img = await decodeImage(file);
		const frame = await chooseFrame(img);
		if (typeof onUploading === 'function') onUploading();
		const avatar = await squareThumb(img, frame);
		const large = await fullCopy(img);
		const form = new FormData();
		form.append('file', avatar, 'avatar.webp');
		if (large) form.append('full', large, large.type === 'image/webp' ? 'full.webp' : 'full.jpg');
		const response = await fetch('/avatars/upload', { method: 'POST', body: form });
		const answer = await response.json().catch(() => ({}));
		if (response.ok && answer.ok && isStoredImage(answer.image)) return answer.image;
		throw new Error(answer.error || t('ws.avatar_upload_fail'));
	}

	// ---------- Fitting the picture to the frame ----------
	// After a picture is picked, a dialog shows it under the round frame. Drag to move it; zoom with the slider, the -/+
	// buttons, the mouse wheel, two fingers or the keys (arrows move, +/- zoom, Enter keeps, Esc cancels). The avatar is
	// the square under the frame, while the large copy for the zoom view stays the whole picture.
	// At zoom 1 the picture's short side just fills the frame and zoom stops at ZOOM_MAX, so the frame is never partly
	// empty. The state is the frame's centre in the picture's own pixels plus the zoom, which keeps the framing when a
	// phone turns. Resolves {sx, sy, size} in picture pixels; Cancel or Esc rejects Error("cancel").

	// Geometry for a picture w x h shown on a square stage `stage` px wide, with state {z, cx, cy}:
	// z the zoom clamped to [1, ZOOM_MAX], k screen px per picture px, v the picture px the frame covers, (cx, cy) the
	// frame centre kept inside the picture, (x, y) where the picture's top-left corner lands on the stage.
	function frameMath(w, h, stage, st) {
		const short = Math.min(w, h);
		const z = Math.min(ZOOM_MAX, Math.max(1, st.z));
		const k = (stage / short) * z;
		const v = short / z;
		const half = v / 2;
		const cx = Math.min(w - half, Math.max(half, st.cx));
		const cy = Math.min(h - half, Math.max(half, st.cy));
		return { z, k, v, cx, cy, x: stage / 2 - cx * k, y: stage / 2 - cy * k };
	}

	function frameDialogHtml(icon) {
		const label = (key) => esc(t(key));
		const zoomButton = (act, key, iconName) =>
			'<button type="button" class="ws-btn" data-crop="' +
			act +
			'" title="' +
			label(key) +
			'" aria-label="' +
			label(key) +
			'">' +
			icon(iconName) +
			'</button>';
		return [
			'<div class="aa-crop-card" tabindex="-1">',
			'<div class="aa-crop-title">' + label('ws.crop_title') + '</div>',
			'<div class="aa-crop-stage" tabindex="0" aria-label="' +
				label('ws.crop_hint') +
				'"><span class="aa-crop-ring"></span></div>',
			'<p class="aa-crop-hint">' + label('ws.crop_hint') + '</p>',
			'<div class="aa-crop-zoom">',
			zoomButton('out', 'ws.crop_zoom_out', 'minus'),
			'<input type="range" min="1" max="' +
				ZOOM_MAX +
				'" step="0.01" value="1" aria-label="' +
				label('ws.crop_zoom') +
				'">',
			zoomButton('in', 'ws.crop_zoom_in', 'plus'),
			'</div>',
			'<div class="aa-crop-acts">',
			'<button type="button" class="ws-btn" data-crop="cancel">' +
				label('common.cancel') +
				'</button>',
			'<button type="button" class="ws-btn primary" data-crop="ok">' +
				label('ws.crop_ok') +
				'</button>',
			'</div>',
			'</div>',
		].join('');
	}

	function chooseFrame(img) {
		return new Promise((resolve, reject) => {
			const w = img.naturalWidth,
				h = img.naturalHeight;
			const icon = (name) =>
				typeof window.ic === 'function' ? window.ic(name) : name === 'plus' ? '+' : '-';
			const dialog = document.createElement('div');
			dialog.className = 'aa-crop';
			dialog.setAttribute('role', 'dialog');
			dialog.setAttribute('aria-modal', 'true');
			dialog.setAttribute('aria-label', t('ws.crop_title'));
			dialog.innerHTML = frameDialogHtml(icon);
			const stage = dialog.querySelector('.aa-crop-stage');
			const slider = dialog.querySelector('input[type="range"]');
			// The picture is shown through a canvas drawn the same way as the saved avatar, so the frame shows exactly what
			// is kept (same EXIF rotation) and a 50MP photo is never laid out at full size.
			const preview = scaledCanvas(img, PREVIEW_EDGE).canvas;
			stage.insertBefore(preview, stage.firstChild);

			let state = { z: 1, cx: w / 2, cy: h / 2 };
			const stageSize = () => stage.clientWidth || 300;
			const geometry = (size) => frameMath(w, h, size === undefined ? stageSize() : size, state);

			function draw() {
				const g = geometry();
				state = { z: g.z, cx: g.cx, cy: g.cy };
				preview.style.width = w * g.k + 'px';
				preview.style.height = h * g.k + 'px';
				preview.style.transform = 'translate(' + g.x + 'px,' + g.y + 'px)';
				slider.value = String(g.z);
			}
			// Move the picture by (dx, dy) screen px: the frame centre moves the other way.
			function moveBy(dx, dy) {
				const g = geometry();
				state = { z: g.z, cx: g.cx - dx / g.k, cy: g.cy - dy / g.k };
				draw();
			}
			// Zoom to `z` while the picture point under stage position (px, py) stays put (the frame centre by default).
			function zoomTo(z, px, py) {
				const size = stageSize();
				const before = geometry(size);
				const centre = size / 2;
				const ox = (px === undefined ? centre : px) - centre;
				const oy = (py === undefined ? centre : py) - centre;
				const anchorX = before.cx + ox / before.k;
				const anchorY = before.cy + oy / before.k;
				const after = frameMath(w, h, size, { z, cx: before.cx, cy: before.cy });
				state = { z: after.z, cx: anchorX - ox / after.k, cy: anchorY - oy / after.k };
				draw();
			}

			// ----- pointers: one finger drags, two fingers pinch -----
			const onStage = (e) => {
				const box = stage.getBoundingClientRect();
				return { x: e.clientX - box.left, y: e.clientY - box.top };
			};
			const touching = new Map();
			let lastPinch = null;
			const pinch = () => {
				const [a, b] = Array.from(touching.values());
				return { d: Math.hypot(a.x - b.x, a.y - b.y), x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
			};
			const twoFingers = () => (touching.size === 2 ? pinch() : null);
			stage.addEventListener('pointerdown', (e) => {
				touching.set(e.pointerId, onStage(e));
				try {
					stage.setPointerCapture(e.pointerId);
				} catch (err) {}
				lastPinch = twoFingers();
				e.preventDefault();
			});
			stage.addEventListener('pointermove', (e) => {
				if (!touching.has(e.pointerId)) return;
				const from = touching.get(e.pointerId);
				const to = onStage(e);
				touching.set(e.pointerId, to);
				if (touching.size === 1) {
					moveBy(to.x - from.x, to.y - from.y);
					return;
				}
				if (touching.size !== 2) return;
				const now = pinch();
				if (lastPinch && lastPinch.d > 0) {
					zoomTo((state.z * now.d) / lastPinch.d, now.x, now.y);
					moveBy(now.x - lastPinch.x, now.y - lastPinch.y);
				}
				lastPinch = now;
			});
			const release = (e) => {
				touching.delete(e.pointerId);
				lastPinch = twoFingers();
			};
			stage.addEventListener('pointerup', release);
			stage.addEventListener('pointercancel', release);
			stage.addEventListener(
				'wheel',
				(e) => {
					e.preventDefault();
					const at = onStage(e);
					zoomTo(state.z * Math.exp(-e.deltaY * 0.002), at.x, at.y);
				},
				{ passive: false },
			);
			slider.addEventListener('input', () => zoomTo(Number(slider.value)));

			// ----- closing -----
			const focusedBefore = document.activeElement;
			const onResize = () => draw();
			// The phone's Back button closes the dialog instead of leaving the page, like the picture viewer
			// (chat-render.js). `historyEntry` is true while the entry pushed for that is still on the stack.
			let historyEntry = false;
			const onBack = () => {
				historyEntry = false;
				finish(null);
			};
			function finish(square) {
				window.removeEventListener('resize', onResize);
				window.removeEventListener('popstate', onBack);
				document.removeEventListener('keydown', onKey, true);
				if (historyEntry) {
					historyEntry = false;
					try {
						history.back();
					} catch (err) {}
				}
				dialog.remove();
				document.body.classList.remove('aa-crop-open');
				try {
					if (focusedBefore && focusedBefore.focus) focusedBefore.focus();
				} catch (err) {}
				if (square) resolve(square);
				else reject(new Error('cancel'));
			}
			const keepFrame = () => {
				const g = geometry();
				finish({ sx: g.cx - g.v / 2, sy: g.cy - g.v / 2, size: g.v });
			};
			const zoomIn = () => zoomTo(state.z * ZOOM_STEP);
			const zoomOut = () => zoomTo(state.z / ZOOM_STEP);
			dialog.addEventListener('click', (e) => {
				const button = e.target.closest && e.target.closest('[data-crop]');
				// A tap beside the card leaves it open: a slip of the finger must not throw the framing away.
				if (!button) return;
				const act = button.getAttribute('data-crop');
				if (act === 'in') zoomIn();
				else if (act === 'out') zoomOut();
				else if (act === 'ok') keepFrame();
				else finish(null);
			});

			// Tab cycles through the stage and the dialog's controls only, so the form behind stays out of reach.
			function cycleFocus(backwards) {
				const stops = [stage].concat(Array.from(dialog.querySelectorAll('button, input')));
				const at = stops.indexOf(document.activeElement);
				let next;
				if (backwards) next = at <= 0 ? stops.length - 1 : at - 1;
				else next = at < 0 || at === stops.length - 1 ? 0 : at + 1;
				stops[next].focus();
			}
			// Keys the stage understands besides the arrows.
			const stageKeys = new Map([
				['+', zoomIn],
				['=', zoomIn],
				['-', zoomOut],
				['Enter', keepFrame],
			]);
			// Listened on the document, not the dialog: a click on the title moves focus to the page and Esc must still
			// cancel. Each key handled here is stopped so a page behind (the assistant editor) does not react as well.
			function onKey(e) {
				if (e.key === 'Escape') {
					e.preventDefault();
					e.stopPropagation();
					finish(null);
					return;
				}
				if (e.key === 'Tab') {
					e.stopPropagation();
					e.preventDefault();
					cycleFocus(e.shiftKey);
					return;
				}
				if (e.target !== stage) return;
				const step = e.shiftKey ? 40 : 10;
				const arrows = {
					ArrowLeft: [step, 0],
					ArrowRight: [-step, 0],
					ArrowUp: [0, step],
					ArrowDown: [0, -step],
				};
				const arrow = arrows[e.key];
				const action = arrow ? () => moveBy(arrow[0], arrow[1]) : stageKeys.get(e.key);
				if (!action) return;
				e.preventDefault();
				action();
			}
			document.addEventListener('keydown', onKey, true);
			window.addEventListener('resize', onResize);
			try {
				history.pushState({ aacrop: 1 }, '');
				historyEntry = true;
			} catch (err) {}
			window.addEventListener('popstate', onBack);
			document.body.appendChild(dialog);
			document.body.classList.add('aa-crop-open');
			draw();
			stage.focus();
		});
	}

	// ---------- Zoom view ----------
	// Tapping an uploaded avatar in the settings panel (NaotaAvatar.zoom) opens it whole in the chat's picture viewer
	// (chat-render.js: pinch, drag, download). The large copy is shown when the store has one. An avatar uploaded
	// before large copies existed only has its 256px square, so that one opens with a note on how to get the whole
	// picture.
	function zoom(image, title) {
		if (!isStoredImage(image) || !window.NaotaLightbox) return;
		const caption = title || '';
		const large = '/avatars/full/' + image;
		const probe = new Image();
		probe.onload = () => window.NaotaLightbox.open(large, caption, null, 0);
		probe.onerror = () =>
			window.NaotaLightbox.open('/avatars/' + image, caption, null, 0, {
				note: t('ws.avatar_zoom_small'),
			});
		probe.src = large;
	}

	window.NaotaAvatarUpload = { upload: uploadImage, chooseFrame, frameMath, zoom };
})();
