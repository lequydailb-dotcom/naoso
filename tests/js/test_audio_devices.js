/* Choosing the microphone and speaker for voice calls in Settings > Voice
   (dashboard/audio-devices.js).

   Run: node tests/js/test_audio_devices.js      (needs neither a microphone nor the network)

   Covered:
   - the chosen mic reaches getUserMedia as an exact deviceId; if that mic has disappeared the
     call opens the default one instead of failing, while a refused permission still fails;
   - the chosen speaker is passed to setSinkId, and a missing speaker leaves the default in place;
   - both lists begin with "System default", which becomes selected once the saved device is gone;
   - browsers without setSinkId (Safari, iPhone) get no speaker list;
   - storage that throws (private browsing) falls back to the defaults;
   - the Live call (voice-live.js) opens its mic and routes its sound through this module;
   - the voice card places both pickers next to their test buttons, has vi and en strings and
     uses readable sizes. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(REPO, rel), 'utf8');
const MODULE_SRC = readRepo('dashboard/audio-devices.js');

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + JSON.stringify(detail) + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}
async function flushMicrotasks() {
  for (let i = 0; i < 20; i++) await Promise.resolve();
}

function namedError(name) {
  const error = new Error(name);
  error.name = name;
  return error;
}

// localStorage stand-in. `broken` makes every call throw, as in a private window.
function makeStorage(initial, broken) {
  if (broken) {
    const deny = () => {
      throw new Error('denied');
    };
    return { getItem: deny, setItem: deny, removeItem: deny };
  }
  const m = new Map(Object.entries(initial || {}));
  return {
    m,
    getItem: (key) => (m.has(key) ? m.get(key) : null),
    setItem: (key, value) => m.set(key, String(value)),
    removeItem: (key) => m.delete(key),
  };
}

// Give a sandbox an HTMLMediaElement whose prototype has setSinkId.
function withSinkSupport(sandbox) {
  sandbox.HTMLMediaElement = function () {};
  sandbox.HTMLMediaElement.prototype.setSinkId = function () {};
}

// Load the module without any page: only the pure helpers plus getMic and applySpeaker are used.
function loadModule({ saved, broken, navigator, sink } = {}) {
  const sandbox = {
    window: null,
    localStorage: makeStorage(saved, broken),
    navigator: navigator || {},
  };
  if (sink !== false) withSinkSupport(sandbox);
  sandbox.window = sandbox;
  vm.runInNewContext(MODULE_SRC, sandbox);
  return sandbox.NaotaAudioDevices;
}

// getUserMedia stand-in: respond(constraints, callNumber) returns a stream, or an Error to reject.
function fakeMediaDevices(respond) {
  const calls = [];
  return {
    calls,
    getUserMedia(constraints) {
      calls.push(constraints);
      const outcome = respond(constraints, calls.length);
      return outcome instanceof Error ? Promise.reject(outcome) : Promise.resolve(outcome);
    },
  };
}

const CALL_OPTIONS = {
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: true,
  channelCount: 1,
};

async function partMicrophone() {
  let devicesApi = loadModule({ saved: { 'naota.mic': 'usb-mic' } });
  let media = fakeMediaDevices(() => 'stream-usb');
  const stream = await devicesApi.getMic(CALL_OPTIONS, media);
  const firstAudio = media.calls[0].audio;
  check(
    'the chosen mic is requested as deviceId exact, call options preserved',
    stream === 'stream-usb' &&
      firstAudio.deviceId.exact === 'usb-mic' &&
      firstAudio.echoCancellation === true &&
      firstAudio.channelCount === 1,
    media.calls,
  );
  check('getMic leaves the options object it was given untouched', !('deviceId' in CALL_OPTIONS));

  media = fakeMediaDevices((c, n) =>
    n === 1 ? namedError('OverconstrainedError') : 'stream-default',
  );
  check(
    'chosen mic unplugged: the default mic is opened',
    (await devicesApi.getMic(CALL_OPTIONS, media)) === 'stream-default' &&
      media.calls.length === 2 &&
      !media.calls[1].audio.deviceId,
    media.calls,
  );
  media = fakeMediaDevices((c, n) => (n === 1 ? namedError('NotFoundError') : 'stream-default'));
  check(
    'chosen mic not found: falls back to the default',
    (await devicesApi.getMic(CALL_OPTIONS, media)) === 'stream-default',
  );

  media = fakeMediaDevices(() => namedError('NotAllowedError'));
  let rejection = null;
  try {
    await devicesApi.getMic(CALL_OPTIONS, media);
  } catch (err) {
    rejection = err.name;
  }
  check(
    'permission refused: the error is passed on and no second prompt is made',
    rejection === 'NotAllowedError' && media.calls.length === 1,
    rejection,
  );

  devicesApi = loadModule();
  media = fakeMediaDevices(() => 'stream');
  await devicesApi.getMic(CALL_OPTIONS, media);
  check(
    'no mic chosen: default mic, no deviceId at all',
    media.calls.length === 1 && !media.calls[0].audio.deviceId,
    media.calls,
  );

  devicesApi = loadModule({ saved: { 'naota.mic': 'usb-mic' }, broken: true });
  media = fakeMediaDevices(() => 'stream');
  await devicesApi.getMic(CALL_OPTIONS, media);
  check(
    'throwing storage (private window): defaults used and nothing breaks',
    !media.calls[0].audio.deviceId && devicesApi.mic() === '',
  );
}

async function partSpeaker() {
  let devicesApi = loadModule({ saved: { 'naota.speaker': 'headset' } });
  const output = {
    sinkId: '',
    setSinkId(id) {
      this.calls = (this.calls || []).concat(id);
      this.sinkId = id;
      return Promise.resolve();
    },
  };
  check(
    'the chosen speaker is passed to setSinkId',
    (await devicesApi.applySpeaker(output)) === true && output.sinkId === 'headset',
    output.calls,
  );
  await devicesApi.applySpeaker(output);
  check(
    'an element already on that speaker is not set again',
    output.calls.length === 1,
    output.calls,
  );

  const vanished = {
    sinkId: 'old',
    setSinkId(id) {
      this.calls = (this.calls || []).concat(id);
      if (id) return Promise.reject(namedError('NotFoundError'));
      this.sinkId = '';
      return Promise.resolve();
    },
  };
  check(
    'chosen speaker missing: returns to the default without throwing',
    (await devicesApi.applySpeaker(vanished)) === false &&
      vanished.sinkId === '' &&
      vanished.calls.join(',') === 'headset,',
    vanished.calls,
  );
  const explodes = {
    sinkId: '',
    setSinkId() {
      throw new Error('boom');
    },
  };
  check(
    'a setSinkId that throws synchronously is caught',
    (await devicesApi.applySpeaker(explodes)) === false,
  );
  check(
    'a target without setSinkId (Safari) is left alone',
    (await devicesApi.applySpeaker({})) === false &&
      (await devicesApi.applySpeaker(null)) === false,
  );

  devicesApi = loadModule();
  const wasOnHeadset = {
    sinkId: 'headset',
    setSinkId(id) {
      this.sinkId = id;
      return Promise.resolve();
    },
  };
  await devicesApi.applySpeaker(wasOnHeadset);
  check(
    'default chosen again: the element moves back to the default output',
    wasOnHeadset.sinkId === '',
    wasOnHeadset.sinkId,
  );

  check('a speaker list is offered when setSinkId exists', loadModule().canPickSpeaker() === true);
  check(
    'without setSinkId (Safari, iPhone) there is no speaker list',
    loadModule({ sink: false }).canPickSpeaker() === false,
  );
  return devicesApi;
}

const DEVICES = [
  { kind: 'audioinput', deviceId: 'default', label: 'Default - Laptop Mic' },
  { kind: 'audioinput', deviceId: 'communications', label: 'Communications - Headset' },
  { kind: 'audioinput', deviceId: 'laptop', label: 'Laptop Mic' },
  { kind: 'audioinput', deviceId: 'usb', label: '' },
  { kind: 'audiooutput', deviceId: 'spk', label: 'Speakers' },
  { kind: 'videoinput', deviceId: 'cam', label: 'Camera' },
];
const selectedValues = (options) =>
  options
    .filter((opt) => opt.selected)
    .map((opt) => opt.value)
    .join();

function partLists(devicesApi) {
  let options = devicesApi.options(DEVICES, 'audioinput', 'laptop', 'System default', 'Mic');
  check(
    'default comes first; browser aliases and other kinds are dropped',
    JSON.stringify(options.map((opt) => opt.value)) === JSON.stringify(['', 'laptop', 'usb']),
    options,
  );
  check('an unnamed device gets a numbered label', options[2].label === 'Mic 2', options[2]);
  check('the saved device is the selected one', selectedValues(options) === 'laptop');
  options = devicesApi.options(DEVICES, 'audioinput', 'unplugged', 'System default', 'Mic');
  check('saved device missing: the default is selected', selectedValues(options) === '');
  check(
    'needsPermission() is true while labels are still hidden',
    devicesApi.needsPermission([{ kind: 'audioinput', deviceId: '', label: '' }]) === true &&
      devicesApi.needsPermission([]) === true &&
      devicesApi.needsPermission(DEVICES) === false,
  );
}

// ===== The pickers on a page =====

function fakeControl(id) {
  return {
    id,
    hidden: false,
    value: '',
    children: [],
    _l: {},
    get firstChild() {
      return this.children[0] || null;
    },
    removeChild(child) {
      this.children.splice(this.children.indexOf(child), 1);
    },
    appendChild(child) {
      this.children.push(child);
      if (child.selected) this.value = child.value;
    },
    addEventListener(eventName, handler) {
      this._l[eventName] = handler;
    },
  };
}
function fakeControls() {
  const controls = {};
  for (const id of ['vcMicSel', 'vcSpkSel', 'vcDevHint']) controls[id] = fakeControl(id);
  return controls;
}
const fakeDocument = (controls) => ({
  readyState: 'complete',
  getElementById: (id) => controls[id] || null,
  createElement: () => ({}),
});
const LABELS = {
  'settings.vc_dev_default': 'System default',
  'settings.vc_dev_mic': 'Mic',
  'settings.vc_dev_spk': 'Speaker',
};

async function partPage() {
  const controls = fakeControls();
  const listeners = {};
  const storage = makeStorage({});
  const page = {
    localStorage: storage,
    t: (key) => LABELS[key] || key,
    navigator: {
      mediaDevices: {
        enumerateDevices: async () => DEVICES,
        addEventListener(eventName, handler) {
          listeners[eventName] = handler;
        },
      },
    },
    document: fakeDocument(controls),
    addEventListener(eventName, handler) {
      listeners['win:' + eventName] = handler;
    },
    dispatchEvent(event) {
      (page.sent = page.sent || []).push(event);
    },
    CustomEvent: function (type, init) {
      this.type = type;
      this.detail = init && init.detail;
    },
  };
  withSinkSupport(page);
  page.window = page;
  vm.runInNewContext(MODULE_SRC, page);
  await flushMicrotasks();

  const micSelect = controls.vcMicSel;
  const speakerSelect = controls.vcSpkSel;
  check(
    'page: the mic list is filled with the default first',
    micSelect.children.map((opt) => opt.label || opt.textContent).join('|') ===
      'System default|Laptop Mic|Mic 2',
    micSelect.children.map((opt) => opt.textContent),
  );
  check(
    'page: the speaker list is visible and filled',
    !speakerSelect.hidden && speakerSelect.children.length === 2,
  );
  check('page: no permission hint once labels are known', controls.vcDevHint.hidden === true);
  check(
    'page: lists refresh on devicechange and on a dictionary change',
    typeof listeners.devicechange === 'function' &&
      typeof listeners['win:naota:i18n'] === 'function',
  );
  micSelect.value = 'usb';
  micSelect._l.change();
  speakerSelect.value = 'spk';
  speakerSelect._l.change();
  check(
    'page: both choices are saved in this browser',
    storage.m.get('naota.mic') === 'usb' && storage.m.get('naota.speaker') === 'spk',
  );
  const announced = (page.sent || []).map((event) => event.type + ':' + event.detail.kind).join();
  check(
    'page: a call in progress is told about each change',
    announced === 'naota:audio-devices:mic,naota:audio-devices:speaker',
  );
  micSelect.value = '';
  micSelect._l.change();
  check('page: picking the default again forgets the saved mic', !storage.m.has('naota.mic'));

  // Safari: no setSinkId, so the speaker list hides (its test button stays, see the HTML part).
  const safariControls = fakeControls();
  const safari = {
    ...page,
    document: fakeDocument(safariControls),
    navigator: {
      mediaDevices: {
        enumerateDevices: async () => [{ kind: 'audioinput', deviceId: '', label: '' }],
      },
    },
  };
  delete safari.HTMLMediaElement;
  safari.window = safari;
  vm.runInNewContext(MODULE_SRC, safari);
  await flushMicrotasks();
  check(
    'page without setSinkId: the speaker list is hidden',
    safariControls.vcSpkSel.hidden === true,
  );
  check(
    'page before mic permission: hint visible, only the default in the list',
    safariControls.vcDevHint.hidden === false && safariControls.vcMicSel.children.length === 1,
  );
}

// ===== The Live call goes through this module =====
class FakeAudioContext {
  constructor() {
    this.destination = {};
    this.currentTime = 0;
    this.sinkId = '';
  }
  resume() {
    return Promise.resolve();
  }
  suspend() {
    return Promise.resolve();
  }
  close() {
    return Promise.resolve();
  }
  createMediaStreamSource() {
    return { connect() {}, disconnect() {} };
  }
  createScriptProcessor() {
    return { connect() {}, disconnect() {} };
  }
}
class FakeSocket {
  static OPEN = 1;
  constructor() {
    this.readyState = 0;
  }
  send() {}
  close() {}
}

async function partLiveCall() {
  const observed = { mic: null, sinks: [] };
  const windowListeners = {};
  const sandbox = {
    window: {
      AudioContext: FakeAudioContext,
      addEventListener(eventName, handler) {
        windowListeners[eventName] = handler;
      },
      NaotaAudioDevices: {
        getMic(options) {
          observed.mic = options;
          return new Promise(() => {});
        },
        applySpeaker(target) {
          observed.sinks.push(target);
          return Promise.resolve(true);
        },
      },
    },
    navigator: {
      mediaDevices: {
        getUserMedia() {
          observed.direct = true;
          return new Promise(() => {});
        },
      },
    },
    location: { protocol: 'http:', host: 'localhost' },
    WebSocket: FakeSocket,
    Audio: function () {
      this.setAttribute = () => {};
    },
    ArrayBuffer,
    Int16Array,
    Float32Array,
    setTimeout,
    clearTimeout,
    setInterval() {
      return 0;
    },
    clearInterval() {},
  };
  vm.runInNewContext(readRepo('dashboard/voice-live.js'), sandbox);
  const live = sandbox.window.NaotaVoiceLive;
  live.start({});
  await flushMicrotasks();
  const mic = observed.mic;
  check(
    'the Live call asks this module for the mic, with its call options',
    mic && mic.echoCancellation === true && mic.channelCount === 1 && !observed.direct,
    mic,
  );
  check(
    'the Live call sends its playback context to the chosen speaker',
    observed.sinks.some((target) => target instanceof FakeAudioContext),
    observed.sinks.length,
  );
  live.unlock();
  const sinkCountBefore = observed.sinks.length;
  check(
    'the Live call <audio> element is routed to the chosen speaker as well',
    observed.sinks.some((target) => target instanceof sandbox.Audio),
  );
  windowListeners['naota:audio-devices']({ detail: { kind: 'speaker' } });
  check(
    'changing the speaker during a call takes effect immediately',
    observed.sinks.length > sinkCountBefore,
  );
  live.stop();
}

// ===== Markup, strings and styles of the voice card =====
function partVoiceCard() {
  const indexHtml = readRepo('dashboard/index.html');
  const card = indexHtml.slice(
    indexHtml.indexOf('id="voiceCard"'),
    indexHtml.indexOf('<!-- THƯƠNG HIỆU.'),
  );
  const cardIds = [
    'vcMicSel',
    'vcSpkSel',
    'vcDevHint',
    'vcMicTest',
    'vcSpkTest',
    'vcMicBar',
    'vcMicResult',
  ];
  for (const id of cardIds) check(`voice card contains #${id}`, card.includes(`id="${id}"`));
  const micRow = card.slice(card.indexOf('for="vcMicSel"'), card.indexOf('id="vcMicTest"'));
  check(
    'the mic list is next to Test mic, with its explanation behind (i)',
    micRow.includes('id="vcMicSel"') &&
      micRow.includes('class="info-i"') &&
      micRow.includes('class="info-body" hidden'),
  );
  check(
    'the speaker list is next to Test speaker and hidden until routing is known to work',
    /<select class="js-input" id="vcSpkSel" hidden><\/select>\s*<button[^>]*id="vcSpkTest"/.test(
      card,
    ),
  );
  check('index.html loads audio-devices.js', indexHtml.includes('/static/audio-devices.js'));

  const dictVi = JSON.parse(readRepo('dashboard/i18n/vi.json'));
  const dictEn = JSON.parse(readRepo('dashboard/i18n/en.json'));
  const keys = [
    'settings.vc_dev_mic',
    'settings.vc_dev_spk',
    'settings.vc_dev_default',
    'settings.vc_dev_need_perm',
    'settings.vc_dev_info',
  ];
  for (const key of keys) {
    check(
      `${key} is a string in both vi and en`,
      typeof dictVi[key] === 'string' && typeof dictEn[key] === 'string',
    );
  }
  check(
    'no em dash or en dash in the module or the explanation',
    !/[\u2013\u2014]/.test(
      MODULE_SRC + dictVi['settings.vc_dev_info'] + dictEn['settings.vc_dev_info'],
    ),
  );
  const consoleCss = readRepo('dashboard/console.css');
  check(
    'pickers use 16px text and 48px tap targets',
    /#voiceCard \.vc-dev \.qs-lbl \{ font-size: 16px; \}/.test(consoleCss) &&
      /#voiceCard \.vc-dev \.vc-sub \{ font-size: 16px;/.test(consoleCss) &&
      /min-height: 48px; font-size: 16px;/.test(consoleCss),
  );
}

(async () => {
  await partMicrophone();
  const defaultsApi = await partSpeaker();
  partLists(defaultsApi);
  await partPage();
  await partLiveCall();
  partVoiceCard();

  if (failed.length) {
    console.log('\nFAIL:', failed.length, failed);
    process.exit(1);
  }
  console.log('\nOK - audio devices');
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
