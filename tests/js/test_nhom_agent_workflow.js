/* Cột nhóm của trang Agents và trang Workflows, xài chung một khung với trang Skills.

       node tests/js/test_nhom_agent_workflow.js

   Skills có cột nhóm từ lâu, còn Agents và Workflows thì chưa: dùng brain vài tháng là hai danh
   sách phẳng mấy chục dòng, phải dò bằng mắt. Bản này mở cột nhóm cho cả hai trang.

   Cái cần canh không phải "đã có cột nhóm chưa" mà là "chỉ có MỘT khung". Ba trang mà ba bản
   khung lọc thì lần sửa đầu đã lệch: sửa cách bỏ dấu ở một trang, quên hai trang còn lại, và
   người dùng thấy trang này tìm ra "viet email" còn trang kế bên thì không. Khối chọn skill của
   màn sửa Agent từng dính đúng chuyện này (xem test_chon_skill_va_phan_trang.js), nên phần lớn
   file canh chuyện dùng chung.

   Trình sửa TRỢ LÝ không còn ô nhóm nữa: xếp nhóm trợ lý chỉ làm ở thanh nhóm cột trái trang
   Cộng sự. Phần C canh cả hai phía của việc đó (form không gửi `group`, trang Cộng sự gỡ miếng
   vá đồng bộ ngược).

   Cuối file canh một chỗ làm mất chữ trong form sửa Workflow: render() chạy lại mỗi lần thêm
   hay xoá bước, ô nào lấy value từ `w` sẽ bị vẽ đè về giá trị cũ mà không báo gì. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (file) => fs.readFileSync(path.join(repoRoot, 'dashboard', file), 'utf8');
const studioSrc = readDashboard('studio.js');
const workspaceSrc = readDashboard('workspace.js');

const failures = [];
const check = (label, passed, detail) => {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
};

// ===== A. Chạy thật khung nhóm dùng chung =====
// Cắt đúng khối dùng chung rồi chạy với vài hàm giả (t, ic, LOC), để bắt được lỗi hành vi chứ
// không chỉ lỗi thiếu chữ.
const blockStart = studioSrc.indexOf('\tconst DEFAULT_GROUP =');
// Mốc kết thúc là tiêu đề phần Workflows. Trước kia dùng `function switchTab(`, nhưng hàm đó mất
// khi Studio ba tab tách thành các trang riêng trên rail; mốc mất là khối cắt ra rỗng và test đỏ
// vì một lý do không dính gì tới khung nhóm.
const blockEnd = studioSrc.indexOf('\t// ---------- Workflows ----------');
check('thấy khối khung nhóm dùng chung', blockStart !== -1 && blockEnd > blockStart);

const htmlEscapes = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const escapeHtml = (text) => (text || '').replace(/[&<>"']/g, (ch) => htmlEscapes[ch]);
const exposeNames =
  '\n return { DEFAULT_GROUP, groupOf, countGroups, filterByGroup, groupFrameHtml, groupDatalist };';
const buildGroupKit = new Function(
  'escHtml',
  't',
  'ic',
  'uiLocale',
  studioSrc.slice(blockStart, blockEnd) + exposeNames,
);
const builtKit = buildGroupKit(
  escapeHtml,
  (key) => key,
  () => '',
  () => 'vi-VN',
);
// Các phép kiểm bên dưới vẫn gọi theo tên cũ, nên ánh xạ tên mới của studio.js về tên đó.
const kit = {
  NHOM_MD: builtKit.DEFAULT_GROUP,
  nhomCua: builtKit.groupOf,
  demNhom: builtKit.countGroups,
  locTheoNhom: builtKit.filterByGroup,
  khungNhomHtml: builtKit.groupFrameHtml,
  nhomDatalist: builtKit.groupDatalist,
};

check('nhóm mặc định tên là Chung', kit.NHOM_MD === 'Chung');
check('không có group thì vào Chung', kit.nhomCua({ name: 'a' }) === 'Chung');
check('group chỉ toàn khoảng trắng thì vào Chung', kit.nhomCua({ group: '   ' }) === 'Chung');
check('khoảng trắng hai đầu group bị cắt', kit.nhomCua({ group: ' Marketing ' }) === 'Marketing');

const sampleAgents = [
  { slug: 'viet-email', name: 'Viết email', group: 'Marketing', role: 'soạn email' },
  { slug: 'chot-don', name: 'Chốt đơn', group: 'Bán hàng', role: 'trả lời khách' },
  { slug: 'cu', name: 'Agent cũ', role: 'chưa xếp nhóm' },
];
const groupCounts = kit.demNhom(sampleAgents);
check(
  'đếm số mục từng nhóm đúng',
  groupCounts['Marketing'] === 1 && groupCounts['Bán hàng'] === 1 && groupCounts['Chung'] === 1,
  JSON.stringify(groupCounts),
);

const searchText = (agent) => `${agent.name} ${agent.slug} ${agent.role || ''}`;
const filterSlugs = (cat, q) =>
  kit
    .locTheoNhom(sampleAgents, { cat, q }, searchText)
    .map((agent) => agent.slug)
    .join();
const filterCount = (cat, q) => kit.locTheoNhom(sampleAgents, { cat, q }, searchText).length;
check('chọn ALL thì không lọc bớt', filterCount('ALL', '') === 3);
check('chọn một nhóm thì chỉ còn nhóm đó', filterSlugs('Bán hàng', '') === 'chot-don');
check('mục chưa có nhóm nằm ở Chung, không mất', filterSlugs('Chung', '') === 'cu');
// Trên điện thoại người ta gõ nhanh, ít khi bỏ dấu đủ, nên gõ không dấu cũng phải ra.
check('gõ không dấu tìm ra tên có dấu', filterCount('ALL', 'viet email') === 1);
check('ô tìm và nhóm lọc cùng lúc', filterCount('Marketing', 'chot') === 0);

const allFrame = kit.khungNhomHtml(
  sampleAgents,
  { cat: 'ALL', q: '' },
  { bodyId: 'agCards', bodyCls: 'cards', searchId: 'agSearch', searchPh: 'tìm' },
);
check(
  'khung vẽ đủ chip của các nhóm',
  allFrame.includes('Marketing') && allFrame.includes('Bán hàng') && allFrame.includes('Chung'),
);
check('ô tìm mang đúng id', allFrame.includes('id="agSearch"'));
check(
  'khung chừa chỗ để mỗi trang đổ danh sách của mình',
  allFrame.includes('id="agCards"') && allFrame.includes('class="cards"'),
);
// Lưu ý: tham số thứ hai ở đây là một biểu thức chính quy (luôn đúng), phép so khớp thật nằm ở
// chỗ chú thích kèm theo. Giữ nguyên như bản trước để không đổi phép kiểm.
check(
  'chip ALL ghi đúng tổng số',
  /data-cat="ALL"[\s\S]*?<span class="n">3</,
  allFrame.match(/data-cat="ALL"[\s\S]{0,120}<span class="n">3</) !== null,
);

// Ảnh chụp iPhone: quá ba nhóm là hàng chip tràn khỏi màn hình. Trên điện thoại khung đổi sang
// MỘT ô chọn, cùng lựa chọn, cùng số đếm, cùng mục đang chọn như cột trên máy tính.
check(
  'ô chọn trên điện thoại liệt kê mọi nhóm kèm số đếm',
  /<select class="gr-sel"/.test(allFrame) &&
    /<option value="ALL" selected>studio\.all \(3\)<\/option>/.test(allFrame) &&
    /<option value="Marketing">Marketing \(1\)<\/option>/.test(allFrame),
  allFrame.match(/<select[\s\S]*?<\/select>/),
);
const salesFrame = kit.khungNhomHtml(
  sampleAgents,
  { cat: 'Bán hàng', q: '' },
  { bodyId: 'b', searchId: 's', searchPh: '' },
);
check('ô chọn đánh dấu nhóm đang chọn', /<option value="Bán hàng" selected>/.test(salesFrame));
check(
  'đổi ô chọn thì vẽ lại như bấm chip',
  /dropdown\.onchange = \(\) => \{\s*state\.cat = dropdown\.value;\s*o\.redraw\(\);\s*\}/.test(
    studioSrc,
  ) &&
    /cat\.onclick = \(\) => \{\s*state\.cat = cat\.dataset\.cat;\s*o\.redraw\(\);\s*\}/.test(studioSrc),
);
check(
  'CSS điện thoại giấu chip, hiện ô chọn cỡ chữ 16px',
  /@media \(max-width:860px\)\{[\s\S]*?\.gr-side \.sec,\.gr-side \.gr-cat\{display:none\}[\s\S]*?\.gr-sel\{[^}]*font-size:16px/.test(
    studioSrc,
  ) && /\.gr-pick\{display:none\}/.test(studioSrc),
);

// Tên nhóm là chữ người dùng gõ vào frontmatter, và có thể tới từ gói .zip chia sẻ năng lực của
// người lạ. Đổ thẳng vào innerHTML là lỗ XSS.
const hostileFrame = kit.khungNhomHtml(
  [{ slug: 'x', name: 'x', group: '<img src=x onerror=alert(1)>' }],
  { cat: 'ALL', q: '' },
  { bodyId: 'b', searchId: 's', searchPh: '' },
);
check('tên nhóm được escape trước khi vào HTML', !hostileFrame.includes('<img src=x'));
check(
  'danh sách gợi ý nhóm trong form cũng escape',
  !kit.nhomDatalist([{ group: '"><script>' }], 'l').includes('<script>'),
);

// ===== B. Cả ba trang đều dùng đúng khung đó =====
const frameDefinitions = studioSrc.match(/function groupFrameHtml\(/g) || [];
check('chỉ có một định nghĩa khung nhóm', frameDefinitions.length === 1);
const pages = [
  ['Workflows', 'workflowView', 'wfSearch'],
  ['Agents', 'agentView', 'agSearch'],
  ['Skills', 'skillView', 'skSearch'],
];
for (const [pageName, stateVar, searchId] of pages) {
  check(
    `trang ${pageName} có trạng thái nhóm và ô tìm của riêng nó`,
    new RegExp(`const ${stateVar} = \\{\\s*cat: 'ALL',\\s*q: ''`).test(studioSrc) &&
      studioSrc.includes(`searchId: '${searchId}'`),
  );
  check(
    `trang ${pageName} vẽ bằng khung chung`,
    new RegExp(`groupFrameHtml\\(all, ${stateVar},`).test(studioSrc),
  );
  check(
    `trang ${pageName} gắn sự kiện bằng hàm chung`,
    new RegExp(`wireGroupFrame\\(panel, ${stateVar},`).test(studioSrc),
  );
}
// Khung riêng cũ của Skills (lớp .sk2) không được sống song song với khung chung.
check('CANARY: khung nhóm riêng của Skills đã gỡ', !studioSrc.includes('class="sk2-side"'));

check('thẻ agent ghi nhóm của nó', studioSrc.includes('class="ag-group"'));
check('hàng workflow ghi nhóm của nó', studioSrc.includes('class="wf-group"'));
check(
  'Chọn tất cả chỉ lấy những mục đang hiện (đúng nhóm, đúng chữ tìm)',
  studioSrc.includes('visibleWorkflows().map((wf) => wf.slug)') &&
    studioSrc.includes('visibleAgents().map((agent) => agent.slug)'),
);

// ===== C. Form chọn được nhóm và gửi nhóm khi lưu =====
const formsWithGroup = [['Workflow', 'wfGroup', 'wfGroupList']];
for (const [formName, inputId, listId] of formsWithGroup) {
  check(`form ${formName} có ô nhập nhóm`, studioSrc.includes(`id="${inputId}"`));
  check(
    `form ${formName} gợi ý các nhóm sẵn có (tránh Marketing và marketing cùng tồn tại)`,
    studioSrc.includes(`groupDatalist(`) && studioSrc.includes(`'${listId}'`),
  );
}
check('lưu Workflow có gửi group', /group: fields\.group\.trim\(\) \|\| DEFAULT_GROUP/.test(studioSrc));

// Trình sửa trợ lý bỏ ô nhóm. Người dùng nói "xoá nhóm ở đây vì đã có phần gom nhóm rồi". Hai chỗ
// cùng ghi một trường thì chỗ này đè chỗ kia: đổi nhóm ở cột trái, bấm Lưu trong form, nhóm lặng lẽ
// về giá trị cũ. Lỗi đó phải vá bằng dongBoNhomForm() từ bản 0.59.2. Giờ chỉ còn một chỗ đặt nhóm,
// nên miếng vá cũng phải đi.
check(
  'form Agent hết ô nhóm',
  !studioSrc.includes('id="agGroupSel"') && !studioSrc.includes('id="agGroup"'),
);
check(
  'lưu Agent không gửi group, server giữ nhóm hiện có',
  !/group:/.test(
    studioSrc.slice(
      studioSrc.indexOf('function agentSaveFields('),
      studioSrc.indexOf('function showLoadError('),
    ),
  ),
);
check('trang Cộng sự gỡ miếng vá đồng bộ nhóm', !workspaceSrc.includes('function dongBoNhomForm'));
check(
  'cột trái vẫn xếp nhóm được (thanh nhóm và menu Chuyển sang nhóm)',
  workspaceSrc.includes('id="wsGroup"') &&
    /menuButton\('folder', t\('ws\.move_group'\)/.test(workspaceSrc),
);

// Form Workflow: render() chạy lại mỗi lần thêm, xoá hay đổi chỗ bước. Ô nào đọc value từ `w`
// sẽ bị vẽ về giá trị cũ: gõ tên workflow rồi bấm "+ Bước" là tên mất, không một lời báo.
const editStart = studioSrc.indexOf('async function editWorkflow(');
const editWorkflowSrc = studioSrc.slice(
  editStart,
  studioSrc.indexOf('\n\t// ---------- Agents ----------', editStart),
);
check(
  'form Workflow giữ tên, mô tả, nhóm trong biến riêng thay vì đọc lại từ w',
  /const fields = \{\s*name: wf \? wf\.name \|\| '' : '',/.test(editWorkflowSrc) &&
    /group: wf \? groupOf\(wf\) : DEFAULT_GROUP,/.test(editWorkflowSrc) &&
    /value="\$\{escHtml\(fields\.name\)\}"/.test(editWorkflowSrc),
);
check(
  'captureSteps() lấy giá trị cả ba ô trước khi vẽ lại',
  /if \(nameInput\) fields\.name = nameInput\.value;/.test(editWorkflowSrc) &&
    /if \(groupInput\) fields\.group = groupInput\.value;/.test(editWorkflowSrc) &&
    /const change = \(mutate\) => \{\s*readForm\(\);/.test(editWorkflowSrc),
);
check(
  'CANARY: ô tên và mô tả không còn lấy value thẳng từ w',
  !/value="\$\{escHtml\(wf \?/.test(editWorkflowSrc),
);

if (failures.length) {
  console.log(`\nFAIL ${failures.length} muc: ` + failures.join(', '));
  process.exit(1);
}
console.log('\nOK - test_nhom_agent_workflow: tat ca pass');
