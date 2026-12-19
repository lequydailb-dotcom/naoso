/* A long silence ends the Live call, real speech brings it back, and the screen stays on
   during a call.

   Two reports led here. First, saying "Naota" after a ChatGPT Live call had dropped for
   silence did not reconnect, because the browser transcribed the name as "Nau ta". Second, on
   an iPhone with the app opened from the home screen, the display going dark mid call left
   Naota deaf and silent. The decision: remove the Focus switch, hang up after 30 seconds of
   silence, reconnect on any real sentence (no name needed, no Groq), and hold a screen wake
   lock while the call is open.

   Run: node tests/js/test_voice_wake_screen.js
   Note: the em dash character is not allowed in this file. */
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const { create } = require('../../dashboard/screen-awake.js');

const REPO = path.join(__dirname, '..', '..');
const source = (relPath) => fs.readFileSync(path.join(REPO, relPath), 'utf8');
const nextTurn = () => new Promise(setImmediate);

// Stand-in for a WakeLockSentinel; `log` collects request/release events.
class FakeSentinel {
  constructor(log) {
    this.log = log;
    this.released = false;
    this.handlers = {};
  }
  addEventListener(event, handler) {
    this.handlers[event] = handler;
  }
  release() {
    this.released = true;
    if (this.log) this.log.push('release');
    if (this.handlers.release) this.handlers.release();
  }
}

function wakeLockApi(request) {
  return { navigator: { wakeLock: { request } } };
}

async function checkScreenLock() {
  const log = [];
  const pageHandlers = {};
  let granted = null;
  const page = {
    visibilityState: 'visible',
    addEventListener: (event, handler) => {
      pageHandlers[event] = handler;
    },
  };
  const showPage = (state) => {
    page.visibilityState = state;
    pageHandlers.visibilitychange();
  };

  const awake = create({
    ...wakeLockApi(async (kind) => {
      log.push('request:' + kind);
      granted = new FakeSentinel(log);
      return granted;
    }),
    document: page,
  });

  assert.equal(await awake.hold(), true);
  assert.deepEqual(log, ['request:screen']);
  assert.equal(awake.active(), true);
  assert.equal(await awake.hold(), true, 'holding twice does not stack locks');
  assert.equal(log.length, 1);

  // Browsers drop the lock when the page goes to the background; once the page is shown again
  // during a call, the lock is requested anew.
  granted.release();
  log.length = 0;
  assert.equal(awake.active(), false);
  showPage('hidden');
  assert.deepEqual(log, [], 'no request while hidden');
  showPage('visible');
  await nextTurn();
  assert.deepEqual(log, ['request:screen'], 're-acquired when the page is visible again');

  awake.release();
  assert.equal(awake.active(), false);
  log.length = 0;
  pageHandlers.visibilitychange();
  await nextTurn();
  assert.deepEqual(log, [], 'after hang up, coming back does not grab the screen');

  // Hanging up while the request is still in flight: whatever lock arrives later is let go.
  let grantLater;
  const slowAwake = create({
    ...wakeLockApi(
      () =>
        new Promise((resolve) => {
          grantLater = resolve;
        }),
    ),
    document: page,
  });
  const inFlight = slowAwake.hold();
  slowAwake.release();
  const lateSentinel = new FakeSentinel();
  grantLater(lateSentinel);
  assert.equal(await inFlight, false);
  assert.equal(lateSentinel.released, true, 'a lock granted after hang up is released at once');

  // Devices without the API, or that refuse it, simply report false.
  const unsupported = create({ navigator: {}, document: page });
  assert.equal(unsupported.supported(), false);
  assert.equal(await unsupported.hold(), false);
  const refused = create({
    ...wakeLockApi(async () => {
      throw new Error('NotAllowedError');
    }),
    document: page,
  });
  assert.equal(await refused.hold(), false, 'a refused lock does not break the call');
}

// Loads settleFillerLater from app.js with a fake turnTaker whose minimum delay is `minDelay`.
function endpointDelayFor(appJs, minDelay) {
  const snippet = appJs.slice(
    appJs.indexOf('const FILLER_SETTLE_MS'),
    appJs.indexOf('function connectEarly()'),
  );
  const build = new Function('turnTaker', snippet + '; return settleFillerLater;');
  return build({
    opts: { minDelay },
    delayFor: (text) => (/(và|nhưng|,)$/.test(text.trim()) ? 2200 : minDelay),
  });
}

function checkWiring() {
  const appJs = source('dashboard/app.js');
  const indexHtml = source('dashboard/index.html');
  const consoleJs = source('dashboard/console.js');
  const vi = JSON.parse(source('dashboard/i18n/vi.json'));
  const en = JSON.parse(source('dashboard/i18n/en.json'));

  assert.match(
    indexHtml,
    /screen-awake\.js\?v=\d+"><\/script>[\s\S]{0,200}<script src="\/static\/app\.js/,
    'screen-awake.js loads before app.js',
  );
  assert.match(appJs, /window\.NaotaScreenAwake\.hold\(\)/, 'opening a call keeps the screen on');
  assert.match(appJs, /window\.NaotaScreenAwake\.release\(\)/, 'hanging up lets the screen sleep');
  assert.match(appJs, /listenGate\.wakes\(txt\)/, 'the waiting listener wakes on real speech');
  assert.ok(
    !/!listenGate\.accept\(txt\)\) return;\s*\n\s*continueVoiceFocus/.test(appJs),
    'the old name-only rule is gone',
  );
  assert.match(
    appJs,
    /function setVoiceMode\(modeName\) \{\s*\n\s*callMode = modeName;\s*\n\s*listenGate\.enabled = modeName === 'live';/,
    'the idle gate is on for Live only',
  );
  assert.ok(
    !/callMode = callState/.test(appJs) &&
      !/callMode = modeName;\s*\n\s*voice\.sttUpload/.test(appJs),
    'every callMode change goes through setVoiceMode',
  );
  assert.ok(!/focus_mode/.test(appJs), 'app.js no longer reads the removed Focus setting');
  assert.match(
    appJs,
    /else if \(!canListen\) startLevelWatch\(\);/,
    'no browser recogniser: fall back to the level detector',
  );
  assert.match(
    appJs,
    /liveAwaitingWake = false;\s*\n\s*stopLevelWatch\(\);/,
    'the level detector releases the mic before Live reopens',
  );
  assert.match(
    appJs,
    /stopLevelWatch\(\);\s*\n\s*if \(window\.NaotaScreenAwake\) window\.NaotaScreenAwake\.release\(\);/,
    'hang up stops the level detector and the screen lock',
  );
  assert.ok(
    !/id="vcFocus"/.test(indexHtml) && !/vcFocus/.test(consoleJs),
    'the Focus switch is gone from Settings',
  );
  assert.ok(!('settings.vc_focus' in vi) && !('settings.vc_focus_hint' in en));
  assert.ok(
    !/gọi/i.test(vi['call.waiting_wake']) && /nói/.test(vi['call.waiting_wake']),
    'the call bar says: just speak',
  );
  assert.ok(!/say "?Naota/i.test(en['call.waiting_wake']));

  // While waiting, a complete sentence is closed after 0.7 s; a sentence that trails off keeps
  // the longer pause the turn director chose.
  assert.match(appJs, /endpointDelay: \(txt\) => settleFillerLater\(txt\)/);
  assert.equal(endpointDelayFor(appJs, 1200)('mở lịch tuần này'), 700, 'complete sentence: 0.7 s');
  assert.equal(
    endpointDelayFor(appJs, 1200)('mở lịch tuần này và'),
    2200,
    'trailing conjunction keeps the long wait',
  );
  assert.equal(
    endpointDelayFor(appJs, 500)('mở lịch'),
    500,
    'a user who chose 0.5 s is not slowed down',
  );
  assert.match(
    appJs,
    /if \(callMode === 'live' && listenGate\.wakes\(txt\)\) connectEarly\(\);/,
    'interim real words start the early connection',
  );
  assert.match(
    appJs,
    /else cancelEarlyConnect\(\);/,
    'a final that is not real speech closes the early connection',
  );
}

async function main() {
  await checkScreenLock();
  checkWiring();
  console.log('OK - im lâu thì ngắt, nói là nối lại, giữ màn hình sáng');
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
