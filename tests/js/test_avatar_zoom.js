/* Avatar pictures the owner uploads: the picture is fitted to the round frame before it is
   saved, and tapping a saved picture in the agent or team settings shows it in full.

       node tests/js/test_avatar_zoom.js

   What is pinned down:
   0. The frame dialog. Zoom starts at the size where the picture covers the frame and stops at
      ZOOM_MAX, the frame can never slide off the picture, zooming keeps the point under the
      pointer in place, and the square that gets saved is exactly the one the frame showed.
      Cancel or Esc rejects with "cancel" and nothing is uploaded.
   1. The upload carries the 256px square of the chosen frame AND the whole picture (`full`),
      uncropped, at most 2048px on its long side, as WEBP or JPEG (never a multi-MB PNG).
   2. zoom() opens the large copy in the chat picture viewer; an avatar without one opens its
      small square with a note; a name that does not look like an avatar opens nothing.
   3. The settings panels turn only an uploaded picture into a zoom button, the viewer note is
      plain text, and the strings, styles and wiring exist. */
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.join(__dirname, '../..');
const readRepoFile = (relative) => fs.readFileSync(path.join(REPO, relative), 'utf8');
const AVATAR_SRC = readRepoFile('dashboard/agent-avatar.js');
const UPLOAD_SRC = readRepoFile('dashboard/avatar-upload.js');
const SAVED_NAME = 'a'.repeat(20) + '.webp';

// Store each handler by event type, the way the code under test registers them.
const handlerStore = (store) => (type, handler) => {
  store[type] = handler;
};

// The crop dialog only needs a 300px stage, a zoom range and two buttons for its handlers to run.
function makeCropDialog(doc, docHandlers) {
  const stage = {
    clientWidth: 300,
    h: {},
    firstChild: null,
    insertBefore() {},
    setPointerCapture() {},
    getBoundingClientRect: () => ({ left: 0, top: 0 }),
    focus() {
      doc.activeElement = stage;
    },
  };
  stage.addEventListener = handlerStore(stage.h);

  const zoomRange = { value: '1', h: {} };
  zoomRange.addEventListener = handlerStore(zoomRange.h);

  const dialog = { h: {}, removed: false, stage, range: zoomRange };
  const focusable = () => ({
    focus() {
      doc.activeElement = this;
    },
  });
  dialog.buttons = [focusable(), focusable()];
  dialog.setAttribute = () => {};
  dialog.remove = () => {
    dialog.removed = true;
  };
  dialog.querySelector = (selector) => (selector === '.aa-crop-stage' ? stage : zoomRange);
  dialog.querySelectorAll = () => dialog.buttons;
  dialog.addEventListener = handlerStore(dialog.h);
  dialog.press = (action) =>
    dialog.h.click({ target: { closest: () => ({ getAttribute: () => action }) } });
  dialog.key = (key, target, shiftKey) =>
    docHandlers.keydown({
      key,
      target: target || stage,
      shiftKey: !!shiftKey,
      preventDefault() {},
      stopPropagation() {
        dialog.stopped = (dialog.stopped || 0) + 1;
      },
    });
  return dialog;
}

// A canvas that records what was drawn and answers toBlob with the size and type it would write.
function makeCanvas(options) {
  const canvas = { style: {}, draws: [], fills: 0 };
  canvas.getContext = () => ({
    drawImage: (...args) => canvas.draws.push(args),
    fillRect: () => {
      canvas.fills++;
    },
  });
  canvas.toBlob = (done, type) => {
    const written = type === 'image/webp' && options.noWebp ? 'image/png' : type;
    done({ type: written, w: canvas.width, h: canvas.height });
  };
  return canvas;
}

// Run both avatar scripts in a fresh sandbox and hand back everything the fakes recorded.
function boot(options) {
  const settings = options || {};
  const rec = {
    appends: [],
    opens: [],
    probes: [],
    canvases: [],
    dialogs: [],
    lazyCalls: [],
    docH: {},
    winH: {},
    hist: [],
  };

  class FakeImage {
    get src() {
      return this._src;
    }
    set src(url) {
      this._src = url;
      if (!url.startsWith('blob:')) {
        rec.probes.push(this);
        return;
      }
      this.naturalWidth = settings.w || 3000;
      this.naturalHeight = settings.h || 4000;
      setTimeout(() => this.onload && this.onload(), 0);
    }
  }

  const doc = {
    activeElement: null,
    body: { appendChild() {}, classList: { add() {}, remove() {} } },
    addEventListener: (type, handler) => {
      rec.docH[type] = handler;
    },
    removeEventListener: (type) => {
      delete rec.docH[type];
    },
  };
  doc.createElement = (tag) => {
    if (tag !== 'div') {
      const canvas = makeCanvas(settings);
      rec.canvases.push(canvas);
      return canvas;
    }
    const dialog = makeCropDialog(doc, rec.docH);
    rec.dialogs.push(dialog);
    if (settings.onDialog) setTimeout(() => settings.onDialog(dialog), 0);
    return dialog;
  };

  const win = {
    t: (key) => key,
    addEventListener: (type, handler) => {
      rec.winH[type] = handler;
    },
    removeEventListener: (type) => {
      delete rec.winH[type];
    },
    NaotaPet: {
      shapes: () => ({ circle: 1 }),
      palettes: () => ({ jade: 1 }),
      previewSvg: () => '<svg><ellipse/></svg>',
      toneOf: () => ['#112233'],
    },
    NaotaLightbox: { open: (...args) => rec.opens.push(args) },
    // The "avatarupload" lazy group counts as loaded, so goi() runs the callback straight away,
    // which is what nap-cham.js does in that state.
    NaotaNapCham: {
      cho: () => Promise.resolve(true),
      goi: (group, run) => (rec.lazyCalls.push(group), Promise.resolve(run())),
    },
  };

  const sandbox = {
    window: win,
    document: doc,
    history: { pushState: () => rec.hist.push('push'), back: () => rec.hist.push('back') },
    URL: { createObjectURL: () => 'blob:1', revokeObjectURL() {} },
    Image: FakeImage,
    FormData: class {
      append(key, value, fileName) {
        rec.appends.push([key, value, fileName]);
      }
    },
    fetch: async () => ({ ok: true, json: async () => ({ ok: true, image: SAVED_NAME }) }),
    setTimeout,
    Promise,
    Math,
    String,
    Number,
    Object,
    Array,
    Error,
    RegExp,
    isFinite,
  };
  vm.createContext(sandbox);
  vm.runInContext(AVATAR_SRC, sandbox);
  vm.runInContext(UPLOAD_SRC, sandbox);
  return { ...rec, A: win.NaotaAvatar, U: win.NaotaAvatarUpload, doc };
}

const acceptFrameAtOnce = { onDialog: (dialog) => dialog.press('ok') };

async function rejectionOf(promise) {
  let caught = null;
  await promise.catch((error) => {
    caught = error;
  });
  return caught;
}

async function checkFrameDialog() {
  // Pure frame math first.
  let env = boot();
  const frame = env.U.frameMath;
  let fitted = frame(3000, 4000, 300, { z: 1, cx: 1500, cy: 2000 });
  assert.equal(fitted.v, 3000, 'zoom 1: the short side fills the frame');
  assert.equal(fitted.k, 0.1);
  assert.equal(
    frame(3000, 4000, 300, { z: 0.2, cx: 0, cy: 0 }).z,
    1,
    'CANARY: never below covering the frame',
  );
  assert.equal(frame(3000, 4000, 300, { z: 99, cx: 0, cy: 0 }).z, 5, 'never past ZOOM_MAX');
  fitted = frame(3000, 4000, 300, { z: 2, cx: -500, cy: 99999 });
  assert.deepEqual(
    [fitted.cx, fitted.cy],
    [750, 4000 - 750],
    'CANARY: the frame never leaves the picture',
  );

  // Zoom in one step, drag, then keep the frame.
  let progressCalls = 0;
  env = boot({
    onDialog: (dialog) => {
      const pointer = dialog.stage.h;
      dialog.press('in'); // 1.25x around the middle
      pointer.pointerdown({ pointerId: 1, clientX: 100, clientY: 100, preventDefault() {} });
      pointer.pointermove({ pointerId: 1, clientX: 130, clientY: 70 }); // 30 right, 30 up
      pointer.pointerup({ pointerId: 1 });
      dialog.press('ok');
    },
  });
  assert.equal(await env.A.uploadImage({}, () => progressCalls++), SAVED_NAME);
  assert.equal(progressCalls, 1, 'the uploading line comes after the frame is chosen');
  assert(env.dialogs[0].removed, 'the dialog closes');
  // At 1.25x, k is 0.125 and the frame spans 2400px of picture. The drag shifts the frame centre
  // from (1500, 2000) by (-240, +240).
  const keptSquare = env.canvases[1].draws[0];
  assert.deepEqual(
    keptSquare.slice(1, 5),
    [1260 - 1200, 2240 - 1200, 2400, 2400],
    'the square kept is what the frame showed',
  );
  assert.deepEqual(keptSquare.slice(5), [0, 0, 256, 256]);

  // Wheel zoom anchored at the top left corner of the stage.
  env = boot({
    onDialog: (dialog) => {
      dialog.stage.h.wheel({ deltaY: -400, clientX: 0, clientY: 0, preventDefault() {} });
      dialog.key('Enter');
    },
  });
  await env.A.uploadImage({});
  const wheelZoom = Math.exp(0.8);
  const visibleSide = 3000 / wheelZoom;
  const wheelDraw = env.canvases[1].draws[0];
  // That corner was over picture point (0, 500) before the zoom and is still over it after.
  const near = (actual, expected) => Math.abs(actual - expected) < 1e-6;
  assert(
    near(wheelDraw[1], 0) && near(wheelDraw[2], 500) && near(wheelDraw[3], visibleSide),
    'the wheel zooms around the pointer: the corner under it stays put',
  );

  for (const how of ['cancel', 'Escape']) {
    const dismiss = (dialog) => (how === 'cancel' ? dialog.press('cancel') : dialog.key('Escape'));
    env = boot({ onDialog: dismiss });
    const error = await rejectionOf(env.A.uploadImage({}));
    assert(env.A.isCancel(error), how + ' rejects "cancel"');
    assert.equal(env.appends.length, 0, how + ': nothing is uploaded');
  }

  // Esc is caught on the document, because clicking the title takes focus off the dialog. It must
  // stop there so the editor underneath stays open, and the listeners leave with the dialog.
  env = boot({ onDialog: (dialog) => dialog.key('Escape', { notTheStage: 1 }) });
  await env.A.uploadImage({}).catch(() => {});
  assert.equal(env.dialogs[0].stopped, 1, 'Esc stops at the dialog');
  assert(
    !env.docH.keydown && !env.winH.popstate,
    'the key and Back listeners are removed on close',
  );

  // The phone Back button closes the dialog through the history step pushed for it, and the page
  // stays where it was.
  env = boot({ onDialog: () => env.winH.popstate() });
  const backError = await rejectionOf(env.A.uploadImage({}));
  assert(env.A.isCancel(backError), 'Back cancels the dialog');
  assert.deepEqual(env.hist, ['push'], 'Back used the step itself: nothing more is popped');
  env = boot(acceptFrameAtOnce);
  await env.A.uploadImage({});
  assert.deepEqual(
    env.hist,
    ['push', 'back'],
    'closed with a button: the step pushed for Back is taken out again',
  );

  // Focus is trapped: Tab walks stage, buttons, back to the stage; Shift+Tab walks backwards.
  const focusTrail = [];
  env = boot({
    onDialog: (dialog) => {
      const focused = () =>
        env.doc.activeElement === dialog.stage
          ? 'stage'
          : dialog.buttons.indexOf(env.doc.activeElement);
      const pressTab = (backwards) => {
        if (backwards) dialog.key('Tab', dialog.stage, true);
        else dialog.key('Tab');
        focusTrail.push(focused());
      };
      [false, false, false, false, true].forEach(pressTab);
      dialog.press('cancel');
    },
  });
  await env.A.uploadImage({}).catch(() => {});
  assert.deepEqual(focusTrail, [0, 1, 'stage', 0, 'stage'], 'Tab cycles inside the dialog');
}

async function checkUploadedCopies() {
  let env = boot({ w: 3000, h: 4000, ...acceptFrameAtOnce });
  assert.equal(await env.A.uploadImage({}), SAVED_NAME);
  assert.deepEqual(
    env.appends.map((entry) => entry[0]),
    ['file', 'full'],
    'the square, then the large copy',
  );
  const [squareBlob, fullBlob] = env.appends.map((entry) => entry[1]);
  assert.equal(squareBlob.w, 256);
  assert.equal(squareBlob.h, 256);
  assert.equal(fullBlob.w, 1536, 'portrait 3000x4000 is not cropped: 1536x2048');
  assert.equal(fullBlob.h, 2048);
  assert.equal(fullBlob.type, 'image/webp');
  assert.equal(env.appends[1][2], 'full.webp');
  assert.deepEqual(
    env.canvases[2].draws[0].slice(1),
    [0, 0, 1536, 2048],
    'the whole picture is drawn, no crop window',
  );
  assert.deepEqual(
    env.canvases[1].draws[0].slice(1, 5),
    [0, 500, 3000, 3000],
    'kept at once: the middle square, as before',
  );

  env = boot({ w: 800, h: 600, ...acceptFrameAtOnce });
  await env.A.uploadImage({});
  const smallFull = env.appends[1][1];
  assert.equal(smallFull.w, 800, 'a picture under 2048px keeps its own size');
  assert.equal(smallFull.h, 600);

  env = boot({ noWebp: true, ...acceptFrameAtOnce });
  await env.A.uploadImage({});
  assert.equal(env.appends[1][1].type, 'image/jpeg', 'no WEBP writer: JPEG, never a multi-MB PNG');
  assert.equal(env.appends[1][2], 'full.jpg');
  assert.equal(
    env.canvases[2].fills,
    1,
    'JPEG gets a white ground so transparency does not turn black',
  );
}

function checkZoomViewer() {
  const env = boot();
  const largeUrl = '/avatars/full/' + SAVED_NAME;
  env.A.zoom(SAVED_NAME, 'Super Gòn');
  assert.equal(env.probes.length, 1);
  assert.equal(env.probes[0].src, largeUrl, 'probes the large copy first');
  env.probes[0].onload();
  assert.deepEqual(env.opens[0], [largeUrl, 'Super Gòn', null, 0]);

  env.A.zoom(SAVED_NAME, 'Super Gòn');
  env.probes[1].onerror();
  assert.equal(env.opens[1][0], '/avatars/' + SAVED_NAME, 'an old avatar opens its small square');
  assert.deepEqual(env.opens[1][4], { note: 'ws.avatar_zoom_small' });

  env.A.zoom('../settings.json', 'x');
  env.A.zoom('', 'x');
  assert.equal(env.probes.length, 2, 'CANARY: a strange name opens nothing');

  const buttonHtml = env.A.zoomButtonHtml('<span>face</span>');
  assert(
    /^<button type="button" class="aa-zoom" data-aa-zoom title="ws\.avatar_zoom" aria-label="ws\.avatar_zoom">/.test(
      buttonHtml,
    ),
    buttonHtml,
  );
  return env;
}

function checkWiring(env) {
  assert.deepEqual(
    env.lazyCalls,
    ['avatarupload', 'avatarupload'],
    'zoom goes through the lazy group',
  );

  // The upload code is loaded on demand, not with the start-up scripts every page pulls in.
  const indexHtml = readRepoFile('dashboard/index.html');
  assert(
    /"avatarupload": \[\s*"\/static\/avatar-upload\.js\?v=\d+"\s*\]/.test(indexHtml),
    'the lazy group avatarupload',
  );
  assert(
    !/<script[^>]+avatar-upload\.js/.test(indexHtml),
    'avatar-upload.js is not a start-up <script>',
  );
  assert(
    /const lazy = window\.NaotaNapCham;[\s\S]{0,120}lazy\.cho\('avatarupload'\)/.test(AVATAR_SRC),
    'uploadImage loads the group first',
  );
  assert(
    !/function chooseFrame|function fullCopy/.test(AVATAR_SRC),
    'the frame and copy code stay out of agent-avatar.js',
  );
  assert(
    /return value\.image \? zoomButtonHtml\(face\) : face;/.test(AVATAR_SRC),
    'only an uploaded picture is a zoom button',
  );
  assert(
    /box\.innerHTML = previewHtml\(\)/.test(AVATAR_SRC),
    'the preview redraw keeps the zoom button',
  );
  assert(
    /closest\('\[data-aa-zoom\]'\);\s*if \(onZoom && value\.image\) zoom\(value\.image, title\(\)\)/.test(
      AVATAR_SRC,
    ),
  );

  const studioSrc = readRepoFile('dashboard/studio.js');
  assert(
    /\{ title: \(\) => box\.querySelector\('#agName'\)\.value \}/.test(studioSrc),
    'the agent panel passes its name',
  );

  const teamsSrc = readRepoFile('dashboard/teams.js');
  assert(
    /OWNER_NAMES\.test\(teamObj\.avatar_image\)\s*\)\s*faceEl = avatarUi\.zoomButtonHtml\(faceEl\)/.test(teamsSrc),
    'team: only an uploaded picture',
  );
  assert(
    /hasAttribute\('data-aa-zoom'\)[\s\S]{0,200}NaotaAvatar\.zoom\(state\.team\.avatar_image, state\.team\.name\)/.test(
      teamsSrc,
    ),
  );
  assert(
    /const name = await uploadImage\(file, \(\) => say\(t\('ws\.avatar_uploading'\)\)\);\s*onPick\(name\)/.test(
      AVATAR_SRC,
    ),
  );
  assert(
    /if \(isCancel\(e\)\) \{\s*say\(''\);\s*return;\s*\}/.test(AVATAR_SRC),
    'agent: cancel says nothing',
  );
  assert(
    /NaotaAvatar\.isCancel\(errObj\)\) \{\s*sayText\(''\);\s*return;\s*\}/.test(teamsSrc),
    'team: cancel says nothing',
  );
  assert(
    /var node = function \(selector\) \{\s*var boxEl = document\.querySelector\('\.tm-ava-set'\)/.test(
      teamsSrc,
    ),
    'team: the status line is looked up again after a redraw',
  );

  const petSrc = readRepoFile('dashboard/pet.js');
  assert(
    /avatars\.isCancel && avatars\.isCancel\(err\)\) \{\s*say\('', false\);\s*return;\s*\}/.test(petSrc),
    'mascot: cancel says nothing',
  );
  assert(/\.uploadImage\(file, \(\) => say\(tr\('ws\.avatar_uploading'/.test(petSrc));

  const consoleCss = readRepoFile('dashboard/console.css');
  assert(/\.aa-crop-stage \{[^}]*touch-action:none/.test(consoleCss), 'the stage owns its touches');
  assert(
    /\.aa-crop \.ws-btn \{ min-height:44px; min-width:44px;[^}]*font-size:16px/.test(consoleCss),
  );

  const chatRenderSrc = readRepoFile('dashboard/chat-render.js');
  assert(/const openOverlay = \(url, label, list, position, options\) =>/.test(chatRenderSrc));
  assert(
    /if \(noteEl\) noteEl\.textContent = String\(options\.note\);/.test(chatRenderSrc),
    'the note is plain text, never HTML',
  );
  assert(
    /closest\('\.nt-lb-bar, \.nt-lb-note'\)/.test(chatRenderSrc),
    'tapping the note does not close the viewer',
  );

  const styleCss = readRepoFile('dashboard/style.css');
  assert(/\.aa-zoom \{[^}]*cursor:zoom-in/.test(consoleCss));
  assert(/\.aa-zoom:focus-visible \{ outline:2px solid var\(--accent\)/.test(consoleCss));
  assert(/\.nt-lb-note \{[^}]*font-size: 15px/.test(styleCss), 'note readable on a phone');

  const neededKeys = [
    'ws.avatar_zoom',
    'ws.avatar_zoom_small',
    'ws.crop_title',
    'ws.crop_hint',
    'ws.crop_ok',
    'ws.crop_zoom',
    'ws.crop_zoom_in',
    'ws.crop_zoom_out',
    'common.cancel',
  ];
  for (const lang of ['vi', 'en']) {
    const strings = JSON.parse(readRepoFile('dashboard/i18n/' + lang + '.json'));
    for (const key of neededKeys) assert(strings[key], lang + ' ' + key);
  }

  const longDashes = [0x2014, 0x2013].map((code) => String.fromCharCode(code));
  const filesWithoutDashes = [
    'dashboard/agent-avatar.js',
    'dashboard/avatar-upload.js',
    'tests/js/test_avatar_zoom.js',
  ];
  for (const file of filesWithoutDashes) {
    const text = readRepoFile(file);
    assert(!longDashes.some((dash) => text.includes(dash)), 'no em or en dash in ' + file);
  }
}

(async () => {
  await checkFrameDialog();
  await checkUploadedCopies();
  checkWiring(checkZoomViewer());
  console.log('test_avatar_zoom.js: all green');
})().catch((error) => {
  console.error(error);
  process.exit(1);
});
