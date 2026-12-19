/* Reminder to add Naota to the phone's Home Screen, at most ONCE A DAY.

       node tests/js/test_nhac_them_vao_man_hinh.js

   The request: "on a phone that has not added it yet, show that popup again once every day".

   Why this is worth it and not just an app-install ad: iOS only delivers push notifications to
   a page that was added to the Home Screen (iOS 16.4+). Someone using Naota in plain Safari
   never receives background results and nothing tells them why. The "Open as app" button on
   the status bar only appears where beforeinstallprompt exists (Chrome/Edge), so iOS, where it
   matters most, is exactly where there is no button.

   Easy mistakes this file locks down:

   1. The ONE-DAY rhythm, with the timestamp written the MOMENT it shows rather than when the
      user taps: closing it by reloading must count as reminded, or every F5 pops it again.
   2. A permanent way out. Nagging someone who decided not to install teaches them to dismiss
      without reading, and the time it matters gets dismissed too.
   3. iOS has no install button to press. Drawing an "Install" button in Safari promises
      something that does not exist; there the user is pointed through Share, then Add to Home.
   4. Only ONE place may catch beforeinstallprompt. The browser fires it once per session and it
      can be used once; two listeners means one of them loses.

   Five cases were tried for real in Chromium emulating iPhone and Android while building it
   (first show after exactly 12 seconds, reminded 2h ago stays quiet, 25h ago shows again,
   turned off never shows, and "Install Naota" calls prompt() and then stops for good).
*/
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const readRepo = (relative) => fs.readFileSync(path.join(REPO, relative), 'utf8');

// Strip comments BEFORE searching. The header of install-nudge.js retells the very phrases the
// assertions below look for ("Chia sẻ", "Thêm vào MH chính", "beforeinstallprompt"), so a search
// of the raw file passes thanks to prose, not code. That trap already fired once: the Vietnamese
// strings all moved to the i18n dictionary and two iOS assertions stayed green because they
// matched a comment. Explaining in comments is a GOOD habit of this repo; tests just must not
// rely on it.
function stripComments(source) {
  const noBlocks = source.replace(/\/\*[\s\S]*?\*\//g, '');
  const keptLines = noBlocks.split('\n').filter((line) => !line.trim().startsWith('//'));
  // Trailing comments go too, without cutting through a URL ("https://...").
  return keptLines.map((line) => line.replace(/(^|[^:])\/\/.*$/, '$1')).join('\n');
}

const nudge = stripComments(readRepo('dashboard/install-nudge.js'));
const app = readRepo('dashboard/app.js');
const html = readRepo('dashboard/index.html');
const css = readRepo('dashboard/style.css');

// Interface text lives in the i18n dictionary, so wording checks look at BOTH sides: the .js
// calls the right key, and that key in vi.json holds the right sentence. Either side alone is
// an empty pass: key only lets the sentence change to anything, text only lets the key vanish.
const VI = JSON.parse(readRepo('dashboard/i18n/vi.json'));
const codeUsesKey = (key) =>
  nudge.indexOf('"' + key + '"') !== -1 || nudge.indexOf("'" + key + "'") !== -1;
const keySays = (key, phrase) => (VI[key] || '').indexOf(phrase) !== -1;
const wordingHolds = (key, phrase) => codeUsesKey(key) && keySays(key, phrase);

const failures = [];
// `detail` is printed next to a failing label to show what was actually found.
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failures.push(label);
}

// The number after "<file>?v=" in index.html, or 0 when missing.
function cacheVersion(file) {
  const escaped = file.replace(/[.\-]/g, '\\$&');
  const found = html.match(new RegExp(escaped + '\\?v=(\\d+)'));
  return Number((found || [])[1] || 0);
}

// The body of `function <name>()` up to its closing brace (two-space or tab indent).
function functionBody(pattern) {
  return (nudge.match(pattern) || [''])[0];
}

// ---- 1. The one-day rhythm ----
check('mốc một ngày tính bằng 24 giờ thật', /ONE_DAY_MS\s*=\s*24 \* 60 \* 60 \* 1000/.test(nudge));
check('nhớ lần nhắc gần nhất trong localStorage', nudge.indexOf('naota.install.nhac_luc') !== -1);
check('chỉ hiện lại khi đã qua đủ một ngày', /Date\.now\(\) - shownAt >= ONE_DAY_MS/.test(nudge));
const stampWrite = nudge.indexOf('save(LAST_SHOWN_KEY');
const laterButton = nudge.indexOf("querySelector('#inudSau')");
check(
  'CANARY: ghi mốc NGAY LÚC HIỆN, không đợi người dùng bấm nút nào',
  /save\(LAST_SHOWN_KEY, String\(Date\.now\(\)\)\);/.test(nudge) && stampWrite < laterButton,
);

// ---- 2. A permanent way out ----
check("có nút 'Đừng nhắc nữa'", wordingHolds('instl.tat', 'Đừng nhắc nữa'), VI['instl.tat']);
check('tắt hẳn thì không bao giờ hiện lại', /load\(OPTED_OUT_KEY\) === ["']1["']\) return false/.test(nudge));
check(
  'cài xong rồi thì thôi nhắc, kể cả khi sau này mở lại bằng tab thường',
  /addEventListener\(["']appinstalled["'][\s\S]{0,80}save\(OPTED_OUT_KEY, ["']1["']\)/.test(nudge),
);

// ---- 3. Only the right people: on a phone, and NOT installed yet ----
// Since 17/11/2026 (owner: "it pops up right after sign-in, annoying; let me use it a bit
// first") there is no timer from page load any more; only real usage time counts, 3 minutes.
const usageGate = /if \(usedMs\(\) < NEEDED_USE_MS\) return;\s*if \(isCovered\(\) \|\| isTyping\(\)\) return;/;
check(
  'đã chạy dạng app thì không nhắc',
  /display-mode: standalone/.test(nudge) && /navigator\.standalone/.test(nudge),
);
check(
  'chỉ nhắc trên điện thoại (màn hẹp hoặc cảm ứng)',
  /max-width: 860px/.test(nudge) && /pointer: coarse/.test(nudge),
);
check(
  'CANARY: ba điều kiện đi cùng nhau trước khi vẽ',
  /function wanted\(\) \{\s*return isPhone\(\) && !runningAsApp\(\) && isDue\(\);/.test(nudge) &&
    /function tryShow\(\) \{\s*if \(!wanted\(\)\) return;/.test(nudge),
);
check(
  'không bung ngay lúc mở trang: không còn hẹn giờ cố định từ lúc tải',
  !/CHO_TRUOC_KHI_HIEN/.test(nudge) && !/setTimeout\((thu|tryShow)/.test(nudge),
);
check(
  'chỉ nhắc khi đã dùng thật đủ 3 phút, cộng dồn và lưu lại qua các lần mở',
  /NEEDED_USE_MS\s*=\s*3 \* 60 \* 1000/.test(nudge) &&
    nudge.indexOf('naota.install.da_dung_ms') !== -1 &&
    usageGate.test(nudge),
);
check(
  'CANARY: màn đăng nhập, bộ cài đặt lần đầu (.modal-overlay.open) hay ngăn kéo menu đang mở thì không đếm, không nhắc',
  /\.modal-overlay\.open/.test(nudge) && /nav-open/.test(nudge),
);
check(
  'chỉ đếm khi trang đang hiện và người dùng vừa chạm hay gõ trong 1 phút',
  /visibilityState !== ["']hidden["']/.test(nudge) &&
    /ACTIVE_WINDOW_MS/.test(nudge) &&
    /["']pointerdown["'], ["']keydown["'], ["']touchstart["']/.test(nudge),
);
check('không bung giữa lúc đang gõ', /function isTyping\(\)/.test(nudge) && /TEXTAREA/.test(nudge));

// ---- 4. The RIGHT instructions for each browser ----
const iosSteps = ['instl.ios1_b', 'instl.ios2_b', 'instl.ios3_b'];
check('iOS: mã vẽ đủ ba bước của đường dẫn Safari', iosSteps.every(codeUsesKey));
const wordingRows = [
  ["iOS: khoá bước 1 nói đúng nút 'Chia sẻ'", 'instl.ios1_b', 'Chia sẻ'],
  ["iOS: khoá bước 2 nói đúng 'Thêm vào MH chính'", 'instl.ios2_b', 'Thêm vào MH chính'],
];
for (const [label, key, phrase] of wordingRows) check(label, wordingHolds(key, phrase), VI[key]);
check(
  'CANARY: iOS KHÔNG được vẽ nút Cài (Safari không có hộp cài nào để mở)',
  /canPrompt && !ios \? .*inudCai/.test(nudge),
);
check(
  'CANARY: iPadOS khai mình là Mac - phải soi maxTouchPoints mới nhận ra',
  /MacIntel.*maxTouchPoints/.test(nudge),
);
check(
  'trình duyệt không có hộp cài thì chỉ đường qua menu, không hứa nút',
  wordingHolds('instl.menu2_b', 'Thêm vào màn hình chính'),
  VI['instl.menu2_b'],
);

// ---- 5. ONE shared beforeinstallprompt event with the status-bar button ----
// Look for the listener registration itself, not the word: the file names the event in a
// comment explaining why iOS has no install button, and that is not what is forbidden.
const promptListeners = app.match(/addEventListener\(\s*["']beforeinstallprompt["']/g) || [];
check('app.js mở NaotaInstall cho nơi khác dùng chung', /window\.NaotaInstall = \{/.test(app));
check(
  'CANARY: install-nudge KHÔNG tự bắt beforeinstallprompt (bắt hai nơi là mất một nơi)',
  !/addEventListener\(\s*["']beforeinstallprompt["']/.test(nudge),
);
check('và app.js vẫn là nơi DUY NHẤT bắt event đó', promptListeners.length === 1);
check(
  'popup mượn hộp cài qua NaotaInstall.moHopCai',
  /window\.NaotaInstall\.moHopCai\(\)/.test(nudge),
);
check(
  'moHopCai trả về CÓ CÀI HAY KHÔNG để còn quyết định thôi nhắc',
  /result && result\.outcome === 'accepted'/.test(app),
);

// ---- 6. Loading and styles ----
const sheetFromPanel = css.slice(css.indexOf('.inud-hop'));
check(
  'install-nudge.js được nạp trong index.html',
  html.indexOf('/static/install-nudge.js?v=') !== -1,
);
check(
  'có style cho bảng trượt',
  css.indexOf('.inud-hop') !== -1 && css.indexOf('.inud-wrap') !== -1,
);
check('chừa chỗ cho thanh cảm ứng dưới đáy iPhone', /safe-area-inset-bottom/.test(sheetFromPanel));
const versionFloors = [
  ['app.js đã bump ?v= (>= 96)', 'app.js', 96],
  ['style.css đã bump ?v= (>= 72)', 'style.css', 72],
];
for (const [label, file, floor] of versionFloors) {
  check(label, cacheVersion(file) >= floor, cacheVersion(file));
}

// ---- 7. The "Install on phone" button at the bottom of the menu ----
// Owner, 04/11/2026: a fixed button in the phone menu that opens the instructions and hides
// once installed. The daily reminder cannot replace it: anyone who pressed "Don't remind me"
// or closed it by accident would otherwise have no way back to the instructions.
const attachButton = functionBody(/function addMenuButton\(\)[\s\S]*?\n(?:\t| {2})\}/);
const openGuide = functionBody(/function openGuide\(\)[\s\S]*?\n(?:\t| {2})\}/);
check(
  'có hàm gắn nút vào chân menu',
  /\.rail-foot/.test(attachButton) && /rf-install/.test(attachButton),
);
check(
  'nút chỉ gắn trên ĐIỆN THOẠI và khi CHƯA chạy dạng app',
  /if \(!isPhone\(\) \|\| runningAsApp\(\)\) return;/.test(attachButton),
);
check(
  'nút KHÔNG đọc cờ Đừng nhắc nữa (cờ đó chỉ tắt lời nhắc tự bung)',
  !/OPTED_OUT_KEY|isDue|wanted/.test(attachButton),
);
check(
  'bấm nút mở thẳng hướng dẫn, bỏ qua nhịp một ngày',
  /btn\.onclick = openGuide;/.test(attachButton),
);
check(
  'moHuongDan vẽ popup ở chế độ tự mở (không có nút Đừng nhắc nữa)',
  /showGuide\(true\)/.test(openGuide) && /fromMenu \? ['"]{2}/.test(nudge),
);
check('moHuongDan đóng ngăn kéo menu trước khi mở', /nav-open/.test(openGuide));
check(
  'cài xong (appinstalled) thì gỡ nút',
  /addEventListener\(["']appinstalled["'], function \(\) \{[^}]*removeMenuButton\(\)/.test(nudge),
);
check(
  'nút được gắn ngay lúc trang nạp, không đợi đủ thời gian dùng như lời nhắc',
  /function start\(\) \{\s*addMenuButton\(\);/.test(nudge),
);
check(
  'nút dùng khoá i18n instl.rail',
  codeUsesKey('instl.rail') && keySays('instl.rail', 'Cài lên điện thoại'),
);
const hideOnDesktop =
  /@media \(min-width: 861px\) and \(pointer: fine\) \{ \.rail-foot \.rf-install \{ display: none; \} \}/;
check(
  'có style cho nút, ẩn trên máy tính',
  css.indexOf('.rail-foot .rf-install') !== -1 && hideOnDesktop.test(css),
);
check(
  'install-nudge.js đã bump ?v= (>= 2)',
  cacheVersion('install-nudge.js') >= 2,
  cacheVersion('install-nudge.js'),
);

// On a touch tablet or laptop the button sits in the 160px desktop rail, where "Install on
// phone" overflowed. There it shows a short label shaped like "Give a star", only the icon when
// the rail is folded; the phone drawer keeps the long label.
const desktopRailBlock = (css.match(
  /@media \(min-width: 861px\) \{\n  \.rail-foot \.rf-install \{[\s\S]*?\n\}/,
) || [''])[0];
const desktopRailRules = [
  /\.rail-foot \.rf-install \{ min-width: 0; min-height: 32px; gap: 6px; font-size: 13px; \}/,
  /\.rail-foot \.rf-install \.rf-install-chu \{ display: none; \}/,
  /\.rail-foot \.rf-install \.rf-install-short \{ display: inline; \}/,
  /\.rail\.collapsed \.rail-foot \.rf-install \{ flex: 0 0 auto; width: 32px; padding: 0; \}/,
];
check(
  'computer-width rail: short label, star-sized, icon only when folded',
  /rf-install-short">' \+\s*tr\(['"]instl\.rail_short['"]\)/.test(nudge) &&
    codeUsesKey('instl.rail_short') &&
    keySays('instl.rail_short', 'Cài app') &&
    css.includes('.rail-foot .rf-install .rf-install-short { display: none; }') &&
    desktopRailRules.every((rule) => rule.test(desktopRailBlock)),
);

console.log();
if (failures.length) {
  console.log('THAT BAI ' + failures.length + ': ' + failures.join(', '));
  process.exit(1);
}
console.log('OK - test_nhac_them_vao_man_hinh: tat ca pass');
