/* Cột nhóm cho trang Agents và Workflows, dùng CHUNG khung với trang Skills.

       node tests/js/test_nhom_agent_workflow.js

   Trang Skills có cột nhóm từ lâu; Agents và Workflows thì không, nên brain dùng vài tháng
   là hai danh sách phẳng vài chục dòng phải dò bằng mắt. Việc này mở cột nhóm cho cả hai.

   Điều đáng canh KHÔNG phải là "có cột nhóm hay chưa" mà là CÓ ĐÚNG MỘT khung. Chép khung
   lọc ra ba bản cho ba trang thì ba bản trôi lệch nhau ngay lần sửa đầu tiên: sửa cách bỏ
   dấu ở trang này, quên hai trang kia, và người dùng gặp một trang tìm được "viet email"
   còn trang bên cạnh thì không. Đây đúng là bài học của khối chọn skill trong màn sửa Agent
   (xem test_chon_skill_va_phan_trang.js), nên phần lớn test này canh chuyện dùng chung.

   trình sửa TRỢ LÝ không còn ô nhóm: gom nhóm trợ lý chỉ còn một chỗ duy nhất là
   thanh nhóm ở cột trái trang Cộng sự. Phần C canh đúng điều đó, cả hai phía (form không gửi
   `group`, và trang Cộng sự bỏ miếng vá đồng bộ ngược).

   Phần cuối canh một bẫy MẤT CHỮ trong form sửa Workflow: render() chạy lại mỗi lần thêm
   hoặc xoá bước, nên ô nào lấy value từ `w` sẽ bị vẽ đè về giá trị cũ, im lặng. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const SRC = fs.readFileSync(path.join(ROOT, 'dashboard', 'studio.js'), 'utf8');
const WS = fs.readFileSync(path.join(ROOT, 'dashboard', 'workspace.js'), 'utf8');

const fails = [];
const check = (name, cond, extra) => {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') + name + (cond || extra === undefined ? '' : '  [' + extra + ']'),
  );
  if (!cond) fails.push(name);
};

// ============================================================
// A. Chạy THẬT khung nhóm dùng chung (không chỉ soi chữ trong file)
// ============================================================
// Bóc đúng khối dùng chung rồi chạy nó với vài hàm giả (t/ic/LOC), để test bắt được lỗi
// hành vi chứ không chỉ lỗi thiếu chữ.
const i0 = SRC.indexOf('\tconst DEFAULT_GROUP =');
// Mốc cuối khối là tiêu đề phần Workflows. Trước đây lấy `function switchTab(`, nhưng hàm đó
// đã bỏ cùng lúc Studio ba-tab tan thành các trang riêng của rail, và mốc biến mất thì cả khối
// bóc ra rỗng - test đỏ vì lý do chẳng liên quan gì tới khung nhóm.
const i1 = SRC.indexOf('\t// ---------- Workflows ----------');
check('tìm thấy khối khung nhóm dùng chung', i0 !== -1 && i1 > i0);

const esc = (s) =>
  (s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
const KHOI = SRC.slice(i0, i1);
const B = new Function(
  'escHtml',
  't',
  'ic',
  'uiLocale',
  KHOI +
    '\n return { DEFAULT_GROUP, groupOf, countGroups, filterByGroup, groupFrameHtml, groupDatalist };',
)(
  esc,
  (k) => k,
  () => '',
  () => 'vi-VN',
);
const M = {
  NHOM_MD: B.DEFAULT_GROUP,
  nhomCua: B.groupOf,
  demNhom: B.countGroups,
  locTheoNhom: B.filterByGroup,
  khungNhomHtml: B.groupFrameHtml,
  nhomDatalist: B.groupDatalist,
};

check('nhóm mặc định là Chung', M.NHOM_MD === 'Chung');
check('thiếu group → Chung', M.nhomCua({ name: 'a' }) === 'Chung');
check('group rỗng/toàn khoảng trắng → Chung', M.nhomCua({ group: '   ' }) === 'Chung');
check('group có khoảng trắng thừa được cắt', M.nhomCua({ group: ' Marketing ' }) === 'Marketing');

const DS = [
  { slug: 'viet-email', name: 'Viết email', group: 'Marketing', role: 'soạn email' },
  { slug: 'chot-don', name: 'Chốt đơn', group: 'Bán hàng', role: 'trả lời khách' },
  { slug: 'cu', name: 'Agent cũ', role: 'chưa xếp nhóm' },
];
const dem = M.demNhom(DS);
check(
  'đếm theo nhóm đúng',
  dem['Marketing'] === 1 && dem['Bán hàng'] === 1 && dem['Chung'] === 1,
  JSON.stringify(dem),
);

const blob = (a) => `${a.name} ${a.slug} ${a.role || ''}`;
check('nhóm ALL không lọc gì', M.locTheoNhom(DS, { cat: 'ALL', q: '' }, blob).length === 3);
check(
  'lọc đúng nhóm',
  M.locTheoNhom(DS, { cat: 'Bán hàng', q: '' }, blob)
    .map((x) => x.slug)
    .join() === 'chot-don',
);
check(
  'mục chưa xếp nhóm nằm trong Chung (không biến mất)',
  M.locTheoNhom(DS, { cat: 'Chung', q: '' }, blob)
    .map((x) => x.slug)
    .join() === 'cu',
);
// Gõ không dấu vẫn ra: người dùng gõ nhanh trên điện thoại hiếm khi bỏ dấu đầy đủ.
check(
  'tìm không dấu ra kết quả có dấu',
  M.locTheoNhom(DS, { cat: 'ALL', q: 'viet email' }, blob).length === 1,
);
check(
  'tìm hoạt động cùng lúc với lọc nhóm',
  M.locTheoNhom(DS, { cat: 'Marketing', q: 'chot' }, blob).length === 0,
);

const html = M.khungNhomHtml(
  DS,
  { cat: 'ALL', q: '' },
  { bodyId: 'agCards', bodyCls: 'cards', searchId: 'agSearch', searchPh: 'tìm' },
);
check(
  'khung có đủ chip nhóm',
  html.includes('Marketing') && html.includes('Bán hàng') && html.includes('Chung'),
);
check('khung có ô tìm đúng id', html.includes('id="agSearch"'));
check(
  'khung chừa chỗ cho danh sách của từng trang',
  html.includes('id="agCards"') && html.includes('class="cards"'),
);
check(
  'chip ALL đếm đúng tổng số',
  /data-cat="ALL"[\s\S]*?<span class="n">3</,
  html.match(/data-cat="ALL"[\s\S]{0,120}<span class="n">3</) !== null,
);

// iPhone screenshot: past three groups the chip row ran off a phone screen. On a phone the frame
// shows ONE dropdown instead, with the same choices, counts and selection as the desktop column.
check(
  'phone dropdown lists every group with its count',
  /<select class="gr-sel"/.test(html) &&
    /<option value="ALL" selected>studio\.all \(3\)<\/option>/.test(html) &&
    /<option value="Marketing">Marketing \(1\)<\/option>/.test(html),
  html.match(/<select[\s\S]*?<\/select>/),
);
const htmlSel = M.khungNhomHtml(
  DS,
  { cat: 'Bán hàng', q: '' },
  { bodyId: 'b', searchId: 's', searchPh: '' },
);
check('the dropdown marks the chosen group', /<option value="Bán hàng" selected>/.test(htmlSel));
check(
  'choosing in the dropdown redraws like a tap on a chip',
  /dropdown\.onchange = \(\) => \{\s*state\.cat = dropdown\.value;\s*o\.redraw\(\);\s*\}/.test(
    SRC,
  ) &&
    /cat\.onclick = \(\) => \{\s*state\.cat = cat\.dataset\.cat;\s*o\.redraw\(\);\s*\}/.test(SRC),
);
check(
  'phone CSS hides the chips and shows the dropdown at 16px',
  /@media \(max-width:860px\)\{[\s\S]*?\.gr-side \.sec,\.gr-side \.gr-cat\{display:none\}[\s\S]*?\.gr-sel\{[^}]*font-size:16px/.test(
    SRC,
  ) && /\.gr-pick\{display:none\}/.test(SRC),
);

// Tên nhóm do người dùng gõ vào frontmatter, nên nó là chữ NGƯỜI LẠ có thể gửi qua gói .zip
// chia sẻ năng lực. Nhét thẳng vào innerHTML là một lỗ XSS.
const hiem = M.khungNhomHtml(
  [{ slug: 'x', name: 'x', group: '<img src=x onerror=alert(1)>' }],
  { cat: 'ALL', q: '' },
  { bodyId: 'b', searchId: 's', searchPh: '' },
);
check('tên nhóm được escape trước khi vào HTML', !hiem.includes('<img src=x'));
check(
  'gợi ý nhóm trong form cũng escape',
  !M.nhomDatalist([{ group: '"><script>' }], 'l').includes('<script>'),
);

// ============================================================
// B. CẢ BA trang dùng đúng MỘT khung đó
// ============================================================
check('khung nhóm chỉ có MỘT bản', (SRC.match(/function groupFrameHtml\(/g) || []).length === 1);
for (const [trang, state, oId] of [
  ['Workflows', 'workflowView', 'wfSearch'],
  ['Agents', 'agentView', 'agSearch'],
  ['Skills', 'skillView', 'skSearch'],
]) {
  check(
    `trang ${trang} có trạng thái nhóm + ô tìm riêng`,
    new RegExp(`const ${state} = \\{\\s*cat: 'ALL',\\s*q: ''`).test(SRC) &&
      SRC.includes(`searchId: '${oId}'`),
  );
  check(
    `trang ${trang} vẽ bằng khung chung`,
    new RegExp(`groupFrameHtml\\(all, ${state},`).test(SRC),
  );
  check(
    `trang ${trang} nối sự kiện bằng hàm chung`,
    new RegExp(`wireGroupFrame\\(panel, ${state},`).test(SRC),
  );
}
// Không còn khung riêng của trang Skills (lớp .sk2 cũ) sống song song với khung chung.
check('CANARY: không còn khung nhóm riêng của trang Skills', !SRC.includes('class="sk2-side"'));

check('thẻ agent hiện nhóm của nó', SRC.includes('class="ag-group"'));
check('hàng workflow hiện nhóm của nó', SRC.includes('class="wf-group"'));
check(
  'bấm Chọn tất cả chỉ lấy mục ĐANG HIỆN (đúng nhóm + đúng ô tìm)',
  SRC.includes('visibleWorkflows().map((wf) => wf.slug)') &&
    SRC.includes('visibleAgents().map((agent) => agent.slug)'),
);

// ============================================================
// C. Form: chọn nhóm được, và gửi kèm lúc lưu
// ============================================================
for (const [ten, oId, list] of [['Workflow', 'wfGroup', 'wfGroupList']]) {
  check(`form ${ten} có ô nhập nhóm`, SRC.includes(`id="${oId}"`));
  check(
    `form ${ten} gợi ý nhóm đang có (khỏi đẻ Marketing và marketing song song)`,
    SRC.includes(`groupDatalist(`) && SRC.includes(`'${list}'`),
  );
}
check('lưu Workflow gửi kèm group', /group: fields\.group\.trim\(\) \|\| DEFAULT_GROUP/.test(SRC));

// ---- Trình sửa TRỢ LÝ không còn ô nhóm ----
// Ghi nhận: "xoá nhóm ở đây vì đã có phần gom nhóm rồi". Hai chỗ cùng đặt một field thì
// chỗ nào cũng ghi đè được chỗ kia: đổi nhóm ở cột trái rồi bấm Lưu trong form là nhóm nhảy
// về giá trị cũ, im lặng - đúng lỗi phải vá bằng dongBoNhomForm() suốt từ 0.59.2. Gom nhóm
// nay chỉ còn MỘT chỗ, nên miếng vá đó cũng phải biến mất theo.
check(
  'form Agent KHÔNG còn ô nhóm',
  !SRC.includes('id="agGroupSel"') && !SRC.includes('id="agGroup"'),
);
check(
  'lưu Agent KHÔNG gửi group (server giữ nguyên nhóm đang có)',
  !/group:/.test(
    SRC.slice(SRC.indexOf('function agentSaveFields('), SRC.indexOf('function showLoadError(')),
  ),
);
check(
  'trang Cộng sự bỏ luôn miếng vá đồng bộ nhóm vào form',
  !WS.includes('function dongBoNhomForm'),
);
check(
  'gom nhóm trợ lý vẫn còn NGUYÊN ở cột trái (thanh nhóm + menu Chuyển sang nhóm)',
  WS.includes('id="wsGroup"') && /menuButton\('folder', t\('ws\.move_group'\)/.test(WS),
);

// ---- Bẫy mất chữ trong form Workflow ----
// render() chạy lại mỗi lần thêm/xoá/đảo bước. Ô nào đọc value từ `w` sẽ bị vẽ đè về giá trị
// cũ: gõ tên workflow rồi bấm "+ Bước" là mất tên, không một thông báo nào.
const iw = SRC.indexOf('async function editWorkflow(');
const FNW = SRC.slice(iw, SRC.indexOf('\n\t// ---------- Agents ----------', iw));
check(
  'form Workflow giữ tên/mô tả/nhóm trong biến, không đọc lại từ w mỗi lần vẽ',
  /const fields = \{\s*name: wf \? wf\.name \|\| '' : '',/.test(FNW) &&
    /group: wf \? groupOf\(wf\) : DEFAULT_GROUP,/.test(FNW) &&
    /value="\$\{escHtml\(fields\.name\)\}"/.test(FNW),
);
check(
  'captureSteps() hứng cả ba ô trước khi vẽ lại',
  /if \(nameInput\) fields\.name = nameInput\.value;/.test(FNW) &&
    /if \(groupInput\) fields\.group = groupInput\.value;/.test(FNW) &&
    /const change = \(mutate\) => \{\s*readForm\(\);/.test(FNW),
);
check(
  'CANARY: ô tên/mô tả không còn lấy giá trị thẳng từ w',
  !/value="\$\{escHtml\(wf \?/.test(FNW),
);

if (fails.length) {
  console.log(`\nFAIL ${fails.length} muc: ` + fails.join(', '));
  process.exit(1);
}
console.log('\nOK - test_nhom_agent_workflow: tat ca pass');
