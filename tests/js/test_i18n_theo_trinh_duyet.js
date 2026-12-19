/* Khi chưa ai chọn ngôn ngữ, giao diện đi theo ngôn ngữ của trình duyệt.

    python tests/run.py i18n_theo_trinh_duyet

   Bộ mặt của Naota là tiếng Anh: người lạ mở dashboard lần đầu phải thấy ngôn ngữ trình duyệt của
   họ (có từ điển thì dùng, không có thì tiếng Anh), không phải tiếng Việt.

   Ba chỗ dễ hỏng mà file này canh:
     1. Người dùng Việt cũ có trình duyệt để tiếng Anh bị đổi ngôn ngữ mà không hay. console.js chặn
        việc này: máy chưa chọn thì `ui_lang` đã lưu trên server thắng phần đoán.
     2. Lượt init() đoán theo trình duyệt (bất đồng bộ, chậm) về sau lượt init("vi") rồi ghi đè lên.
     3. Thứ tiếng thứ ba dịch chưa xong rơi thẳng về tiếng Việt, thứ người đọc không hiểu.

   Nạp thật i18n/index.js với window, navigator, fetch giả, từ điển đọc thật trên đĩa. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');
const i18nIndexPath = path.join(repoRoot, 'dashboard/i18n/index.js');

const failures = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

const viStrings = JSON.parse(readRepo('dashboard/i18n/vi.json'));
const enStrings = JSON.parse(readRepo('dashboard/i18n/en.json'));
const hasPlaceholder = (text) => /[{}]/.test(text);

// Một khoá có ở cả hai từ điển mà hai bản khác nhau: nhìn chữ là biết nó đến từ từ điển nào.
const markerKey = Object.keys(viStrings).find(
  (key) => key in enStrings && viStrings[key] !== enStrings[key] && !hasPlaceholder(viStrings[key]),
);

/* Dựng môi trường giả mới rồi nạp lại index.js.
   browserLangs: danh sách ngôn ngữ của trình duyệt; saved: giá trị đã lưu trong localStorage;
   dictionaries: những file từ điển "có trên server"; viDelayMs: cho vi.json về chậm. */
function loadI18n({
  browserLangs = [],
  saved = '',
  dictionaries = { vi: viStrings, en: enStrings },
  viDelayMs = 0,
} = {}) {
  const storage = { v: saved };
  global.localStorage = {
    getItem: () => storage.v,
    setItem: (_key, value) => {
      storage.v = value;
    },
  };
  global.document = { documentElement: { setAttribute() {} }, querySelectorAll: () => [] };
  global.window = { addEventListener() {}, dispatchEvent() {} };
  global.CustomEvent = function () {};
  // Node 21+ có sẵn `navigator` là getter chỉ đọc (language luôn "en-US"); gán thẳng thì không ăn
  // mà cũng không báo, nên phải định nghĩa lại.
  Object.defineProperty(global, 'navigator', {
    value: { languages: browserLangs, language: browserLangs[0] || '' },
    configurable: true,
    writable: true,
  });
  global.fetch = (url) => {
    const found = /\/static\/i18n\/(\w+)\.json/.exec(String(url));
    const lang = found && found[1];
    const dictionary = found && dictionaries[lang];
    const response = { ok: !!dictionary, json: () => Promise.resolve(dictionary || {}) };
    // vi.json về chậm để dựng lại cảnh hai lượt init chồng nhau.
    if (lang === 'vi' && viDelayMs) {
      return new Promise((resolve) => setTimeout(() => resolve(response), viDelayMs));
    }
    return Promise.resolve(response);
  };
  delete require.cache[require.resolve(i18nIndexPath)];
  require(i18nIndexPath);
  return { i18n: global.window.NaotaI18n, storage };
}
const wait = (ms = 30) => new Promise((resolve) => setTimeout(resolve, ms));

// Nạp, đợi lượt init tự chạy xong, trả về đối tượng i18n và chỗ lưu.
async function loadAndSettle(options) {
  const loaded = loadI18n(options);
  await wait();
  return loaded;
}

async function main() {
  check('có một khoá khác nhau giữa vi và en để làm mốc', !!markerKey);

  // ----- 1. Chưa chọn: đi theo trình duyệt -----
  let { i18n, storage } = await loadAndSettle({ browserLangs: ['vi-VN', 'en-US'] });
  check('trình duyệt vi-VN thì giao diện tiếng Việt', i18n.lang() === 'vi', i18n.lang());
  check('đoán theo trình duyệt thì daChon() là false', i18n.daChon() === false);
  check('đoán thì không ghi vào localStorage, vì chưa ai chọn', storage.v === '');

  ({ i18n } = await loadAndSettle({ browserLangs: ['en-GB'] }));
  check('trình duyệt en-GB thì tiếng Anh', i18n.lang() === 'en', i18n.lang());
  check(
    'tiếng Anh thì chữ lấy từ bản tiếng Anh',
    i18n.t(markerKey) === enStrings[markerKey],
    i18n.t(markerKey),
  );

  const browserCases = [
    [
      ['fr-FR', 'de'],
      'en',
      'trình duyệt không khớp từ điển nào thì tiếng Anh, không phải tiếng Việt',
    ],
    [['ja', 'vi'], 'vi', 'bỏ qua thứ tiếng chưa có, lấy thứ tiếng kế tiếp có từ điển'],
    [[], 'en', 'không biết gì về trình duyệt thì tiếng Anh'],
  ];
  for (const [browserLangs, expected, label] of browserCases) {
    ({ i18n } = await loadAndSettle({ browserLangs }));
    check(label, i18n.lang() === expected, i18n.lang());
  }

  // ----- 2. Đã chọn thì giữ, trình duyệt nói gì cũng vậy -----
  ({ i18n } = await loadAndSettle({ browserLangs: ['en-US'], saved: 'vi' }));
  check(
    'máy đã lưu vi thì vẫn tiếng Việt dù trình duyệt tiếng Anh',
    i18n.lang() === 'vi',
    i18n.lang(),
  );
  check('đã lưu thì daChon() là true', i18n.daChon() === true);

  // Tiếng Đức đã bị gỡ: máy nào lưu "de" sẽ thấy tiếng Anh, gắn nhãn tiếng Anh chứ không phải "de".
  const germanDevice = await loadAndSettle({ browserLangs: ['de-DE'], saved: 'de' });
  i18n = germanDevice.i18n;
  check('ngôn ngữ đã lưu mà không còn từ điển thì ra tiếng Anh', i18n.lang() === 'en', i18n.lang());
  check(
    'lựa chọn đã lưu vẫn để nguyên (tải hỏng không được xoá nó)',
    germanDevice.storage.v === 'de',
    germanDevice.storage.v,
  );
  check('chữ hiện là tiếng Anh', i18n.t(markerKey) === enStrings[markerKey], i18n.t(markerKey));

  // Chọn đúng ngôn ngữ đang được đoán: vẫn phải lưu lại thành một lựa chọn.
  ({ i18n, storage } = await loadAndSettle({ browserLangs: ['en-US'] }));
  await i18n.setLang('en');
  check('chọn đúng ngôn ngữ đang đoán thì vẫn ghi localStorage', storage.v === 'en', storage.v);
  check('và daChon() chuyển thành true', i18n.daChon() === true);

  // ----- 3. Thứ tự rơi: thứ tiếng thứ ba, rồi en, rồi vi, cuối cùng là chính khoá -----
  const thirdLanguage = { [markerKey]: 'XX!' };
  const viOnlyKey = Object.keys(viStrings).find((key) => !(key in enStrings)); // thường không có
  ({ i18n } = await loadAndSettle({
    browserLangs: ['xx'],
    dictionaries: { vi: viStrings, en: enStrings, xx: thirdLanguage },
  }));
  check('trình duyệt xx và có xx.json thì chọn xx', i18n.lang() === 'xx', i18n.lang());
  check('khoá có trong xx thì dùng bản xx', i18n.t(markerKey) === 'XX!', i18n.t(markerKey));
  const untranslatedKey = Object.keys(enStrings).find(
    (key) =>
      key !== markerKey && viStrings[key] !== enStrings[key] && !hasPlaceholder(enStrings[key]),
  );
  check(
    'khoá xx chưa dịch rơi về tiếng Anh, không về tiếng Việt',
    i18n.t(untranslatedKey) === enStrings[untranslatedKey],
    i18n.t(untranslatedKey),
  );
  if (viOnlyKey) {
    check(
      'khoá chỉ có ở vi vẫn ra chữ, không ra mã khoá',
      i18n.t(viOnlyKey) === viStrings[viOnlyKey],
    );
  }
  check('khoá không có ở đâu thì trả lại chính khoá', i18n.t('khong.ton.tai') === 'khong.ton.tai');

  // ----- 4. Hai lượt init chồng nhau: lượt gọi sau cùng thắng -----
  ({ i18n } = loadI18n({ browserLangs: ['en-US'], viDelayMs: 40 }));
  // Lượt init() tự chạy lúc nạp file (đoán en) vẫn đang dở.
  await i18n.init('vi');
  await wait(80);
  check("init('vi') gọi sau không bị lượt đoán trình duyệt đè", i18n.lang() === 'vi', i18n.lang());
  check('và chữ là tiếng Việt', i18n.t(markerKey) === viStrings[markerKey], i18n.t(markerKey));

  delete global.window;

  // ----- 5. Hai phần còn lại của cơ chế nằm ngoài index.js -----
  const consoleSrc = readRepo('dashboard/console.js');
  check(
    'console.js: máy chưa chọn thì dùng ui_lang của server (giữ người dùng cũ)',
    /!i18n\.daChon\(\)/.test(consoleSrc) &&
      /settings\.locale && settings\.locale\.ui_lang/.test(consoleSrc) &&
      /await i18n\.setLang\(serverLang\)/.test(consoleSrc),
  );
  check(
    'console.js: giá trị server tự ghi theo trình duyệt không áp sang thiết bị khác',
    /ui_lang_nguon\) !== ['"]tu_dong['"]/.test(consoleSrc) && /if \(srvChon && /.test(consoleSrc),
  );
  check(
    'console.js: server chưa có ui_lang thì ghi ngôn ngữ vừa đoán lên (qua uiLangForServer)',
    /saveSetting\(['"]locale['"], \{\s*ui_lang: uiLangForServer\(i18n\.lang\(\), settings\),\s*tu_dong: true,?\s*\}\)/.test(
      consoleSrc,
    ),
  );

  // ----- 6. Từ điển chỉ có ở dashboard (cộng đồng góp, như tiếng Đức) -----
  // Server chỉ biết vi và en, mã lạ bị ép thành tiếng Việt. Vì thế chỗ nào ghi ui_lang lên server
  // cũng phải qua uiLangForServer (lưu tiếng Anh cho từ điển chỉ có ở dashboard), và hai ô chọn
  // phải liệt kê được nó.
  const extractFunction = (name) => {
    const start = consoleSrc.indexOf('function ' + name + '(');
    const end = consoleSrc.indexOf('\n\t}\n', start);
    return consoleSrc.slice(start, end + 3);
  };
  const helpers = new Function(
    [extractFunction('uiLangChoices'), extractFunction('uiLangForServer')].join('\n') +
      '\nreturn { uiLangChoices, uiLangForServer };',
  )();
  const settings = {
    lang_list: [{ ma: 'vi' }, { ma: 'en' }],
    ui_lang_list: [{ ma: 'vi' }, { ma: 'en' }, { ma: 'de', chi_giao_dien: true }],
  };
  check(
    'uiLangForServer: từ điển chỉ có ở dashboard lưu lên server là tiếng Anh, không thành tiếng Việt',
    helpers.uiLangForServer('de', settings) === 'en',
    helpers.uiLangForServer('de', settings),
  );
  check(
    'uiLangForServer: ngôn ngữ server biết thì giữ nguyên',
    helpers.uiLangForServer('vi', settings) === 'vi' &&
      helpers.uiLangForServer('en', settings) === 'en',
  );
  check(
    'uiLangChoices: ô chọn có tiếng Đức; server cũ chưa trả ui_lang_list thì dùng lang_list',
    helpers.uiLangChoices(settings).some((choice) => choice.ma === 'de') &&
      helpers.uiLangChoices({ lang_list: settings.lang_list }).length === 2,
  );
  // Từ 1.46.1 ô ngôn ngữ ở thanh bên trở lại cạnh Cài đặt, nên có ba chỗ ghi: thanh bên, Cài
  // đặt, tự đoán.
  const serverWrites = consoleSrc.match(/ui_lang: uiLangForServer\(/g) || [];
  check(
    'console.js: không còn chỗ nào ghi thẳng ui_lang mà chưa qua uiLangForServer',
    !/ui_lang: (sel|selUi|picker|uiPicker)\.value/.test(consoleSrc) &&
      !/ui_lang: (I|IC)\.lang\(\)/.test(consoleSrc) &&
      serverWrites.length === 3,
  );
  check(
    'console.js: ô chọn ngôn ngữ giao diện (trang Cài đặt) lấy danh sách từ uiLangChoices',
    (consoleSrc.match(/uiLangChoices\(settings\)/g) || []).length >= 2,
  );
  const configSrc = readRepo('server/config.py');
  check('config.py: bản cài mới có ui_lang mặc định rỗng', /'ui_lang': '',/.test(configSrc));

  console.log('');
  if (failures.length) {
    console.log('THẤT BẠI ' + failures.length + ' mục');
    process.exit(1);
  }
  console.log('OK - test_i18n_theo_trinh_duyet: tất cả pass');
}

main().catch((err) => {
  console.log('FAIL ' + ((err && err.stack) || err));
  process.exit(1);
});
