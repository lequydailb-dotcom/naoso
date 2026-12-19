// Once push notifications are switched off, reloading the page must not switch them back on
// (dashboard/push.js).
//
//     node tests/js/test_push_tat_khong_tu_bat.js
//
// The report: push notifications turned off on the computer came back on by themselves. Switching off
// only removed the subscription; the browser's notification permission stayed "granted", and on load
// push.js saw that permission and quietly subscribed again. This runs the real push.js in a fake browser
// and counts how often it reaches for /push/subscribe.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const pushJs = fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', 'push.js'), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const note = !passed && detail !== undefined ? '  [' + JSON.stringify(detail) + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// State that outlives a page load, like the real browser profile and server.
const savedSettings = {};
const requests = [];
let subscription = null;
let serverKey = '';

function makeSubscription(withJson) {
  const fresh = {
    endpoint: 'https://push.example/1',
    unsubscribe: async () => {
      subscription = null;
      return true;
    },
  };
  if (withJson) {
    fresh.options = {};
    fresh.toJSON = () => ({ endpoint: 'https://push.example/1' });
  }
  return fresh;
}

// Run push.js as one page load and hand back its API plus a way to fire its pending timers.
function loadPage() {
  const pendingTimers = [];
  const registration = {
    pushManager: {
      getSubscription: async () => subscription,
      subscribe: async () => {
        subscription = makeSubscription(true);
        return subscription;
      },
    },
  };
  const notification = { permission: 'granted', requestPermission: async () => 'granted' };
  const fakeNavigator = {
    userAgent: 'test',
    serviceWorker: {
      ready: Promise.resolve(registration),
      register: async () => registration,
      addEventListener: () => {},
    },
  };
  const fakeWindow = {
    isSecureContext: true,
    PushManager: function () {},
    Notification: notification,
    navigator: fakeNavigator,
    t: (key) => key,
  };
  const sandbox = vm.createContext({
    window: fakeWindow,
    navigator: fakeNavigator,
    Notification: notification,
    document: { readyState: 'complete', addEventListener: () => {} },
    localStorage: {
      getItem: (key) => (key in savedSettings ? savedSettings[key] : null),
      setItem: (key, value) => {
        savedSettings[key] = String(value);
      },
      removeItem: (key) => {
        delete savedSettings[key];
      },
    },
    fetch: async (url) => {
      requests.push(url);
      const body = url === '/push/key' ? { key: serverKey, devices: [] } : { ok: true };
      return { json: async () => body };
    },
    setTimeout: (fn) => pendingTimers.push(fn),
    atob,
    btoa,
    Uint8Array,
    String,
    JSON,
    Promise,
  });
  vm.runInContext(pushJs, sandbox);

  // The reconnect calls bat() without returning its promise, so after firing the timers give the inner
  // await chain a number of turns to finish.
  async function runTimers() {
    for (const timer of pendingTimers.splice(0)) timer();
    for (let turn = 0; turn < 20; turn++) await new Promise((resolve) => setImmediate(resolve));
  }
  return { push: fakeWindow.NaotaPush, runTimers };
}

// With an empty server key, bat() stops early at /push/key, which is enough to tell whether push.js
// TRIED to switch back on.
const enableAttempts = () => requests.filter((url) => url === '/push/key').length;

async function reload() {
  requests.length = 0;
  const page = loadPage();
  await page.runTimers();
  return page;
}

(async () => {
  // First load with permission already granted and Off never pressed: it reconnects as before.
  let page = loadPage();
  await page.runTimers();
  check(
    'Off never pressed: a load still reconnects the subscription',
    enableAttempts() === 1,
    requests,
  );

  // Subscribed, then Off is pressed.
  subscription = makeSubscription(false);
  const offResult = await page.push.tat();
  check(
    'Off: the browser subscription is removed',
    offResult.ok && subscription === null,
    offResult,
  );
  check(
    'Off: the server is told to drop this device',
    requests.includes('/push/unsubscribe'),
    requests,
  );
  check(
    'Off: the choice is remembered in this browser',
    savedSettings['naota.push.off'] === '1',
    savedSettings,
  );

  // Reload: permission is still "granted" but it must not come back on.
  page = await reload();
  check(
    'reload after Off: does NOT switch itself back on',
    enableAttempts() === 0 && !requests.includes('/push/subscribe'),
    requests,
  );
  check('and still shows as off', (await page.push.dangBat()) === false);

  // On pressed while the server has no key: the attempt fails and the off mark stays.
  const failedOn = await page.push.bat();
  check(
    'On fails: an error is reported and the off state is kept',
    failedOn.ok === false && savedSettings['naota.push.off'] === '1',
    [failedOn, savedSettings],
  );

  // On pressed and it works: the off mark goes, and later loads reconnect as before.
  serverKey = 'QUJD';
  const workingOn = await page.push.bat();
  check(
    'On succeeds: subscribes and clears the off mark',
    workingOn.ok === true &&
      requests.includes('/push/subscribe') &&
      !('naota.push.off' in savedSettings),
    [workingOn, savedSettings, requests],
  );
  page = await reload();
  check('switched back on: a reload reconnects as before', enableAttempts() === 1, requests);

  check(
    'only a successful bat() clears the off mark',
    /if \(!reply\.ok\)\s*return [^\n]*\n\s*rememberOff\(false\);/.test(pushJs),
  );
  const offFnStart = pushJs.indexOf('async function tat()');
  const rememberAt = pushJs.indexOf('rememberOff(true)');
  check(
    'tat() remembers before unsubscribing (a failure half-way still will not switch back on)',
    rememberAt > offFnStart &&
      rememberAt < pushJs.indexOf('pushManager.getSubscription()', offFnStart),
  );

  if (failed.length) {
    console.log('\nFAIL ' + failed.length + ': ' + failed.join(', '));
    process.exit(1);
  }
  console.log('\nOK - test_push_tat_khong_tu_bat: all pass');
})();
