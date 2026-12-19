/* Assistant avatars: the mascot's shape and colour library AND its editor, without touching the pet's own settings. */
(function () {
	'use strict';

	const t = (key) => (window.t ? window.t(key) : key);
	const ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
	const esc = (value) => String(value).replace(/[&<>"']/g, (ch) => ENTITIES[ch]);
	const pet = () => window.NaotaPet;
	const catalog = () => ({ shapes: pet().shapes(), palettes: pet().palettes() });

	// The classic "own property" test: the Object shorthand needs Safari 15.4+, and old iPhones still open the
	// dashboard (see the other WebKit guards in the repo). "__proto__" stays refused.
	const owns = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);

	// toneOf gives null for an unknown palette name (dashboard/pet.js), so every read of [0] needs a fallback: one
	// stray `data-palette` would otherwise throw in the middle of the theme redraw and stop the rest of it.
	const mainTone = (palette, color, fallback) => (pet().toneOf(palette, color) || [fallback])[0];
	const tone = (palette) => mainTone(palette, undefined, 'transparent');

	// A lowercase "#rrggbb", or "" when malformed. Declared here rather than borrowed from NaotaPet.hex: tests load
	// this file with a fake NaotaPet, and older pages lack that function.
	const hex = (value) =>
		/^#[0-9a-f]{6}$/i.test(String(value || '')) ? String(value).toLowerCase() : '';

	const EYES = ['den', 'trang'];

	// An uploaded picture (server/avatar_upload.py) is named by the server: content hash plus extension. Only that
	// shape is accepted, so a stray value in an assistant file can never become some other path.
	const TEN_ANH = /^[0-9a-f]{20}\.(png|jpg|webp|gif)$/;
	const isImageName = (value) => typeof value === 'string' && TEN_ANH.test(value);

	// Seed from the SLUG: every place drawing the same assistant gets the same number, and it survives redraws.
	// Used for the default shape and colour as well as for the blink rhythm.
	function seedOf(agent) {
		const slug = (agent && agent.slug) || '';
		let total = 0;
		for (const ch of slug) total += ch.codePointAt(0);
		return total;
	}

	// The entry of `table` at the seed's position, the default for an assistant that never chose one.
	const seededKey = (table, seed) => {
		const keys = Object.keys(table);
		return keys[seed % keys.length];
	};

	// The identity narrowed to the library. The newer keys (own colour, eye colour, eye size) appear only once they
	// have been chosen: an older assistant keeps the plain {shape, palette} shape and its eyes are worked out.
	function of(agent) {
		const { shapes, palettes } = catalog();
		const saved = (agent && agent.avatar) || {};
		const seed = seedOf(agent);
		const ownColor = saved.palette === 'custom' && hex(saved.color);
		const out = {
			shape: owns(shapes, saved.shape) ? saved.shape : seededKey(shapes, seed),
			palette:
				owns(palettes, saved.palette) || ownColor ? saved.palette : seededKey(palettes, seed),
		};
		if (ownColor) out.color = hex(saved.color);
		if (EYES.includes(saved.eye)) {
			out.eye = saved.eye;
		} else if (saved.eye === 'custom' && hex(saved.eyeColor)) {
			out.eye = 'custom';
			out.eyeColor = hex(saved.eyeColor);
		}
		const eyeSize = Number(saved.eyeSize);
		if (isFinite(eyeSize) && eyeSize >= 0.8 && eyeSize <= 1.5 && eyeSize !== 1) {
			out.eyeSize = Math.round(eyeSize * 100) / 100;
		}
		if (isImageName(saved.image)) out.image = saved.image;
		return out;
	}

	// Each assistant's own BLINK rhythm. All avatars once shared `animation: aa-blink 6s`, so a whole list blinked
	// IN UNISON and read as copies of one machine rather than different characters. The phase comes from the slug
	// seed, not Math.random(): true randomness would change everyone's rhythm on each redraw, and two places showing
	// the same assistant (a list row and the chat header) would blink out of step.
	function blinkTiming(agent) {
		const seed = seedOf(agent);
		// Delay 0 to 6 s (negative: starts mid-cycle), period 5 to 8.4 s.
		return { delay: -((seed * 7) % 61) / 10, period: 5 + ((seed * 13) % 34) / 10 };
	}

	const LUMA = [0.2126, 0.7152, 0.0722];

	// WCAG relative luminance of a colour code, used to pick eyes that stay readable on the body.
	function luminance(code) {
		if (!hex(code)) return 0.5;
		let sum = 0;
		code
			.slice(1)
			.match(/../g)
			.forEach((pair, i) => {
				const v = parseInt(pair, 16) / 255;
				const linear = v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4);
				sum += linear * LUMA[i];
			});
		return sum;
	}

	// White or black eyes, picked AT RANDOM between the two. Only the two cases that lose the face are blocked:
	// white eyes on a very light body (pearl, sunshine) and black eyes on a very dark one, where the eyes vanish and
	// the avatar becomes a blank blob.
	function randomEyes(palette, color) {
		const light = luminance(mainTone(palette, color, '#888888'));
		const eyes = EYES[Math.floor(Math.random() * EYES.length)];
		if (eyes === 'trang' && light > 0.55) return 'den';
		if (eyes === 'den' && light < 0.06) return 'trang';
		return eyes;
	}

	// Eyes WORKED OUT for an older assistant that never chose: the mascot portrait's own rule, so the picker marks the
	// colour actually showing instead of nothing.
	const derivedEyes = (identity) =>
		luminance(mainTone(identity.palette, identity.color, '#888888')) > 0.179 ? 'den' : 'trang';

	// Random: a shape, one of the BUILT-IN palettes (never an own colour), white or black eyes.
	function random() {
		const { shapes, palettes } = catalog();
		const anyKey = (table) => {
			const keys = Object.keys(table);
			return keys[Math.floor(Math.random() * keys.length)];
		};
		const palette = anyKey(palettes);
		const shape = anyKey(shapes);
		return { shape: shape, palette: palette, eye: randomEyes(palette) };
	}

	// Portrait options from an identity: only keys that are set, so an older assistant calls previewSvg as before.
	function portraitOptions(identity) {
		const options = {};
		if (identity.color) options.mau = identity.color;
		if (identity.eye) options.mat = identity.eye;
		if (identity.eyeColor) options.mauMat = identity.eyeColor;
		if (identity.eyeSize) options.coMat = identity.eyeSize;
		return options;
	}

	// Narrow the editor's full value (it always carries color, eyeColor and eyeSize) to what is worth saving.
	function compact(value) {
		const out = { shape: value.shape, palette: value.palette, eye: value.eye };
		if (isImageName(value.image)) out.image = value.image;
		if (value.palette === 'custom') out.color = value.color;
		if (value.eye === 'custom') out.eyeColor = value.eyeColor;
		if (value.eyeSize && Number(value.eyeSize) !== 1) out.eyeSize = Number(value.eyeSize);
		return out;
	}

	// The form fields for POST /agents (server/agent_avatar.py reads exactly these names back).
	function formFields(value) {
		const fields = {
			avatar_shape: value.shape,
			avatar_palette: value.palette,
			avatar_eye_size: String(value.eyeSize || 1),
		};
		if (value.palette === 'custom') fields.avatar_color = value.color;
		if (value.eye) fields.avatar_eye = value.eye;
		if (value.eye === 'custom') fields.avatar_eye_color = value.eyeColor;
		// Always sent: "none" removes the uploaded picture (back to the Naota face), a name uses that picture. Never an
		// empty string: FastAPI treats an empty form field as not sent, so the removal would not take.
		fields.avatar_image = isImageName(value.image) ? value.image : 'none';
		return fields;
	}

	// `opts.liec` turns the gaze. "trai_duoi" looks left and slightly down, for the large preview in the assistant
	// settings; left empty the gaze goes up and to the right, like the pet.
	const LIEC = { trai_duoi: { liecX: -16, liecY: 9 } };
	const DEFAULT_GAZE = { liecX: 16, liecY: -12 };
	// Centre of the portrait's viewBox.
	const PORTRAIT_CENTRE = 160;

	function svgOf(identity, opts) {
		const gaze = LIEC[(opts || {}).liec] || {};
		const svg = pet().previewSvg(
			identity.shape,
			identity.palette,
			Object.assign({}, gaze, portraitOptions(identity)),
		);
		return svg
			.replace('<ellipse', '<g class="aa-gaze"><g class="aa-eyes"><ellipse')
			.replace('</svg>', '</g></g></svg>');
	}

	function html(agent, size = 40, state = 'idle', opts) {
		const identity = of(agent);
		const sizeStyle = 'style="--avatar-size:' + Number(size) + 'px';
		// An uploaded picture replaces the Naota face EVERYWHERE an assistant is drawn (lists, chat header, a team's
		// collage). It has no eyes to blink or turn, so none of those variables; the has-img class makes the theme
		// redraw skip it.
		if (identity.image) {
			return (
				'<span class="agent-avatar has-img" data-state="' +
				esc(state) +
				'" ' +
				sizeStyle +
				'">' +
				'<img src="/avatars/' +
				esc(identity.image) +
				'" alt="" loading="lazy" decoding="async" draggable="false"></span>'
			);
		}
		const options = opts || {};
		const timing = blinkTiming(agent);
		// The BLINK must squeeze around the eyes themselves: squeezing around a point off to the side makes the eyes
		// slide while they close. Coordinates are in the portrait's viewBox.
		const gaze = LIEC[options.liec] || DEFAULT_GAZE;
		// shape and palette pass through esc() too: of() already narrowed them, but html() is PUBLIC on
		// window.NaotaAvatar and another caller may hand it any string.
		const dataAttr = (name, value) => (value ? ' data-' + name + '="' + esc(value) + '"' : '');
		return (
			'<span class="agent-avatar" data-shape="' +
			esc(identity.shape) +
			'" data-palette="' +
			esc(identity.palette) +
			'"' +
			dataAttr('color', identity.color) +
			dataAttr('eye', identity.eye) +
			dataAttr('eye-color', identity.eyeColor) +
			dataAttr('eye-size', identity.eyeSize) +
			' data-state="' +
			esc(state) +
			'" ' +
			sizeStyle +
			';--aa-blink-delay:' +
			timing.delay +
			's;--aa-blink-dur:' +
			timing.period +
			's' +
			';--aa-eye-x:' +
			(PORTRAIT_CENTRE + gaze.liecX) +
			'px;--aa-eye-y:' +
			(PORTRAIT_CENTRE + gaze.liecY) +
			'px">' +
			svgOf(identity, options) +
			'</span>'
		);
	}

	// The avatar picker in the assistant settings. It IS the mascot page's editor (NaotaPet.editorHtml/editorBind):
	// shape, palette plus own colour, white / black / own eye colour, eye-size slider. Only the body-size slider is
	// left out, since the drawing spot decides an avatar's size. `opts.title()`: the zoom view's title.
	function picker(host, initial, onChange, opts) {
		let value = initial || random();
		// An older assistant without an eye colour shows worked-out eyes: mark exactly those.
		if (!value.eye) value = { ...value, eye: derivedEyes(value) };
		const editor = pet();
		const announce = () => onChange({ ...value });
		const title = () => {
			const read = opts && typeof opts.title === 'function' ? opts.title() : '';
			return String(read || '').trim();
		};
		// Only an uploaded picture opens whole (zoom); the drawn face has nothing more to show.
		const previewHtml = () => {
			const face = html({ avatar: value }, 100, 'idle', { liec: 'trai_duoi' });
			return value.image ? zoomButtonHtml(face) : face;
		};
		const redrawPreview = () => {
			const box = host.querySelector('.aa-preview');
			if (box) box.innerHTML = previewHtml();
		};
		host.onclick = (e) => {
			const onZoom = e.target.closest && e.target.closest('[data-aa-zoom]');
			if (onZoom && value.image) zoom(value.image, title());
		};
		function draw(openOptions) {
			host.innerHTML =
				'<div class="aa-preview">' +
				previewHtml() +
				'</div>' +
				uploadRowHtml(!!value.image) +
				'<details class="aa-options"' +
				(openOptions ? ' open' : '') +
				'><summary>' +
				esc(t('ws.avatar_change')) +
				'</summary>' +
				'<div class="aa-editor pet-editor">' +
				(editor.editorHtml ? editor.editorHtml(value, {}) : '') +
				'</div>' +
				'<button type="button" class="ws-btn" data-random>' +
				esc(t('ws.avatar_random')) +
				'</button></details>';
			if (editor.editorBind) {
				editor.editorBind(
					host.querySelector('.aa-editor'),
					value,
					(patch, _size, look) => {
						value = compact(look || { ...value, ...patch });
						redrawPreview();
						announce();
					},
					{},
				);
			}
			host.querySelector('[data-random]').onclick = () => {
				value = random();
				draw(true);
				host.querySelector('[data-random]').focus();
				announce();
			};
			bindUpload(host, (image) => {
				// With a picture the Naota face stays underneath (removing the picture returns to exactly that face).
				// Removing it drops the image key.
				value = image ? { ...value, image: image } : compact({ ...value, image: '' });
				draw(false);
				announce();
			});
		}
		draw(false);
		announce();
	}

	document.addEventListener('pointermove', (e) => {
		const preview = e.target.closest && e.target.closest('.aa-preview');
		if (!preview || window.matchMedia('(prefers-reduced-motion: reduce)').matches) return;
		const box = preview.getBoundingClientRect();
		const gaze = preview.querySelector('.aa-gaze');
		if (!gaze) return;
		const dx = ((e.clientX - box.left) / box.width) * 16 - 8;
		const dy = ((e.clientY - box.top) / box.height) * 12 - 6;
		gaze.style.transform = 'translate(' + dx + 'px,' + dy + 'px)';
	});

	// The identity a drawn avatar carries in its data-* attributes.
	function identityFromDataset(data) {
		const identity = { shape: data.shape, palette: data.palette };
		if (data.color) identity.color = data.color;
		if (data.eye) identity.eye = data.eye;
		if (data.eyeColor) identity.eyeColor = data.eyeColor;
		if (data.eyeSize) identity.eyeSize = Number(data.eyeSize);
		return identity;
	}

	window.addEventListener('naota-theme-change', () => {
		// Redraw in the new tone but KEEP each box's gaze: the large preview (.aa-preview) looks left and down, every
		// other avatar up and to the right. Where the avatar sits tells which, so no extra attribute is needed.
		document.querySelectorAll('.agent-avatar').forEach((el) => {
			// An uploaded picture has no drawing to recolour.
			if (el.classList && el.classList.contains('has-img')) return;
			const inPreview = el.closest && el.closest('.aa-preview');
			el.innerHTML = svgOf(identityFromDataset(el.dataset), inPreview ? { liec: 'trai_duoi' } : {});
		});
		document.querySelectorAll('.aa-colors [data-palette]').forEach((swatch) => {
			swatch.style.setProperty('--swatch', tone(swatch.dataset.palette));
		});
	});

	// ----- The owner's own picture -----
	// The upload itself (frame, square, large copy) is the lazy group "avatarupload" (avatar-upload.js), kept out of
	// the start-up code. Resolves to the picture's name; Cancel rejects with Error("cancel"). `onUploading()` runs
	// just before the network step.
	const isCancel = (e) => !!e && e.message === 'cancel';
	const uploadFailed = () => new Error(t('ws.avatar_upload_fail'));

	function uploadImage(file, onUploading) {
		const send = () => window.NaotaAvatarUpload.upload(file, onUploading);
		if (window.NaotaAvatarUpload) return send();
		const lazy = window.NaotaNapCham;
		if (!lazy) return Promise.reject(uploadFailed());
		return lazy.cho('avatarupload').then(() => {
			if (!window.NaotaAvatarUpload) throw uploadFailed();
			return send();
		});
	}

	// The "Upload picture" / "Use the Naota face" row, shared by assistants and teams. `hasImage`: an uploaded
	// picture is in use.
	function uploadRowHtml(hasImage, labelNaota) {
		const icon = typeof window.ic === 'function' ? window.ic('image') : '';
		const backToFace = hasImage
			? '<button type="button" class="ws-btn" data-aa-unimg>' +
				esc(labelNaota || t('ws.avatar_use_naota')) +
				'</button>'
			: '';
		return (
			'<div class="aa-upload"><button type="button" class="ws-btn" data-aa-upload>' +
			icon +
			esc(t('ws.avatar_upload')) +
			'</button>' +
			backToFace +
			'<input type="file" accept="image/png,image/jpeg,image/webp,image/gif" data-aa-file hidden></div>' +
			'<div class="aa-upload-msg" role="status" aria-live="polite"></div>'
		);
	}

	// Message for a failed upload: the reason when there is a readable one, the generic line otherwise.
	const failureText = (e) => {
		const reason = e && e.message;
		return reason && reason !== 'decode' && reason !== 'encode'
			? reason
			: t('ws.avatar_upload_fail');
	};

	// Wire the row above. onPick(name) once an upload finishes, onPick("") for going back to the default face.
	function bindUpload(host, onPick) {
		const uploadBtn = host.querySelector('[data-aa-upload]');
		const input = host.querySelector('[data-aa-file]');
		const status = host.querySelector('.aa-upload-msg');
		const backBtn = host.querySelector('[data-aa-unimg]');
		if (!uploadBtn || !input) return;
		const say = (text, isError) => {
			if (!status) return;
			status.textContent = text;
			if (isError) status.classList.add('loi');
		};
		uploadBtn.onclick = () => input.click();
		if (backBtn) backBtn.onclick = () => onPick('');
		input.onchange = async () => {
			const file = input.files && input.files[0];
			input.value = '';
			if (!file) return;
			uploadBtn.disabled = true;
			say('');
			if (status) status.classList.remove('loi');
			try {
				const name = await uploadImage(file, () => say(t('ws.avatar_uploading')));
				onPick(name);
			} catch (e) {
				uploadBtn.disabled = false;
				// Cancelling the frame is not a failure: nothing to say.
				if (isCancel(e)) {
					say('');
					return;
				}
				say(failureText(e), true);
			}
		};
	}

	// Zoom view: an uploaded avatar opens whole in the chat's picture viewer (avatar-upload.js).
	function zoomButtonHtml(inner) {
		const tip = esc(t('ws.avatar_zoom'));
		return (
			'<button type="button" class="aa-zoom" data-aa-zoom title="' +
			tip +
			'" aria-label="' +
			tip +
			'">' +
			inner +
			'</button>'
		);
	}

	function zoom(image, title) {
		const lazy = window.NaotaNapCham;
		if (!isImageName(image) || !lazy) return;
		lazy.goi('avatarupload', () => window.NaotaAvatarUpload.zoom(image, title)).catch(() => {});
	}

	window.NaotaAvatar = {
		of,
		random,
		html,
		picker,
		formFields,
		uploadImage,
		uploadRowHtml,
		bindUpload,
		zoom,
		zoomButtonHtml,
		isCancel,
	};
})();
