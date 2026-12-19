// Offering the companion pack of a connection (after the Zalo QR scan, offer `naota.zalo`).
//
//     node tests/js/test_cai_goi_di_kem.js
//
// The three Zalo plugins (send images, tag people, read group images) moved out of the app into
// Naota Store. Packs never install themselves, so the entry point is
// `NaotaPacks.caiGoiKho(id, options)`: it looks the pack up in the store and opens the very same
// consent screen the store install uses. What this file guards:
//   - Nothing is installed before the user presses Cài; the new entry is no shortcut around the
//     store path.
//   - Fingerprints travel along: download with the store's sha256, install with the inspected
//     bundle's sha256.
//   - `batSan` pre-switches "run now" (the user has just wired this exact service), yet the code
//     warning block is still shown; the plain store path keeps code packs OFF by default.
//   - Already installed, switched off, or absent from the store: nothing opens, and the result
//     says which case it was.
//
// Style: load the module and call it rather than scanning strings; test_kho_cai_dat.js explains
// why at length.
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const PACKS_SOURCE = fs.readFileSync(path.join(REPO, 'dashboard', 'packs.js'), 'utf8');
const STORE_SHA = 'a'.repeat(64);
const STAGED_SHA = 'b'.repeat(64);

const failed = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

// The fake DOM follows test_go_ket_noi_hoi_lai.js. One addition: a button takes its starting
// `aria-pressed` from the HTML the modal just rendered, so the test can tell whether the screen
// opened with the switch on or off.
function fakeDom() {
  const buttons = {};
  const modal = {
    id: 'packModal',
    className: '',
    onclick: null,
    style: {},
    _html: '',
    get innerHTML() {
      return this._html;
    },
    set innerHTML(html) {
      this._html = html;
    },
    classList: { add() {}, remove() {}, contains: () => false },
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener() {},
  };
  function makeButton(id) {
    const pressedMatch = modal._html.match(new RegExp('id="' + id + '"[^>]*aria-pressed="(\\w+)"'));
    return {
      id,
      onclick: null,
      textContent: '',
      style: {},
      _pressed: pressedMatch ? pressedMatch[1] : 'false',
      getAttribute(name) {
        return name === 'aria-pressed' ? this._pressed : null;
      },
      setAttribute(name, value) {
        if (name === 'aria-pressed') this._pressed = value;
      },
      classList: { add() {}, remove() {}, contains: () => false },
      querySelectorAll: () => [],
      addEventListener() {},
      appendChild() {},
      focus() {},
    };
  }
  const document = {
    body: { appendChild() {} },
    createElement: () => ({ innerHTML: '' }),
    querySelector: () => null,
    querySelectorAll: () => [],
    getElementById(id) {
      if (id === 'packModal') return modal;
      if (!modal._html.includes('id="' + id + '"')) return null;
      if (!buttons[id]) buttons[id] = makeButton(id);
      return buttons[id];
    },
  };
  return { document, modal, buttons };
}

// Store listing with the Zalo pack (fields in `overrides` win) and an app connector sharing the
// short id `zalo`.
function storeListing(overrides) {
  const zaloPack = {
    id: 'naota.zalo',
    nguon: 'kho',
    installed: false,
    enabled: true,
    download: { url: 'dist/naota-zalo-1.0.0.zip', sha256: STORE_SHA },
    ...(overrides || {}),
  };
  const appConnector = { id: 'zalo', nguon: 'app', installed: true, download: { url: '' } };
  return { ok: true, packs: [zaloPack, appConnector] };
}

const INSPECTED_BUNDLE = {
  ok: true,
  tier: 'code',
  id: 'naota.zalo',
  name: { vi: 'Zalo mở rộng' },
  staging_id: STAGED_SHA,
  sha256: STAGED_SHA,
  py_files: ['plugins/zalo-read-images/plugin.py'],
  plugins: ['zalo-read-images'],
};

// Runs packs.js against a fake server answering with `listing`. Every request is recorded.
function loadPacks(listing) {
  const { document, modal, buttons } = fakeDom();
  const requests = [];
  const win = { ic: () => '', Alpine: { store: () => ({ go() {} }) } };
  function fakeFetch(url, init) {
    const body = JSON.parse((init && init.body) || '{}');
    requests.push({ url, body });
    let reply = { ok: true };
    if (url.startsWith('/packs/store')) reply = listing;
    else if (url === '/packs/install-url') reply = INSPECTED_BUNDLE;
    else if (url === '/packs/install') reply = { ok: true, id: 'naota.zalo', enabled: body.enable };
    return Promise.resolve({ json: () => Promise.resolve(reply) });
  }
  const savedAlpine = globalThis.Alpine;
  globalThis.Alpine = win.Alpine;
  new Function('window', 'document', 'fetch', PACKS_SOURCE)(win, document, fakeFetch);
  globalThis.Alpine = savedAlpine;
  return { packs: win.NaotaPacks || {}, requests, modal, buttons };
}

const sentTo = (requests, url) => requests.filter((request) => request.url === url);

check(
  'packs.js phơi ra caiGoiKho',
  typeof loadPacks(storeListing()).packs.caiGoiKho === 'function',
);

async function offerAfterQrScan() {
  const run = loadPacks(storeListing());
  let installResult = null;
  const outcome = await run.packs.caiGoiKho('naota.zalo', {
    batSan: true,
    sauKhiCai: (result) => {
      installResult = result;
    },
  });
  await settle();
  check('mở màn hình đồng ý', outcome === 'mo', outcome);
  check(
    'tải đúng tệp của kho, kèm vân tay của kho',
    sentTo(run.requests, '/packs/install-url').some(
      ({ body }) => body.url === 'dist/naota-zalo-1.0.0.zip' && body.expect_sha256 === STORE_SHA,
    ),
    JSON.stringify(run.requests),
  );
  check('CHƯA cài gì trước khi bấm Cài', sentTo(run.requests, '/packs/install').length === 0);
  check(
    'màn hình vẫn hiện khối cảnh báo mã kèm tên tệp',
    run.modal.innerHTML.includes('pkm-canh do') &&
      run.modal.innerHTML.includes('plugins/zalo-read-images/plugin.py'),
  );
  const runNow = run.buttons.pkBat;
  check(
    'công tắc chạy ngay được bật sẵn',
    runNow && runNow.getAttribute('aria-pressed') === 'true',
  );

  run.buttons.pkCai.onclick();
  await settle();
  await settle();
  const install = sentTo(run.requests, '/packs/install')[0];
  check(
    'bấm Cài: gửi đúng vân tay của bản soi và bật luôn',
    install &&
      install.body.consent_sha256 === STAGED_SHA &&
      install.body.staging_id === STAGED_SHA &&
      install.body.enable === true,
    JSON.stringify(install && install.body),
  );
  check(
    'cài xong gọi lại người mời (vẽ lại trang Kết nối), không vẽ trang kho',
    installResult && installResult.ok === true,
  );
}

async function plainStorePathKeepsCodeOff() {
  const run = loadPacks(storeListing());
  await run.packs.caiGoiKho('naota.zalo', {});
  await settle();
  const runNow = run.buttons.pkBat;
  check(
    'không có batSan: gói có mã vẫn TẮT sẵn',
    runNow && runNow.getAttribute('aria-pressed') === 'false',
  );
}

async function nothingOpensWhenNotNeeded() {
  const installedOn = loadPacks(storeListing({ installed: true, enabled: true }));
  check(
    'đã cài và đang bật: trả da_cai, không tải gì',
    (await installedOn.packs.caiGoiKho('naota.zalo')) === 'da_cai' &&
      sentTo(installedOn.requests, '/packs/install-url').length === 0,
  );
  const installedOff = loadPacks(storeListing({ installed: true, enabled: false }));
  check(
    'đã cài nhưng tắt: trả da_tat',
    (await installedOff.packs.caiGoiKho('naota.zalo')) === 'da_tat',
  );
  const emptyStore = loadPacks({ ok: true, packs: [] });
  check(
    'kho không có gói: trả khong_co',
    (await emptyStore.packs.caiGoiKho('naota.zalo')) === 'khong_co',
  );
  const appOnly = loadPacks(storeListing());
  check(
    'thẻ connector của app trùng id không bị coi là gói',
    (await appOnly.packs.caiGoiKho('zalo')) === 'khong_co',
  );
}

(async () => {
  await offerAfterQrScan();
  await plainStorePathKeepsCodeOff();
  await nothingOpensWhenNotNeeded();
  if (failed.length) {
    console.log('\nFAIL - test_cai_goi_di_kem: ' + failed.length + ' lỗi');
    process.exit(1);
  }
  console.log('\nOK - test_cai_goi_di_kem: tất cả pass');
})();
