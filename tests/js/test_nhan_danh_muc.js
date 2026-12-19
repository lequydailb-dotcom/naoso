/* Category and group labels must follow the interface language.

       node tests/js/test_nhan_danh_muc.js

   A UI pass found three spots still in Vietnamese after switching to English: the category
   filter chips on the Connections page ("Văn phòng", "Nhắn tin"...), the left group column of
   Naota Store, and the "Khác" group in the sidebar. All three take their text FROM DATA (the
   catalog, the package store) rather than the dictionary, and that same text doubles as the
   filter KEY, so it cannot simply be changed at the source.

   The fix: `NaotaI18n.catLabel(raw)` looks the raw name up backwards in the base dictionary.
   When some `cat.*` key has a Vietnamese value equal to the raw name, that key's translation
   is used. This test LOADS the real i18n/index.js with a fake window and fetch, serves the two
   dictionary files straight from disk, and calls the function in both languages. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readJson = (rel) => JSON.parse(fs.readFileSync(path.join(repoRoot, rel), 'utf8'));

const failedLabels = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failedLabels.push(label);
}

const dictionaries = {
  en: readJson('dashboard/i18n/en.json'),
  vi: readJson('dashboard/i18n/vi.json'),
};

// Just enough browser surface for index.js to boot.
function installFakeBrowser() {
  let storedLang = '';
  global.localStorage = {
    getItem: () => storedLang,
    setItem: (key, value) => {
      storedLang = value;
    },
  };
  global.document = {
    documentElement: { setAttribute() {} },
    querySelectorAll: () => [],
  };
  global.window = { addEventListener() {}, dispatchEvent() {} };
  global.CustomEvent = function () {};
  global.fetch = (url) => {
    const langMatch = /\/static\/i18n\/(\w+)\.json/.exec(String(url));
    const dictionary = langMatch && dictionaries[langMatch[1]];
    return Promise.resolve({ ok: !!dictionary, json: () => Promise.resolve(dictionary || {}) });
  };
}

// [label, raw category name, expected label]; the actual value is printed on a miss.
const VIETNAMESE_CASES = [
  ["vi: 'Văn phòng' stays as is", 'Văn phòng', 'Văn phòng'],
  ["vi: the store's machine code 'ban-hang' turns into words", 'ban-hang', 'Bán hàng'],
];
const ENGLISH_CASES = [
  ["en: 'Văn phòng' -> Office", 'Văn phòng', 'Office'],
  ["en: 'Khác' -> Other", 'Khác', 'Other'],
  ["en: 'Nhắn tin' -> Messaging", 'Nhắn tin', 'Messaging'],
  ["en: 'ban-hang' -> Sales", 'ban-hang', 'Sales'],
];

// Every category name in the bundled catalog, for the "nothing left untranslated" sweep.
function catalogCategories() {
  const catalog = readJson('system/mcp-catalog.json');
  const entries = Array.isArray(catalog)
    ? catalog
    : catalog.connectors || Object.values(catalog)[0] || [];
  return new Set(entries.map((entry) => entry && entry.category).filter(Boolean));
}

async function main() {
  installFakeBrowser();
  require(path.join(repoRoot, 'dashboard/i18n/index.js'));
  const i18n = global.window.NaotaI18n;
  const label = (raw) => i18n.catLabel(raw);
  check('index.js exports catLabel', i18n && typeof i18n.catLabel === 'function');

  await i18n.init('vi');
  for (const [name, raw, expected] of VIETNAMESE_CASES) {
    check(name, label(raw) === expected, label(raw));
  }
  check('vi: an unknown name is left alone', label('Nhóm tự đặt') === 'Nhóm tự đặt');
  check('empty in, empty out', label('') === '' && label(null) === '');

  await i18n.setLang('en');
  for (const [name, raw, expected] of ENGLISH_CASES) {
    check(name, label(raw) === expected, label(raw));
  }
  check('en: an unknown name is still left alone', label('Nhóm tự đặt') === 'Nhóm tự đặt');
  check(
    "en: the sidebar's 'Khác' group is translated",
    i18n.t('nav.group.khac') === 'Other',
    i18n.t('nav.group.khac'),
  );
  check(
    "en: Ollama's .dmg hint is translated",
    /dmg/.test(i18n.t('ol.mac_hint')) && !/hoặc/.test(i18n.t('ol.mac_hint')),
  );

  // Each category shipped in the catalog and the bundled store must translate, so no
  // Vietnamese chip slips into an English page.
  const untranslated = [...catalogCategories()].filter(
    (name) => label(name) === name && /[ăâđêôơư]/i.test(name),
  );
  check(
    'every category in mcp-catalog.json has an English label',
    untranslated.length === 0,
    untranslated.join(', '),
  );

  console.log('');
  if (failedLabels.length) {
    console.log('FAILED ' + failedLabels.length + ' item(s)');
    process.exit(1);
  }
  console.log('OK - test_nhan_danh_muc: everything holds');
}

main().catch((err) => {
  console.log('FAIL ' + ((err && err.stack) || err));
  process.exit(1);
});
