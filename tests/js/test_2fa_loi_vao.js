/* Two-factor sign-in has to be FINDABLE from the Settings page, not only from the Account page.

       node tests/js/test_2fa_loi_vao.js

   Naota has TWO account settings surfaces, for historical reasons rather than by design:

   1. The **Account** page (console.js renderAccount): everything, including the 2FA setup
      flow with its QR code.
   2. The **"Tài khoản đăng nhập"** block inside #quickSet (index.html), embedded into the
      **Settings** page at render time: only change password, sign out, turn sign-in off.

   2FA was once added to (1) and forgotten in (2). The damage was not "a missing button": a user
   opened Settings, saw an account block with no word about 2FA, and concluded Naota did not
   have it, while it had been working all day. A security feature nobody can find is worth
   nothing.

   This file guards three things:

   1. **There is an entry point in (2).** That is the main point.
   2. **It is only a PATH, not a copy.** The QR flow must exist in exactly one place. Two
      copies of a security flow mean two places to update on every change, and whichever one
      is forgotten becomes a hole.
   3. **Cache busting was bumped.** If console.js/console.css change without a higher ?v=, the
      browser keeps the old copy and the fix simply never arrives. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(path.resolve(__dirname, '..', '..'), 'dashboard');
const readDashboard = (...parts) => fs.readFileSync(path.join(dashboardDir, ...parts), 'utf8');
const indexHtml = readDashboard('index.html');
const consoleJs = readDashboard('console.js');
const consoleCss = readDashboard('console.css');
// The Vietnamese wording now lives in the i18n dictionary, so a check has to cover both
// halves: the UI uses the RIGHT key, and that key in vi.json carries the RIGHT sentence.
const viStrings = JSON.parse(readDashboard('i18n', 'vi.json'));

const failedNames = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedNames.push(label);
}

// ---- 1. The entry point exists, inside the account block of #quickSet ----
check('index.html có điểm neo #setTfaRow', /id="setTfaRow"/.test(indexHtml));
const quickSettings = indexHtml.slice(indexHtml.indexOf('id="quickSet"'));
const accountBlock = quickSettings.slice(quickSettings.indexOf('Tài khoản đăng nhập'));
const anchorAt = accountBlock.indexOf('id="setTfaRow"');
check(
  "điểm neo nằm trong khối 'Tài khoản đăng nhập', không lạc sang khối khác",
  anchorAt >= 0 && anchorAt < accountBlock.indexOf('</div>\n      </div>') + 4000,
);
check(
  'console.js có hàm đổ nội dung vào điểm neo',
  /async function renderTfaRow\(/.test(consoleJs),
);

// The call must come BEFORE the [data-settings-go] wiring loop: the button sits in the block
// just embedded and gets its action from that loop. Called later, the button shows up but
// does nothing, the quietest kind of breakage.
const renderCallAt = consoleJs.indexOf('await renderTfaRow()');
const wiringLoopAt = consoleJs.search(/\w+\.querySelectorAll\(['"]\[data-settings-go\]['"]\)/);
check('renderSettings có gọi renderTfaRow', renderCallAt > 0);
check(
  'CANARY: lời gọi đứng trước vòng nối [data-settings-go], không thì nút bấm không chạy',
  renderCallAt > 0 && wiringLoopAt > 0 && renderCallAt < wiringLoopAt,
);

// ---- 2. Only a path; the setup flow is NOT duplicated ----
const statusRowSource = consoleJs.slice(
  consoleJs.indexOf('async function renderTfaRow('),
  consoleJs.indexOf('async function renderSettings('),
);
check('nút dùng lại đường chuyển trang có sẵn', /data-settings-go="account"/.test(statusRowSource));
// Forbid by ENDPOINT, not by a bare word: the status row DOES read `totp_recovery_left` to
// show how many codes are left, and that is reading state, not a second flow. Banning the bare
// word "recovery" would turn the canary red on exactly what it ought to allow.
const setupFlowMarkers = [
  '/auth/2fa/start',
  '/auth/2fa/enable',
  '/auth/2fa/disable',
  '/auth/2fa/recovery',
  'qr_svg',
  'hienMaKhoiPhuc',
];
for (const marker of setupFlowMarkers) {
  check(
    `CANARY: không có bản sao luồng bật ('${marker}' không có trong dòng trạng thái)`,
    !statusRowSource.includes(marker),
  );
}
check('chỉ đọc trạng thái qua /auth/status', /fetch\(['"]\/auth\/status['"]\)/.test(statusRowSource));
// With no password yet there is nothing to stack a second factor on: say what comes first
// instead of offering a dead button.
check('chưa có mật khẩu thì nhắc đặt mật khẩu trước', /needs_setup/.test(statusRowSource));
check(
  'và ở trạng thái đó không hiện nút bấm',
  statusRowSource.indexOf('needs_setup') < statusRowSource.indexOf('data-settings-go="account"'),
);
check(
  'có cảnh báo khi mã khôi phục gần hết',
  statusRowSource.includes('cs.tfa_row_low') &&
    (viStrings['cs.tfa_row_low'] || '').includes('sắp hết'),
);

// The real setup flow must stay on the Account page; do not move it here by mistake.
check('luồng quét QR vẫn ở trang Tài khoản', consoleJs.includes('/auth/2fa/start'));

// ---- 3. Styling and cache busting ----
check('console.css có kiểu cho dòng trạng thái', /\.set-tfa\s*\{/.test(consoleCss));
function versionParam(pattern) {
  const found = indexHtml.match(pattern);
  return found ? Number(found[1]) : -1;
}
check(
  'index.html đã tăng ?v= của console.js (không thì người dùng giữ bản cũ)',
  versionParam(/console\.js\?v=(\d+)/) >= 99,
);
check('index.html đã tăng ?v= của console.css', versionParam(/console\.css\?v=(\d+)/) >= 42);

console.log('');
if (failedNames.length) {
  console.log(`${failedNames.length} test HỎNG: ` + failedNames.join(', '));
  process.exit(1);
}
console.log('Mọi mục của 2fa_loi_vao đều qua.');
