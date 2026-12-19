/* Trang Tích hợp, tab Token API: nơi duy nhất tạo được thông tin đăng nhập cho Naota CLI.

       node tests/js/test_token_api_ui.js

   Mỗi token là một cửa mới vào máy chủ đang mở ra Internet, và đây là chỗ người dùng gặp nó lần
   đầu. Ba điều sau mà hỏng thì không có lỗi nào hiện ra, nên phải canh:

   1. **Bản thô chỉ có đúng một lần.** Máy chủ lưu token đã băm, `/auth/tokens` không bao giờ trả
      bản thô. UI mà lấy `t.token` từ danh sách thì token cũ nào cũng hiện "undefined", và người
      dùng tưởng token hỏng chứ không hiểu là vốn không xem lại được. Bản thô chỉ được đọc từ phản
      hồi của lệnh TẠO.
   2. **Nói ngay là không xem lại được**, đúng lúc token hiện ra. Nói sau là đã muộn.
   3. **Thu hồi phải hỏi lại.** Bấm nhầm là một máy đang chạy mất kết nối tức thì, và không có
      đường quay lại vì token cũ đã băm, không dựng lại được. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepo = (...parts) => fs.readFileSync(path.join(repoRoot, ...parts), 'utf8');
const consoleSrc = readRepo('dashboard', 'console.js');
const consoleCss = readRepo('dashboard', 'console.css');
// Chữ tiếng Việt của dashboard nằm ở từ điển i18n: console.js gọi `window.t("khoa")`, câu chữ ở
// vi.json. Vì vậy khẳng định nào về LỜI trang nói cũng phải soi hai đầu: mã dùng đúng khoá, và
// khoá đó chứa đúng câu. Soi một đầu là test có lỗ.
const viStrings = JSON.parse(readRepo('dashboard', 'i18n', 'vi.json'));
const viText = (key) => String(viStrings[key] || '');
const saysInCode = (key, phrase) => consoleSrc.includes(key) && viText(key).includes(phrase);

const failures = [];
const check = (label, passed) => {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
};
// `from` may be a string or a RegExp (when the quote style of the source should not matter).
const sliceConsole = (from, to) =>
  consoleSrc.slice(
    typeof from === 'string' ? consoleSrc.indexOf(from) : consoleSrc.search(from),
    consoleSrc.indexOf(to),
  );

// ===== 1. Có tab Token API trong trang Tích hợp =====
check(
  'trang Tích hợp có tab Token API',
  /data-wh-tab="tokens"[^>]*>\$\{ic\(['"]key-round['"]\)\}<span>\$\{esc\(t\(['"]cs\.ac_tk_head['"]\)\)\}<\/span>/.test(
    consoleSrc,
  ) && /Token API/.test(viText('cs.ac_tk_head')),
);
check('có ô nhập tên token', /id="tkName"/.test(consoleSrc));
check('có ô chọn phạm vi', /id="tkScope"/.test(consoleSrc));
check(
  'đúng hai phạm vi máy chủ chấp nhận',
  /value="chat"/.test(consoleSrc) && /value="full"/.test(consoleSrc),
);
check('có nút tạo', /id="tkCreate"/.test(consoleSrc));

// Dùng đúng ba endpoint máy chủ có, không bịa thêm đường.
check(
  'tạo token gọi POST /auth/tokens',
  /fetch\(['"]\/auth\/tokens['"], \{ method: ['"]POST['"], body: (\w+) \}\)/.test(consoleSrc),
);
check('xem danh sách gọi GET /auth/tokens', /fetch\(['"]\/auth\/tokens['"]\)/.test(consoleSrc));
check(
  'thu hồi gọi đúng đường',
  /fetch\(['"]\/auth\/tokens\/revoke['"], \{ method: ['"]POST['"], body: (\w+) \}\)/.test(consoleSrc),
);

// ===== 2. Bản thô: hiện một lần và nói rõ là một lần =====
const createBlock = sliceConsole(
  /document\.getElementById\(['"]tkCreate['"]\)\.onclick/,
  'async function renderTokens()',
);
check('cắt được khối tạo token', createBlock.length > 200);
// Biến được escape ra màn hình phải đúng là biến nhận phản hồi của POST /auth/tokens.
const createReplyPattern = /(\w+) = await \(await fetch\(['"]\/auth\/tokens['"], \{ method: ['"]POST['"]/;
const shownTokenVar = (createBlock.match(/esc\((\w+)\.token \|\|/) || [])[1];
const createReplyVar = (createBlock.match(createReplyPattern) || [])[1];
check(
  'bản thô lấy từ phản hồi của lệnh tạo',
  /esc\((\w+)\.token \|\| (""|'')\)/.test(createBlock) &&
    createReplyPattern.test(createBlock) &&
    shownTokenVar === createReplyVar,
);
check(
  'CANARY: nói thẳng là rời trang thì không xem lại được',
  createBlock.includes('cs.ac_tk_new_hd') && /không xem lại được/.test(viText('cs.ac_tk_new_hd')),
);
check('có nút sao chép, vì token dài gõ tay dễ sai', /id="tkCopy"/.test(createBlock));
check('chỉ luôn cách dán vào máy bên kia', /naota login /.test(createBlock));

// Danh sách không có bản thô: máy chủ chỉ trả tên, tiền tố, phạm vi và mốc dùng. Đọc t.token ở đây
// là token cũ nào cũng thành "undefined" và người dùng tưởng nó hỏng.
const listBlock = sliceConsole(
  'async function renderTokens()',
  'let _toastTimer = 0;',
);
// Tên biến mà .map() của danh sách gán cho từng token.
const tokenVar = (listBlock.match(/\.map\(\(?(\w+)\)? =>/) || [])[1] || 't';
check('cắt được khối danh sách', listBlock.length > 200);
check(
  'CANARY: danh sách không tìm đọc bản thô',
  !new RegExp('\\b' + tokenVar + '\\.token\\b').test(listBlock),
);
check(
  'danh sách hiện tiền tố để nhận ra token',
  new RegExp('\\b' + tokenVar + '\\.prefix').test(listBlock),
);
// Soi điều kiện chứ không soi tên trường: `last_used_at` còn nằm ở nhánh in ngày, nên chỉ tìm tên
// trường thì một dòng ghim cứng `const dung = false` vẫn lọt. Mà đó đúng là thứ làm mọi token
// trông như chưa ai dùng, tức là giấu đi một token lạ đang chạy.
check(
  'trạng thái đã dùng do chính dữ liệu máy chủ quyết định',
  new RegExp('Number\\(' + tokenVar + '\\.last_used_at\\) > 0').test(listBlock),
);
check(
  'token chưa dùng lần nào cũng ghi rõ',
  listBlock.includes('cs.tk_never_used') && /chưa dùng lần nào/.test(viText('cs.tk_never_used')),
);
check(
  'chưa có token nào thì nói ra, không bỏ trống',
  listBlock.includes('cs.tk_empty') && /Chưa có token nào/.test(viText('cs.tk_empty')),
);

// ===== 3. Thu hồi không hoàn tác được =====
check(
  'CANARY: thu hồi có hỏi lại',
  /confirm\(window\.t\(['"]cs\.tk_revoke_confirm['"]\)\)/.test(listBlock) &&
    /^Thu hồi token này\?/.test(viText('cs.tk_revoke_confirm')),
);
check(
  'câu hỏi nói rõ hậu quả',
  listBlock.includes('cs.tk_revoke_confirm') &&
    /mất kết nối ngay/.test(viText('cs.tk_revoke_confirm')),
);
check('thu hồi xong thì vẽ lại danh sách', /renderTokens\(\);\s*\n\s*\};/.test(listBlock));

// ===== 4. Chưa tạo token là chưa có cửa nào =====
// Điểm an toàn quan trọng nhất của cả tính năng: không có token mặc định. Người dùng phải hiểu ngay
// là cửa này đóng cho tới khi chính họ mở.
check(
  'CANARY: nói rõ chưa tạo thì không có đường vào',
  saysInCode('cs.ac_tk_intro_b', 'chưa tạo thì không đường nào vào'),
);

// ===== 5. CSS đi kèm =====
check('khối token mới có kiểu riêng cho khỏi bị lướt qua', /\.tk-new \{/.test(consoleCss));
check('bản thô bôi đen được cả cụm', /user-select: all/.test(consoleCss));
check('hàng token có kiểu', /\.tk-row \{/.test(consoleCss));

// ===== 6. Tài liệu và CLI phải chỉ đúng trang =====
// Lỗi thật, phát hiện ngay ngày ra bản: tài liệu và lời nhắc của `naota login` đều ghi
// "Cài đặt > Token API", trong khi mục đó do renderAccount() vẽ, tức trang Tài khoản. Người dùng
// vào Cài đặt, không thấy, rồi kết luận tính năng chưa có. Không có dòng lỗi nào, đọc bằng mắt
// cũng trượt, chỉ test mới bắt được. Sau đó thẻ token chuyển sang trang Tích hợp: renderTokenPanel
// vẽ, renderWebhooks gắn vào tab Token API, trang Tài khoản không còn mang nó.
const accountBlock = sliceConsole('async function renderAccount(', 'async function renderTfa(');
const webhooksBlock = sliceConsole('async function renderWebhooks(', 'async function renderLearn(');
const tokenPanelBlock = sliceConsole('function renderTokenPanel(', 'async function renderTokens()');
check(
  'mục Token API do renderTokenPanel vẽ',
  /function renderTokenPanel\(\w+\)/.test(consoleSrc) && /id="tkCreate"/.test(tokenPanelBlock),
);
check(
  'trang Tích hợp gắn mục đó vào tab Token API',
  /renderTokenPanel\(\w+\.querySelector\(['"]#whPanelTokens['"]\)\)/.test(webhooksBlock),
);
check(
  'trang Tài khoản không còn mục Token API',
  accountBlock.length > 500 && !/tkCreate|cs\.ac_tk_head/.test(accountBlock),
);
// Thanh rail chỉ có chừng 90px cho nhãn: "API & Webhook" bị cắt thành "API & Webh...", nên trang
// tên là "Tích hợp" và dòng phụ nhắc cả hai cửa.
check(
  'tên trang ngắn, dòng phụ nói rõ webhook và token API',
  viStrings['page.webhooks.label'] === 'Tích hợp' &&
    /webhook/i.test(viText('page.webhooks.sub')) &&
    /token API/.test(viText('page.webhooks.sub')),
);

const filesMentioningTokens = [
  ['cli/naota_cli/client.py', 'thông báo 401 của CLI'],
  ['cli/naota_cli/commands.py', 'lời nhắc lúc naota login'],
  ['docs/24-cli-terminal.md', 'tài liệu CLI'],
  ['docs/14-bao-mat-tai-khoan.md', 'tài liệu bảo mật'],
  ['docs/17-khac-phuc-su-co.md', 'tài liệu sự cố'],
];
for (const [relPath, description] of filesMentioningTokens) {
  const text = readRepo(relPath);
  check(
    `CANARY: ${description} không chỉ nhầm sang trang Cài đặt`,
    !/Cài đặt\s*(>|&gt;)\s*Token API/.test(text),
  );
  check(
    `${description} không còn chỉ về chỗ cũ (Tài khoản > Token API)`,
    !/Tài khoản\*?\*?\s*(>|&gt;)\s*Token API/.test(text),
  );
}
// Không chỉ "không sai" mà còn phải chỉ đúng chỗ.
const cliDoc = readRepo('docs', '24-cli-terminal.md');
check('tài liệu CLI chỉ đúng trang Tích hợp', /Tích hợp\*?\*?\s*(>|&gt;)\s*Token API/.test(cliDoc));

// ===== 7. Có link sang tài liệu, và link đó phải còn sống =====
// Cầm chuỗi `nts_...` mà không biết bước tiếp là `pip install naota-cli` thì token vừa tạo vô dụng.
// Link chết cũng hỏng lặng lẽ: đổi tên file tài liệu, trang vẫn vẽ bình thường, chỉ người bấm mới
// gặp 404. Nên soi cả hai đầu.
const linkedDocs = [
  ['docs/24-cli-terminal.md', 'tài liệu CLI'],
  ['docs/14-bao-mat-tai-khoan.md', 'tài liệu bảo mật'],
];
for (const [relPath, description] of linkedDocs) {
  check(`thẻ Token API có link tới ${description}`, consoleSrc.includes('/blob/main/' + relPath));
  check(
    `CANARY: ${description} vẫn còn ở đúng đường đó`,
    fs.existsSync(path.join(repoRoot, relPath)),
  );
}
check(
  'link mở tab mới, không kéo người dùng rời dashboard',
  /24-cli-terminal\.md" target="_blank" rel="noopener"/.test(consoleSrc),
);
check('token vừa hiện là chỉ luôn cách cài CLI', /pip install naota-cli/.test(createBlock));
check('khối link có kiểu riêng', /\.tk-docs \{/.test(consoleCss));

console.log('');
if (failures.length) {
  console.log('THẤT BẠI ' + failures.length + ': ' + failures.join(', '));
  process.exit(1);
}
console.log('OK - test_token_api_ui: tất cả pass');
