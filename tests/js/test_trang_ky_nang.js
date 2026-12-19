/* Trang Kỹ năng sau khi thiết kế lại.

       node tests/js/test_trang_ky_nang.js

   Mẫu mới đã được duyệt. File này giữ cho bốn lỗi cũ không quay lại:
   1. Hai ô tick giống hệt nhau ở hai đầu thẻ: ô bật/tắt trông như ô chọn, bấm "chọn" thành tắt
      skill.
   2. Bật/tắt một skill ở trang 3 thì bị đưa về trang 1 (vẽ lại cả trang, thanh phân trang quên
      số trang).
   3. Nhóm trùng tên ("ai" cạnh "AI", "vận-hành" cạnh "Vận hành") do ô nhóm cho gõ tự do.
   4. Mô tả dài quá 150 ký tự: router cắt mà không báo, server từ chối lưu nhưng form giấu lỗi.
*/
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const studioSrc = fs.readFileSync(path.join(dashboardDir, 'studio.js'), 'utf8');
const loadLocale = (lang) =>
  JSON.parse(fs.readFileSync(path.join(dashboardDir, 'i18n', lang + '.json'), 'utf8'));
const viStrings = loadLocale('vi');
const enStrings = loadLocale('en');

const failures = [];
const check = (label, passed, detail) => {
  const note = !passed && detail !== undefined ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
};

// Cắt studio.js từ `startMarker` tới ngay trước `endMarker` gặp sau đó. Mốc mất thì dừng hẳn,
// để test không âm thầm chạy trên một đoạn rỗng.
function sliceStudio(startMarker, endMarker) {
  const start = studioSrc.indexOf(startMarker);
  const end = studioSrc.indexOf(endMarker, start + 1);
  if (start < 0 || end < 0) {
    throw new Error('không tìm thấy đoạn: ' + startMarker + ' .. ' + endMarker);
  }
  return studioSrc.slice(start, end);
}

// ===== A. Gộp nhóm trùng tên: chạy thật =====
// Hai đoạn của studio.js, nối bằng định nghĩa DEFAULT_GROUP và groupOf mà đoạn sau cần.
const groupHelpers = [
  sliceStudio('\tfunction foldAccents(text) {', '\tfunction countGroups(items)'),
  " const DEFAULT_GROUP = 'Chung';",
  " const groupOf = (x) => (x && String(x.group || '').trim()) || DEFAULT_GROUP;",
  sliceStudio('\tconst groupMergeKey = ', '\tconst groupsInUse = '),
].join('\n');
const groupKit = new Function(
  groupHelpers + '\n return { gopNhomSkill: mergeSkillGroups, _khoaNhom: groupMergeKey };',
)();

const skills = [
  { slug: 'a1', group: 'AI' },
  { slug: 'a2', group: 'AI' },
  { slug: 'a3', group: 'ai' },
  { slug: 'v1', group: 'Vận hành' },
  { slug: 'v2', group: 'vận-hành' },
  { slug: 'v3', group: 'Vận hành' },
  { slug: 'b1', group: 'Bán hàng' },
  { slug: 'c1' },
  { slug: 'c2', group: '  ' },
];
const mergeReport = groupKit.gopNhomSkill(skills);
const skillBySlug = (slug) => skills.find((skill) => skill.slug === slug);
const groupOf = (slug) => skillBySlug(slug).group;
check("'ai' nhập vào 'AI' (tên có nhiều skill hơn)", groupOf('a3') === 'AI', groupOf('a3'));
check("'vận-hành' nhập vào 'Vận hành'", groupOf('v2') === 'Vận hành', groupOf('v2'));
check('nhóm không trùng ai thì giữ nguyên', groupOf('b1') === 'Bán hàng');
check('không có nhóm thì vẫn vào Chung', groupOf('c1') === 'Chung' && groupOf('c2') === 'Chung');
check('tên nhóm gốc trong file được giữ cho form', skillBySlug('a3').groupRaw === 'ai');
check(
  'trả về danh sách những gì đã gộp',
  mergeReport.length === 2 &&
    mergeReport.includes('ai → AI') &&
    mergeReport.includes('vận-hành → Vận hành'),
  mergeReport.join(' | '),
);

// Hai tên cùng số skill: luật phá thế hoà.
const tieBreak = (first, second) => {
  const pair = [
    { slug: 'x', group: first },
    { slug: 'y', group: second },
  ];
  groupKit.gopNhomSkill(pair);
  return pair;
};
const capsPair = tieBreak('marketing', 'Marketing');
check(
  'hoà số skill thì chọn tên viết hoa',
  capsPair.every((skill) => skill.group === 'Marketing'),
  capsPair.map((skill) => skill.group).join(),
);
const accentPair = tieBreak('Van hanh', 'Vận hành');
check(
  'hoà số skill thì chọn tên có dấu',
  accentPair.every((skill) => skill.group === 'Vận hành'),
  accentPair.map((skill) => skill.group).join(),
);

// ===== B. Đọc mục "Dùng khi nào" trong SKILL.md: chạy thật =====
const whenToUse = new Function(
  sliceStudio('\tconst WHEN_HEADING = ', '\tfunction descriptionSectionHtml(') +
    '\n return whenToUseItems;',
)();
const sampleBody = [
  '# Viết email',
  '',
  '## When to use',
  '- Khi cần **email** bán hàng',
  '* Khi chăm khách `cũ`',
  '1. Khi ra mắt sản phẩm',
  '',
  '## Cách làm',
  '- Bước một',
  '',
].join('\n');
const bullets = whenToUse(sampleBody);
check('lấy đủ ba gạch đầu dòng dưới When to use', bullets.length === 3, JSON.stringify(bullets));
check(
  'gạch đầu dòng được bỏ ký hiệu markdown',
  bullets[0] === 'Khi cần email bán hàng' && bullets[1] === 'Khi chăm khách cũ',
  JSON.stringify(bullets),
);
check('dừng lại ở tiêu đề tiếp theo', !bullets.includes('Bước một'));
check('tiêu đề tiếng Việt cũng nhận', whenToUse('### Dùng khi nào\n- A\n').join() === 'A');
check('không có mục đó thì trả rỗng', whenToUse('Chỉ có thân bài.\n- gạch\n').length === 0);
check(
  "CANARY: mục 'Dùng khi nào' ẩn được dù khối là flex (display không đè hidden)",
  /\.sk3-d-sec\[hidden\]\{display:none\}/.test(studioSrc),
);

// ===== C. Thẻ skill: một ô CHỌN để xuất và một CÔNG TẮC bật/tắt, hết cảnh hai ô tick =====
const cardFn = sliceStudio('\tconst switchHtml = ', '\tfunction syncSelectAll(');
check('CANARY: ô tick bật/tắt kiểu cũ (sk2-tog) đã bỏ', studioSrc.indexOf('sk2-tog') === -1);
check(
  'bật/tắt là công tắc role=switch có aria-checked',
  /class="sk3-sw" role="switch" aria-checked="\$\{on\}"/.test(cardFn),
);
check(
  'ô chọn để xuất lúc nào cũng có trên thẻ, không cần bật chế độ chọn',
  cardFn.indexOf('class="sk2-sel"') !== -1,
);
check(
  'skill hệ thống: ô chọn bị khoá và có lời giải thích',
  /skill\.system \? ' disabled' : ''/.test(cardFn) && cardFn.indexOf('studio.sk_pick_sys') !== -1,
);
check(
  'bấm vào thân thẻ thì mở khung chi tiết',
  /\.sk3-main'\)\.onclick = \(\) => openDetail\(skill\.slug\)/.test(cardFn),
);
check(
  'đổi ô tick thì thanh xuất cập nhật theo',
  /tick\.addEventListener\('change', drawBulkBar\)/.test(cardFn),
);
check(
  'mô tả quá trần thì cảnh báo ngay trên thẻ',
  /charCount\(skill\.description\) > SKILL_DESC_MAX/.test(cardFn),
);
check("chưa có số liệu thì thẻ không ghi 'chưa thấy dùng'", cardFn.indexOf('studio.unused') === -1);

// ===== D. Bật/tắt không vẽ lại cả trang, nên vẫn ở trang đang xem =====
const toggleFn = sliceStudio(
  '\tasync function toggleSkill(skill, enabled) {',
  '\tfunction refreshCard(skill)',
);
check(
  'CANARY: bật/tắt không gọi drawSkillPage (vẽ lại cả trang là về trang 1)',
  toggleFn.indexOf('drawSkillPage(') === -1 && toggleFn.indexOf('drawSkillList(') === -1,
);
check('bật/tắt chỉ vẽ lại đúng một thẻ', toggleFn.indexOf('refreshCard(skill)') !== -1);
check(
  'bật/tắt lỗi thì màn hình giữ trạng thái cũ',
  /if \(answer && answer\.ok\) \{\s*skill\.enabled = enabled;[\s\S]*?\} else \{\s*alert\(/.test(
    toggleFn,
  ),
);
check(
  'đổi nhóm, ô tìm hay bộ lọc thì về trang 1',
  /const firstPageThen = \(draw\) => \(\) => \{\s*skillView\.page = 0;\s*draw\(\);\s*\};/.test(
    studioSrc,
  ) &&
    /redraw: firstPageThen\(drawSkillPage\),\s*redrawList: firstPageThen\(drawSkillList\),/.test(
      studioSrc,
    ),
);

// ===== E. Lọc, sắp xếp, chọn nhiều để xuất =====
check(
  'lọc theo trạng thái: Tất cả, Đang bật, Đang tắt, Hệ thống',
  /\['all', 'studio\.sk_st_all'\],\s*\['on', 'studio\.sk_st_on'\],\s*\['off', 'studio\.sk_st_off'\],\s*\['system', 'studio\.sk_st_sys'\]/.test(
    studioSrc,
  ),
);
check(
  'sắp xếp theo hay dùng, theo tên, theo đang tắt',
  /\['used', 'studio\.sk_sort_used'\],\s*\['name', 'studio\.sk_sort_name'\],\s*\['off', 'studio\.sk_sort_off'\]/.test(
    studioSrc,
  ),
);
check(
  'Chọn tất cả lấy cả danh sách đang lọc, bỏ skill hệ thống',
  /const slugs = exportableSlugs\(visibleSkills\(\)\);/.test(studioSrc) &&
    /skills\.filter\(\(skill\) => !skill\.system\)\.map\(\(skill\) => skill\.slug\)/.test(studioSrc),
);
check(
  'CANARY: Chọn tất cả chỉ thêm hay bớt phần đang hiện, lựa chọn ở nhóm khác còn nguyên',
  /for \(const slug of slugs\) \{\s*if \(allTicked\) picked\.skill\.delete\(slug\);\s*else picked\.skill\.add\(slug\);\s*\}/.test(
    studioSrc,
  ) && !/togglePickAll\(\s*'skill'/.test(studioSrc),
);
check(
  'ô Chọn tất cả có trạng thái chọn một phần',
  /box\.indeterminate = pickedCount > 0 && pickedCount < exportable\.length;/.test(studioSrc),
);
check(
  'thanh xuất dùng chung đường tải gói',
  /skBulkExport'\)\.onclick = \(\) => downloadPicked\('skill'\)/.test(studioSrc),
);
check(
  'bật/tắt hàng loạt chạy lần lượt rồi tải lại mà giữ vị trí',
  /for \(const skill of targets\) \{\s*const answer = await sendToggle/.test(studioSrc) &&
    /await reloadKeepingPlace\(\);/.test(studioSrc),
);

// ===== F. Form: đếm tới 1.024 ký tự (chuẩn Agent Skills) và hiện lỗi server, không giấu =====
check('trần mô tả khai ở đúng một chỗ', /const SKILL_DESC_MAX = 1024;/.test(studioSrc));
const formFn = sliceStudio(
  '\tfunction groupSelectOptions(fileGroup) {',
  '\tasync function deleteSkill(',
);
check('ô mô tả đếm ký tự trong lúc gõ', /description\.oninput = checkLength;/.test(formFn));
check(
  'vượt trần thì form chặn lưu luôn',
  /if \(checkLength\(\)\) \{\s*description\.focus\(\);\s*return;\s*\}/.test(formFn),
);
check(
  'CANARY: lỗi từ server hiện trong form, form không đóng như đã lưu xong',
  /if \(!answer \|\| answer\.error \|\| answer\.ok === false\) \{\s*showError\(/.test(formFn),
);
check(
  'nhóm là ô chọn trong các nhóm sẵn có, kèm Nhóm mới',
  /<select id="skGroupSel"/.test(formFn) && formFn.indexOf('value="__new__"') !== -1,
);
check(
  'nhóm trùng tên trong file được chọn về tên chuẩn',
  /groups\.find\(\(group\) => groupMergeKey\(group\) === key\)/.test(formFn),
);
check(
  'có hai tab Soạn và Xem trước',
  formFn.indexOf("tab('preview', 'studio.sk_tab_preview', false)") !== -1 &&
    formFn.indexOf('data-tab="${name}"') !== -1 &&
    /markdownHtml\(source\.value\)/.test(formFn) &&
    /const markdownHtml = \(text\) =>\s*window\.mdToHtml/.test(studioSrc),
);

// ===== G. Chữ hiện trên trang có đủ hai thứ tiếng =====
// Mọi khoá studio.sk_* nằm trong dấu nháy, dù truyền thẳng vào t() hay để trong bảng trước.
const usedKeys = [
  ...new Set(
    [...studioSrc.matchAll(/['"](studio\.sk_[a-z0-9_]+)['"]/g)].map((found) => found[1]),
  ),
];
const missingKeys = usedKeys.filter((key) => !viStrings[key] || !enStrings[key]);
check(
  'khoá studio.sk_* nào dùng trong studio.js cũng có ở vi.json và en.json',
  missingKeys.length === 0,
  missingKeys.join(', '),
);
check('số khoá mới đủ nhiều, test không chạy trên rỗng', usedKeys.length >= 30, usedKeys.length);

if (failures.length) {
  console.log('\nFAIL - test_trang_ky_nang: ' + failures.length + ' lỗi: ' + failures.join(', '));
  process.exit(1);
}
console.log('\nOK - test_trang_ky_nang: tất cả pass');
