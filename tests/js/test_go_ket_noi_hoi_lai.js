// Removing a built-in service must ask first. Loads the real packs.js and calls the real goApp().
//
//     node tests/js/test_go_ket_noi_hoi_lai.js
//
// Why: removing a connector that ships with an app used to send POST /connect/core-toggle with
// {off:true} right away. The server only answers 409 "needs confirmation" when that connector has
// a live connection; in the common case (nobody has signed in yet) the first call simply removed
// it. One stray tap on the tiny x in the card corner and the service left the store, no question.
//
// The fix adds a `plan: true` dry run (changes nothing), then asks. The invariant guarded here:
// NO write may reach the server before the user agrees. Every fetch is recorded so the order can
// be checked.
//
// Style: load the module and call it, do not scan strings (see the long note in
// test_kho_cai_dat.js).
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const packsSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'packs.js'), 'utf8');

const failures = [];
function check(label, passed, detail) {
  const note = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// Let pending promises (the dry-run fetch) settle so the dialog has been drawn.
const nextTick = () => new Promise((resolve) => setTimeout(resolve, 0));

// ---- Fake DOM, just enough for modal() and for clicking its buttons ----
// The repo has no jsdom. Nothing is parsed: innerHTML is only remembered, and getElementById
// hands back a stub button whenever that id appears in the remembered markup. That covers what
// the confirm dialog does: find two buttons by id, set onclick, call focus().
function createFakeDom() {
  const buttons = {};
  const inertClassList = { add() {}, remove() {}, contains: () => false };
  const makeButton = (buttonId) => ({
    id: buttonId,
    onclick: null,
    _pressed: 'false',
    focus() {},
    setAttribute(name, value) {
      if (name === 'aria-pressed') this._pressed = value;
    },
    getAttribute(name) {
      return name === 'aria-pressed' ? this._pressed : null;
    },
    classList: inertClassList,
    querySelectorAll: () => [],
    addEventListener() {},
    appendChild() {},
    style: {},
  });
  const dialog = {
    id: 'packModal',
    className: '',
    onclick: null,
    _html: '',
    get innerHTML() {
      return this._html;
    },
    set innerHTML(markup) {
      this._html = markup;
    },
    classList: inertClassList,
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener() {},
    style: {},
  };
  const document = {
    // Extra markup to search: the store page draws into its own `el`, not into the dialog, yet
    // both share this one fake document.
    _el: null,
    getElementById(wanted) {
      if (wanted === 'packModal') return dialog;
      const marker = 'id="' + wanted + '"';
      const pageMarkup = (document._el && document._el.innerHTML) || '';
      if (!dialog._html.includes(marker) && !pageMarkup.includes(marker)) return null;
      if (!buttons[wanted]) buttons[wanted] = makeButton(wanted);
      return buttons[wanted];
    },
    querySelector: () => null,
    querySelectorAll: () => [],
    createElement: () => dialog,
    body: { appendChild() {} },
  };
  return { document, dialog, buttons };
}

// A fresh packs.js and a fresh request log on every call. `reply(url, body)` plays the server.
function loadPacks(reply) {
  const { document, dialog, buttons } = createFakeDom();
  const requests = [];
  const fakeWindow = { ic: () => '', Alpine: { store: () => ({ go() {} }) } };
  const fakeFetch = (url, options) => {
    const body = JSON.parse((options && options.body) || '{}');
    requests.push({ url, body });
    return Promise.resolve({ json: () => Promise.resolve(reply(url, body)) });
  };
  const savedAlpine = globalThis.Alpine;
  globalThis.Alpine = fakeWindow.Alpine;
  new Function('window', 'document', 'fetch', packsSource)(fakeWindow, document, fakeFetch);
  globalThis.Alpine = savedAlpine;
  return {
    packs: fakeWindow.NaotaPacks || {},
    requests,
    dialog,
    buttons,
    watchPage: (pageEl) => {
      document._el = pageEl;
    },
  };
}

const bodiesOf = (requests) => JSON.stringify(requests.map((entry) => entry.body));
const emptyPlan = { ok: true, plan: true, connections: [] };

check('packs.js exposes goApp', typeof loadPacks(() => ({ ok: true })).packs.goApp === 'function');

// 1. The user presses KEEP: nothing may be written.
async function keepWritesNothing() {
  const { packs, requests, buttons } = loadPacks(() => emptyPlan);
  const pending = packs.goApp('Pancake POS', 'pancake-pos');
  await nextTick();
  check(
    'asks first: the opening request is a dry run (plan), not the removal',
    requests.length === 1 && requests[0].body.plan === true,
    JSON.stringify(requests[0] && requests[0].body),
  );
  const keepButton = buttons.pkHoiKhong;
  check('the dialog has a decline button', !!keepButton);
  if (keepButton) keepButton.onclick();
  const outcome = await pending;
  check('KEEP: no write reaches the server', requests.length === 1, bodiesOf(requests));
  check(
    'KEEP: resolves as cancelled, not as an error',
    outcome && outcome.huy === true && outcome.ok === false,
    JSON.stringify(outcome),
  );
}

// 2. The user presses REMOVE: only now is the write sent, and it carries confirm.
async function removeWritesOnceConfirmed() {
  const run = loadPacks((_url, body) => (body.plan ? emptyPlan : { ok: true }));
  const pending = run.packs.goApp('Pancake POS', 'pancake-pos');
  await nextTick();
  run.buttons.pkHoiCo.onclick();
  const outcome = await pending;
  check(
    'REMOVE: exactly two requests, the dry run then the removal',
    run.requests.length === 2,
    bodiesOf(run.requests),
  );
  const removal = run.requests[1];
  check(
    'the removal sends off:true and confirm:true',
    removal && removal.body.off === true && removal.body.confirm === true,
    JSON.stringify(removal && removal.body),
  );
  check('resolves ok', outcome && outcome.ok === true, JSON.stringify(outcome));
}

// 3. Live connections exist: the question must name them, so the user knows what will stop.
async function questionNamesLiveConnections() {
  const livePlan = { ok: true, plan: true, connections: [{ id: 'a1', label: 'Lang chai xua' }] };
  const run = loadPacks((_url, body) => (body.plan ? livePlan : { ok: true }));
  run.packs.goApp('Pancake POS', 'pancake-pos');
  await nextTick();
  const question = run.dialog.innerHTML;
  check(
    'the question lists the connections that will stop',
    question.includes('Lang chai xua'),
    question.slice(0, 200),
  );
  check(
    'the question says the connections are NOT deleted',
    /không bị xoá|KHÔNG bị xoá/i.test(question),
  );
  run.buttons.pkHoiKhong.onclick();
}

// 4. The server refuses the dry run: no question, no write.
async function refusedPlanStopsEarly() {
  const run = loadPacks(() => ({ ok: false, error: 'khong co connector nay' }));
  const outcome = await run.packs.goApp('La', 'khong-co');
  check('failed dry run: nothing written', run.requests.length === 1);
  check(
    'failed dry run: the server error is passed back',
    outcome && outcome.ok === false && !outcome.huy,
    JSON.stringify(outcome),
  );
}

// 5. The "Back" button must not stick to the next visit.
// moKho() stores a way back when a capability page opens a store tab. That way back has to
// survive the redraws within one visit (the page redraws after every install or removal), and
// has to die once the user leaves and comes back some other way. Before the store sat on the
// sidebar, the tab was the only door and every tab overwrote the way back. With a sidebar entry,
// coming in from the sidebar used to still show "Back to Skills", pointing at a page the user
// never left.
async function backButtonIsPerVisit() {
  const run = loadPacks((url) =>
    url.startsWith('/packs/store')
      ? { ok: true, packs: [] }
      : { packs: [], dir: '/tmp/packs', max_mb: 25 },
  );
  // Stand-in page: remembers its markup so the test can read it and getElementById can see it.
  const page = {
    _html: '',
    get innerHTML() {
      return this._html;
    },
    set innerHTML(markup) {
      this._html = markup;
    },
    querySelectorAll: () => [],
  };
  run.watchPage(page);

  // In a browser `window.Alpine` and the bare `Alpine` are one object; loadPacks() put the global
  // back afterwards, so set it again here for moKho to reach `Alpine.store("nav").go`.
  const savedAlpine = globalThis.Alpine;
  globalThis.Alpine = { store: () => ({ go() {} }) };
  run.packs.moKho('skill', 'skills', 'Ky nang'); // entered through the tab on the Skills page
  await run.packs.render(page);
  check(
    'entered from the tab: the Back button shows',
    /id="pkQuayLai"/.test(page.innerHTML),
    page.innerHTML.slice(0, 80),
  );
  await run.packs.render(page); // a second visit, this time from the sidebar
  check(
    'CANARY: entered from the sidebar: no leftover Back button',
    !/id="pkQuayLai"/.test(page.innerHTML),
    page.innerHTML.slice(0, 120),
  );
  globalThis.Alpine = savedAlpine;
}

(async () => {
  await keepWritesNothing();
  await removeWritesOnceConfirmed();
  await questionNamesLiveConnections();
  await refusedPlanStopsEarly();
  await backButtonIsPerVisit();

  console.log('');
  if (failures.length) {
    console.log(
      'FAIL - test_go_ket_noi_hoi_lai: ' + failures.length + ' loi: ' + failures.join('; '),
    );
    process.exit(1);
  }
  console.log('OK - test_go_ket_noi_hoi_lai: tat ca pass');
})();
