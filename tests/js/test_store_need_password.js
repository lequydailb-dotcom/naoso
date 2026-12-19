// Naota Store without a sign-in password: the page explains it and links to the Account page.
//
//     node tests/js/test_store_need_password.js
//
// Reported by the owner on 2026-11-17: a local install with no password showed an empty Store.
// Other pages are open in that setup, but the Store needs a real session because installing a
// pack runs third-party code, and no session can exist before a password is set. The server now
// replies with `need_password`; the page must show the server's text plus one button to Account.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const packsSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'packs.js'), 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// Bare DOM element: enough for packs.js to append a button under the message.
function fakeElement(tag) {
  const element = { tag, children: [], style: {} };
  element.appendChild = (child) => {
    element.children.push(child);
    return child;
  };
  return element;
}

const fakeDocument = {
  activeElement: null,
  getElementById: () => null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: fakeElement,
  body: { appendChild() {} },
};

let navigatedTo = '';
const alpine = {
  store: () => ({
    go(page) {
      navigatedTo = page;
    },
  }),
};
globalThis.Alpine = alpine;

// Evaluate packs.js with a window of our own and a fetch that always returns `reply`.
function loadPacks(browserWindow, reply) {
  const fetchStub = () => Promise.resolve({ json: () => Promise.resolve(reply) });
  new Function('window', 'document', 'fetch', packsSource)(browserWindow, fakeDocument, fetchStub);
  return browserWindow.NaotaPacks;
}

const NEED_PASSWORD_REPLY = {
  ok: false,
  need_password: true,
  error: 'Naota Store needs a sign-in password. Set one on the Account page, then sign in.',
};
const mainWindow = { ic: () => '<svg></svg>', Alpine: alpine };
const packs = loadPacks(mainWindow, NEED_PASSWORD_REPLY) || {};

check(
  'packs.js exports render and showNeedPassword',
  typeof packs.render === 'function' && typeof packs.showNeedPassword === 'function',
);

const hasButton = (element) => element.children.some((child) => child.tag === 'button');

async function needPasswordShowsButton() {
  const message = fakeElement('div');
  let markup = '';
  const host = {
    firstElementChild: message,
    set innerHTML(value) {
      markup = value;
    },
    get innerHTML() {
      return markup;
    },
  };
  await packs.render(host);
  check('the server message is shown', host.innerHTML.includes('needs a sign-in password'));
  const button = message.children.find((child) => child.tag === 'button');
  check('a button appears below the message', !!button && button.id === 'pkSetPassword');
  check('the button carries a label', !!button && !!button.textContent);
  if (button) button.onclick();
  check('the button navigates to the Account page', navigatedTo === 'account');
}

// Password exists but the session expired: refusal has no need_password, so no button.
async function expiredSessionShowsNoButton() {
  const message = fakeElement('div');
  const otherWindow = { ic: () => '', Alpine: alpine };
  const expired = { ok: false, error: 'Sign in to Naota to manage packs.' };
  await loadPacks(otherWindow, expired).render({ firstElementChild: message, innerHTML: '' });
  check('no Set-a-password button when a password already exists', !hasButton(message));
}

// After a Zalo QR sign-in Naota offers the companion pack; missing password must be reported as
// such, not as "not found".
async function companionInstallReportsNeedPassword() {
  const zaloWindow = { ic: () => '', Alpine: alpine };
  const zaloPacks = loadPacks(zaloWindow, { ok: false, need_password: true, error: 'x' });
  check(
    'companion pack install without a password returns need_password',
    (await zaloPacks.caiGoiKho('naota.zalo')) === 'need_password',
  );
}

async function main() {
  await needPasswordShowsButton();
  await expiredSessionShowsNoButton();
  await companionInstallReportsNeedPassword();

  console.log();
  if (failed.length) {
    console.log('FAIL - test_store_need_password: ' + failed.join(', '));
    process.exit(1);
  }
  console.log('OK - test_store_need_password: all pass');
}

main();
