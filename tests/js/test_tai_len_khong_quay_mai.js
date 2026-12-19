/*
 * An upload in the chat box must never spin forever.
 *
 *   node tests/js/test_tai_len_khong_quay_mai.js
 *
 * The report was "sending a picture or a file sometimes just keeps spinning", with no way to tell
 * whether the server or the network was at fault. The old code was a bare fetch: the chip said
 * "uploading..." and then sat through a fixed 3 minute wait.
 *
 * Part 1 drives the real upload function with a fake XHR and a fake clock: a stalled network
 * must be cut, a big file that keeps moving must NOT be cut, and a finished send followed by a
 * silent server must be blamed on the server.
 * Part 2 reads the callers: automatic retry, a reload button on the chip, both i18n languages.
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const readDashboard = (rel) => fs.readFileSync(path.join(ROOT, 'dashboard', rel), 'utf8');
const APP = readDashboard('app.js');
const CSS = readDashboard('style.css');
const VI = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
const EN = JSON.parse(readDashboard(path.join('i18n', 'en.json')));

const failed = [];
function check(name, passed, detail) {
  const extra = !passed && detail ? `  [${detail}]` : '';
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failed.push(name);
}

// Cut a top-level function out of app.js, from its header to the first closing brace at column 0.
function appFunction(name) {
  const start = APP.indexOf(`function ${name}(`);
  if (start < 0) throw new Error(`app.js has no function ${name}`);
  return APP.slice(start, APP.indexOf('\n}\n', start) + 3);
}

// The XHR with progress and the stall guard now live in chat-upload.js (NaotaUpload.send), shared
// with the Team chat. The cases below still speak the old option names, so translate them.
const Upload = require(path.join(ROOT, 'dashboard', 'chat-upload.js'));
function sendUpload(formData, onProgress, legacy) {
  const options = legacy
    ? { XHR: legacy.XHR, clock: legacy.dongHo, stallMs: legacy.ketMs, waitMs: legacy.choMs }
    : undefined;
  return Upload.send(formData, onProgress, options);
}

check(
  'app.js uses the shared upload',
  /function guiUpload\(form, onProgress, optionEl\) \{\s*return window\.NaotaUpload\.send\(form, onProgress, optionEl\);\s*\}/.test(
    APP,
  ) &&
    /const UPLOAD_RETRIES = window\.NaotaUpload\.RETRIES;/.test(APP) &&
    Upload.RETRIES === 2 &&
    Upload.STALL_MS === 30000 &&
    Upload.SERVER_WAIT_MS === 90000,
);

// A manual clock: advance(ms) moves time forward one second at a time and fires due timers.
function makeClock() {
  let current = 0;
  let lastId = 0;
  const timers = new Map();
  return {
    now: () => current,
    setInterval(fn, every) {
      lastId += 1;
      timers.set(lastId, { fn, every, due: every });
      return lastId;
    },
    clearInterval: (id) => timers.delete(id),
    tick(ms) {
      const until = current + ms;
      while (current < until) {
        current = Math.min(until, current + 1000);
        for (const timer of [...timers.values()]) {
          if (current < timer.due) continue;
          timer.due += timer.every;
          timer.fn();
        }
      }
    },
    activeTimers: () => timers.size,
  };
}

// A fake XMLHttpRequest that remembers every instance so a case can drive it by hand.
function makeXhr() {
  const created = [];
  class FakeXhr {
    constructor() {
      this.upload = {};
      this.status = 0;
      this.responseText = '';
      this.aborted = false;
      created.push(this);
    }
    open(method, url) {
      this.method = method;
      this.url = url;
    }
    send(body) {
      this.body = body;
    }
    abort() {
      this.aborted = true;
      if (this.onabort) this.onabort();
    }
  }
  FakeXhr.inst = created;
  return FakeXhr;
}

// Let pending promise callbacks run.
const settle = () => new Promise((resolve) => setImmediate(resolve));

// The server answers: set the reply and fire onload.
function reply(xhr, status, text) {
  xhr.status = status;
  xhr.responseText = text;
  xhr.onload();
}

// Start an upload and record how it ends, without awaiting it.
function track(promise) {
  const outcome = { error: null, result: null };
  outcome.done = promise.then(
    (value) => {
      outcome.result = value;
    },
    (err) => {
      outcome.error = err;
    },
  );
  return outcome;
}

async function caseSuccessWithProgress() {
  const FakeXhr = makeXhr();
  const clock = makeClock();
  const progress = [];
  const pending = sendUpload('FD', (sent, total) => progress.push([sent, total]), {
    XHR: FakeXhr,
    dongHo: clock,
  });
  const xhr = FakeXhr.inst[0];
  check('POST đúng /upload', xhr.method === 'POST' && xhr.url === '/upload' && xhr.body === 'FD');
  xhr.upload.onprogress({ lengthComputable: true, loaded: 50, total: 100 });
  xhr.upload.onload();
  reply(xhr, 200, '{"ok":true}');
  const answer = await pending;
  check('trả status + text của máy chủ', answer.status === 200 && answer.text === '{"ok":true}');
  check(
    'progress is reported out (50/100)',
    progress.some(([sent, total]) => sent === 50 && total === 100),
    JSON.stringify(progress),
  );
  check(
    "a finished send reports the -1 mark (switching to 'the server is saving')",
    progress.some(([sent]) => sent === -1),
  );
  check('the guard timer is removed when done (no leak)', clock.activeTimers() === 0);
}

async function caseStalledNetwork() {
  const FakeXhr = makeXhr();
  const clock = makeClock();
  const outcome = track(sendUpload('FD', null, { XHR: FakeXhr, dongHo: clock, ketMs: 30000 }));
  const xhr = FakeXhr.inst[0];
  xhr.upload.onprogress({ lengthComputable: true, loaded: 10, total: 100 });
  clock.tick(29000);
  await settle();
  check('below the stall limit nothing is cut yet', outcome.error === null && !xhr.aborted);
  clock.tick(4000);
  await settle();
  const err = outcome.error;
  check('standing still past the limit cuts the connection', xhr.aborted);
  check('the error carries kind=stall', err && err.kind === 'stall', err && err.kind);
  check('the guard timer is removed after the cut', clock.activeTimers() === 0);
}

async function caseSlowButMoving() {
  const FakeXhr = makeXhr();
  const clock = makeClock();
  const outcome = track(sendUpload('FD', null, { XHR: FakeXhr, dongHo: clock, ketMs: 30000 }));
  const xhr = FakeXhr.inst[0];
  // 40 steps of 10 seconds is close to 7 minutes, and every step moves a little.
  for (let step = 1; step <= 40; step++) {
    clock.tick(10000);
    xhr.upload.onprogress({ lengthComputable: true, loaded: step, total: 41 });
  }
  await settle();
  check('still moving means no cut, even past 3 minutes', !xhr.aborted && outcome.error === null);
  xhr.upload.onload();
  reply(xhr, 200, '{}');
  await outcome.done;
  check('and the result still arrives in the end', outcome.result && outcome.result.status === 200);
}

async function caseSilentServer() {
  const FakeXhr = makeXhr();
  const clock = makeClock();
  const outcome = track(
    sendUpload('FD', null, { XHR: FakeXhr, dongHo: clock, ketMs: 30000, choMs: 90000 }),
  );
  const xhr = FakeXhr.inst[0];
  xhr.upload.onload();
  clock.tick(60000);
  await settle();
  check(
    'sent in full, server silent for 60 seconds: not cut (the stall limit does not apply here)',
    outcome.error === null && !xhr.aborted,
  );
  clock.tick(35000);
  await settle();
  const err = outcome.error;
  check(
    'a server silent past the wait limit is cut with kind=server',
    err && err.kind === 'server',
    err && err.kind,
  );
}

async function caseDroppedConnection() {
  const FakeXhr = makeXhr();
  const outcome = track(sendUpload('FD', null, { XHR: FakeXhr, dongHo: makeClock() }));
  FakeXhr.inst[0].onerror();
  await settle();
  check('a dropped connection gives kind=net', outcome.error && outcome.error.kind === 'net');
}

// The DEFAULT clock must call setInterval with the right receiver. An older build called
// `dongHo.setInterval(...)` on a plain object, and browsers throw "Illegal invocation" when `this`
// is not window, so every attachment showed "network error". Node does not care about `this`,
// so the browser rule is imitated here.
async function caseDefaultClockReceiver() {
  const realSet = globalThis.setInterval;
  const realClear = globalThis.clearInterval;
  const strictReceiver = (label, fn) =>
    function (...args) {
      if (this !== undefined && this !== globalThis) {
        throw new TypeError(`Illegal invocation (${label})`);
      }
      return fn.apply(globalThis, args);
    };
  globalThis.setInterval = strictReceiver('setInterval', realSet);
  globalThis.clearInterval = strictReceiver('clearInterval', realClear);

  const FakeXhr = makeXhr();
  const outcome = track(sendUpload('FD', null, { XHR: FakeXhr }));
  const xhr = FakeXhr.inst[0];
  const message = () => outcome.error && outcome.error.message;
  check(
    'default clock: no Illegal invocation, the request goes out',
    !outcome.error && xhr && xhr.body === 'FD',
    message(),
  );
  if (xhr) reply(xhr, 200, '{}');
  await outcome.done;
  check(
    'default clock: the result arrives',
    outcome.result && outcome.result.status === 200,
    message(),
  );
  globalThis.setInterval = realSet;
  globalThis.clearInterval = realClear;
}

// A failure inside the browser must not be called a "network error".
async function caseClientError() {
  class BrokenXhr {
    constructor() {
      this.upload = {};
    }
    open() {
      throw new TypeError('không mở được');
    }
  }
  let err = null;
  await sendUpload('FD', null, { XHR: BrokenXhr, dongHo: makeClock() }).catch((e) => {
    err = e;
  });
  check(
    'open throwing gives kind=client with the detail',
    err && err.kind === 'client' && /không mở được/.test(err.detail || ''),
    err && err.kind + ' ' + err.detail,
  );
}

function checkClientErrorWiring() {
  const body = appFunction('sendUploadRequest');
  check(
    'sendUploadRequest: a browser-side failure is named as such and is NOT retried',
    /noticeKind === 'client'/.test(body) &&
      /app\.att_client_err/.test(body) &&
      body.indexOf("noticeKind === 'client'") < body.indexOf('continue;'),
  );
  check('i18n has att_client_err', !!VI['app.att_client_err'] && !!EN['app.att_client_err']);
}

// Part 2: how app.js calls the upload and shows a failed chip.
function checkCallers() {
  const body = appFunction('sendUploadRequest');
  const uploadFileBody = appFunction('sendFile');
  check(
    'sendUploadRequest uses guiUpload (with progress) instead of a bare fetch',
    /guiUpload\(form, onProgress\)/.test(body) && !/fetch\(["'`]\/upload/.test(body),
  );
  check('the fixed 3 minute ceiling is gone', !/180000/.test(body));
  check(
    'a stalled or dropped network retries, a silent server does not',
    /noticeKind !== 'server' && attempt < UPLOAD_RETRIES/.test(body) && /continue;/.test(body),
  );
  check(
    'every retry builds a NEW FormData (a sent FormData cannot be reused)',
    body.indexOf('for (let attempt = 0') > -1 &&
      body.indexOf('for (let attempt = 0') < body.indexOf('new FormData()'),
  );
  check('a failure sets att.loi so the chip shows a reload button', /attEntry\.loi = true/.test(body));
  check('sendFile keeps the File for a reload', /attEntry\.file = upFile;/.test(uploadFileBody));
  check(
    'sendFile reloads into the SAME chip instead of adding a new one',
    /if \(isNew\) queuedFiles\.push\(attEntry\)/.test(uploadFileBody),
  );
  check(
    'retryAttachment does not start twice while uploading',
    /item\.uploading/.test(appFunction('retryAttachment')),
  );
  check(
    'a failed chip has a .chip-retry button calling retryAttachment',
    /class="chip-retry"/.test(APP) && /retryAttachment\(\+node\.dataset\.i\)/.test(APP),
  );
  // forEach(sendFile) would pass the INDEX as the second argument, read as an old chip.
  check(
    'no forEach(sendFile) left (the index would land in the attEntry argument)',
    !/forEach\(sendFile\)/.test(APP),
  );
  check(
    'CSS styles the failed chip and the reload button',
    /\.attach-chip\.loi/.test(CSS) && /\.attach-chip \.chip-retry/.test(CSS),
  );
}

const UPLOAD_KEYS = [
  'app.att_progress',
  'app.att_progress_mb',
  'app.att_saving',
  'app.att_retrying',
  'app.att_stalled',
  'app.att_server_slow',
  'app.att_retry',
];

function checkI18n() {
  for (const key of UPLOAD_KEYS) check(`i18n has vi + en: ${key}`, !!VI[key] && !!EN[key]);
  const uploadTexts = [...Object.entries(VI), ...Object.entries(EN)]
    .filter(([key]) => key.startsWith('app.att_'))
    .map(([, text]) => text);
  check(
    'the new texts carry no long dash',
    uploadTexts.every((text) => !/[\u2013\u2014]/.test(text)),
  );
}

(async () => {
  await caseSuccessWithProgress();
  await caseStalledNetwork();
  await caseSlowButMoving();
  await caseSilentServer();
  await caseDroppedConnection();
  await caseDefaultClockReceiver();
  await caseClientError();
  checkClientErrorWiring();
  checkCallers();
  checkI18n();

  if (failed.length) {
    console.log(`\n${failed.length} FAIL`);
    process.exit(1);
  }
  console.log('\nTất cả ok');
})();
