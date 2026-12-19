// Trang Models: thẻ nhà cung cấp đã kết nối đứng trên, thẻ chưa kết nối xuống dưới.
// Phần dò mã bên dưới đối chiếu đúng biểu thức sắp xếp trong console.js, nên ai sửa console.js
// mà quên file này thì test báo ngay, không âm thầm lệch đi.
const fs = require('fs');
const path = require('path');

const repoRoot = path.resolve(__dirname, '..', '..');
const consoleSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'console.js'), 'utf8');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}
const has = (snippet) => consoleSource.includes(snippet);
const matches = (pattern) => pattern.test(consoleSource);

// Phần 1: console.js phải dựng đúng cơ chế.
check(
  'renderModels gọi /claude/status để biết Claude đăng nhập thật hay chưa',
  matches(
    /claudeState = await \(await fetch\('\/claude\/status', \{ signal: abort\.signal \}\)\)\.json\(\)/,
  ) && has('const claudeOn = !!(claudeState && claudeState.connected);'),
);
// Lời gọi này chặn lần vẽ đầu. Trước đây không có giới hạn thời gian: `claude` treo thì fetch
// cũng treo mãi (không reject nên catch không cứu), trang đứng ở "Đang tải...". Phía
// freshSettings đã có AbortController từ lâu, chỗ này cũng phải có.
check(
  'có hạn chờ, claude treo cũng không đứng màn hình',
  matches(/const (\w+) = new AbortController\(\)[\s\S]{0,200}\1\.abort\(\)[\s\S]{0,400}\/claude\/status/),
);
// Cùng kind "cli" có hai bộ não (Claude Code, Gemini CLI). /claude/status chỉ nói về Claude,
// nên dùng nó cho cả hai thì thẻ Gemini có thể báo sai trạng thái. Phân biệt theo id, không theo kind.
check(
  'provOn: chỉ anthropic-cli theo claudeOn, các thẻ khác theo configured',
  matches(/const provOn = \((\w+)\) => \(\1\.id === 'anthropic-cli' \? claudeOn : !!\1\.configured\)/),
);
check(
  'sắp xếp có phân định hoà theo vị trí gốc (ổn định ở mọi engine)',
  matches(
    /\.sort\(\((\w+), (\w+)\) => \(?provOn\(\2\.p\) - provOn\(\1\.p\)\)? \|\| \(?\1\.i - \2\.i\)?\)/,
  ),
);
// Thẻ đã đăng nhập đi theo thứ tự dùng mà server trả về; thẻ còn lại giữ danh sách đã sắp.
check(
  'thẻ chưa kết nối dùng danh sách đã sắp xếp',
  has('const disabledList = vendorList.filter((entry) => ordering.indexOf(entry.id) < 0);') &&
    has('disabledList.map((entry) => provCard(entry, null))'),
);
check(
  'thẻ đã đăng nhập theo đúng thứ tự server gửi',
  has('const ordering = (R.order || []).filter(') &&
    has('const connList = ordering.map(pById);') &&
    has('connList.map((entry, ix) =>'),
);
check(
  'hộp đổi model việc nền chỉ liệt kê nhà đã đăng nhập',
  matches(
    /openModelPicker\(\s*c\.connList,\s*\{ provider: c\.bgCfg\.provider, model: c\.bgCfg\.model \}/,
  ),
);
// Chỉ soi chỗ GỌI hàm; dòng khai báo `function openModelPicker(providers, ...)` vẫn được phép.
check(
  'không còn chỗ nào vẽ thẳng mảng providers chưa sắp',
  !has('providers.map(provCard)') && !matches(/=>\s*openModelPicker\(providers,/),
);

// Phần 2: chạy thử cùng biểu thức sắp xếp đó trên dữ liệu mẫu.
function sortedIds(providers, claudeOn) {
  const isConnected = (provider) =>
    provider.id === 'anthropic-cli' ? claudeOn : !!provider.configured;
  return providers
    .map((provider, index) => ({ p: provider, i: index }))
    .sort((a, b) => isConnected(b.p) - isConnected(a.p) || a.i - b.i)
    .map((entry) => entry.p.id);
}

// [id, kind, configured]. Với anthropic-cli server luôn trả configured=true (không có key_field).
// gemini-cli cùng kind "cli" nhưng configured là thật (server đọc file đăng nhập Google), nên
// không được đi theo claudeOn.
const sampleRows = [
  ['anthropic-cli', 'cli', true],
  ['openai-oauth', 'oauth', false],
  ['gemini-cli', 'cli', true],
  ['openrouter', 'api', false],
  ['anthropic-api', 'api', false],
  ['openai', 'api', false],
  ['gemini', 'api', true],
  ['groq', 'api', true],
];
const providers = sampleRows.map(([id, kind, configured]) => ({ id, kind, configured }));
const originalIds = providers.map((provider) => provider.id);
const withAllConfigured = (configured) =>
  providers.map((provider) => ({ ...provider, configured }));
const sameOrder = (actual, expected) => JSON.stringify(actual) === JSON.stringify(expected);

check(
  'nhóm đã kết nối lên đầu, trong mỗi nhóm giữ thứ tự gốc',
  sameOrder(sortedIds(providers, true), [
    'anthropic-cli',
    'gemini-cli',
    'gemini',
    'groq',
    'openai-oauth',
    'openrouter',
    'anthropic-api',
    'openai',
  ]),
);

// Lý do phải hỏi /claude/status: chỉ tin configured thì Claude chưa đăng nhập vẫn đứng đầu.
check(
  'Claude chưa đăng nhập thì xuống nhóm dưới',
  sameOrder(sortedIds(providers, false), [
    'gemini-cli',
    'gemini',
    'groq',
    'anthropic-cli',
    'openai-oauth',
    'openrouter',
    'anthropic-api',
    'openai',
  ]),
);

// Chốt chặn đúng lỗi vừa sửa: Gemini CLI đã đăng nhập phải ở nhóm trên dù Claude chưa đăng nhập.
// Dùng claudeOn cho cả kind "cli" là nó bị kéo xuống oan.
check(
  'CANARY: Gemini CLI đã đăng nhập vẫn đứng đầu khi Claude chưa đăng nhập',
  sortedIds(providers, false)[0] === 'gemini-cli',
);

check(
  'không có thẻ nào kết nối thì giữ nguyên thứ tự gốc',
  sameOrder(sortedIds(withAllConfigured(false), false), originalIds),
);
check(
  'tất cả đều kết nối thì cũng giữ nguyên thứ tự gốc',
  sameOrder(sortedIds(withAllConfigured(true), true), originalIds),
);

if (failures.length) {
  console.log('\nFAIL - test_prov_order: ' + failures.length + ' loi');
  process.exit(1);
}
console.log('\nOK - test_prov_order: tat ca pass');
