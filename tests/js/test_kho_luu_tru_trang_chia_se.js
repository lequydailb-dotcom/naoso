/* Storage patch injected into shared .html pages. This test RUNS the script rather than grepping it.
 *
 *       node tests/js/test_kho_luu_tru_trang_chia_se.js
 *
 * The script lives in `server/share_render.py` (POLYFILL_LUU_TRU) because the server injects it into
 * the page while serving. It is plain JavaScript though, and what matters is how it behaves:
 *
 *   - A broken storage (a sandbox with a "null" origin) must be swapped for a COMPLETE in-memory
 *     stand-in. Leave out `key` or `length` and any library that walks the storage crashes, in a way
 *     that is hard to trace because everything else keeps working.
 *   - A real storage that works must be left alone. Patching over it would silently wipe whatever the
 *     user saved, right after an update.
 *   - The probe write must not leave junk behind in the user's storage.
 *
 * Where the patch is inserted and whether the /s/ route uses it is covered by
 * tests/python/test_chia_se_kho_luu_tru.py. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const shareRenderPy = fs.readFileSync(path.join(repoRoot, 'server', 'share_render.py'), 'utf8');

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// Pull the script body out of the Python constant. The canary right after guards the extraction: if it
// came back empty, every later case would run against nothing and stay green forever.
const scriptMatch = shareRenderPy.match(
  /POLYFILL_LUU_TRU = """<script>[\s\S]*?\n([\s\S]*?)<\/script>\n"""/,
);
const patchJs = scriptMatch ? scriptMatch[1] : '';
check('script extracted from share_render.py', patchJs.length > 200, patchJs.length + ' ký tự');
check(
  'CANARY: what was extracted is the patch (it has the probe)',
  patchJs.includes('__naota_thu__'),
);

/** Run the patch against a fake `window` and hand that same window back. */
function applyPatch(fakeWindow) {
  const sandbox = vm.createContext({ window: fakeWindow, Object: Object });
  sandbox.globalThis = sandbox;
  vm.runInContext(patchJs, sandbox);
  return fakeWindow;
}

const throws = (fn) => {
  try {
    fn();
    return false;
  } catch (error) {
    return true;
  }
};

// ---------- 1. Broken storage ("null" origin): replaced by an in-memory stand-in ----------
const deniedWindow = {};
for (const name of ['localStorage', 'sessionStorage']) {
  Object.defineProperty(deniedWindow, name, {
    configurable: true,
    get() {
      throw new Error('SecurityError: Access is denied for this document');
    },
  });
}
check(
  'CANARY: the fake window really throws when storage is touched',
  throws(() => void deniedWindow.localStorage),
);

applyPatch(deniedWindow);
check(
  'after the patch, touching localStorage no longer throws',
  !throws(() => void deniedWindow.localStorage),
);
check(
  'sessionStorage is patched too',
  (() => {
    try {
      return !!deniedWindow.sessionStorage;
    } catch (error) {
      return false;
    }
  })(),
);

const memory = deniedWindow.localStorage;
memory.setItem('tong', 'toi');
memory.setItem('loc', 'tuan-nay');
check('a written value reads back unchanged', memory.getItem('tong') === 'toi');
check('a missing key gives null, not undefined', memory.getItem('chua-co') === null);
check('length counts the keys', memory.length === 2, memory.length);
check('key(i) returns the key name', memory.key(0) === 'tong' && memory.key(1) === 'loc');
check('an out-of-range key() gives null', memory.key(9) === null && memory.key(-1) === null);

memory.setItem('tong', 'sang');
check('overwriting adds no new key', memory.getItem('tong') === 'sang' && memory.length === 2);

memory.setItem('so', 12);
check('values are always stored as strings, like real storage', memory.getItem('so') === '12');

memory.removeItem('loc'); // "tong" and "so" remain
check(
  'one key can be removed',
  memory.getItem('loc') === null && memory.length === 2,
  memory.length,
);

memory.clear();
check('clear empties it', memory.length === 0 && memory.getItem('tong') === null);

// The two storages must be SEPARATE: one shared bag would let "session" data outlive the tab.
deniedWindow.localStorage.setItem('chung', 'a');
check(
  'localStorage and sessionStorage are distinct stores',
  deniedWindow.sessionStorage.getItem('chung') === null,
);

// Real storage has no Object prototype behind it, so `"toString" in storage` is false. A plain object
// used as the bag would make `getItem("toString")` return a FUNCTION, which innocent code could mistake
// for saved data.
check(
  'a key named like an Object property still gives null',
  deniedWindow.localStorage.getItem('toString') === null &&
    deniedWindow.localStorage.getItem('__proto__') === null,
);

// ---------- 2. Working real storage: left untouched ----------
function makeRealStorage() {
  const entries = {};
  return {
    THAT: true,
    getItem: (key) => (key in entries ? entries[key] : null),
    setItem: (key, value) => {
      entries[key] = String(value);
    },
    removeItem: (key) => {
      delete entries[key];
    },
    _soKhoa: () => Object.keys(entries).length,
  };
}
const healthyWindow = { localStorage: makeRealStorage(), sessionStorage: makeRealStorage() };
healthyWindow.localStorage.setItem('da-luu-tu-truoc', 'quan-trong');
applyPatch(healthyWindow);
const realStorage = healthyWindow.localStorage;
check('the real storage is KEPT, not swapped for the stand-in', realStorage.THAT === true);
check('previously saved data is intact', realStorage.getItem('da-luu-tu-truoc') === 'quan-trong');
check(
  'the probe leaves no junk behind',
  realStorage.getItem('__naota_thu__') === null && realStorage._soKhoa() === 1,
  realStorage._soKhoa(),
);

// ---------- 3. Storage exists but every write throws (Safari private mode, quota full) ----------
// Checking only that `window.localStorage` exists misses exactly this case, and then the page script
// dies just as before, this time on its first setItem.
function makeFullStorage() {
  return {
    HONG: true,
    getItem: () => null,
    setItem: () => {
      throw new Error('QuotaExceededError');
    },
    removeItem: () => {},
  };
}
const quotaWindow = { localStorage: makeFullStorage(), sessionStorage: makeFullStorage() };
applyPatch(quotaWindow);
check('a storage that throws on write is swapped too', quotaWindow.localStorage.HONG === undefined);
quotaWindow.localStorage.setItem('a', '1');
check('and the stand-in really accepts writes', quotaWindow.localStorage.getItem('a') === '1');

if (failed.length) {
  console.log(`\nFAIL ${failed.length} muc: ` + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_kho_luu_tru_trang_chia_se: tat ca pass');
