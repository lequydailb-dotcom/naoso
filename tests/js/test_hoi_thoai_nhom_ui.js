/* Cột Lịch sử: ghim, Project, icon.

       node tests/js/test_hoi_thoai_nhom_ui.js

   Ba thứ file này canh, đều là loại chỉ lộ ra khi bấm thật:

   1. NÚT MỚI KHÔNG ĐƯỢC LÀM MỞ NHẦM HỘI THOẠI. Cả hàng .cside-item có onclick mở hội thoại;
      nút nằm bên trong nó. Đây chính xác là lỗi từng gặp (bấm Xoá lại mở hội thoại) mà
      test_chat_side_actions.js đang canh - ba nút mới thêm phải chặn nổi bọt, nếu không thì
      bấm Ghim là nhảy sang một hội thoại khác.

   2. HANDLER CŨ PHẢI GIỮ NGUYÊN CHỮ KÝ. test_chat_side_actions.js bóc CHÍNH khối
      item.onclick trong nguồn ra chạy với đúng năm tham số (e, s, delSession, renSession,
      openSession). Nhét tên hàm mới vào khối đó là test kia nổ ReferenceError. Nên nút mới
      phải gắn handler riêng, và file này canh đúng điều đó.

   3. "CHAT MỚI RƠI VÀO PROJECT ĐANG MỞ" phải móc vào ĐÚNG chỗ mint id trong app.js. Muộn hơn
      một nhịp là tin nhắn đầu tiên đã gửi mà hội thoại vẫn chưa có nhãn. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const D = (f) => fs.readFileSync(path.join(ROOT, 'dashboard', f), 'utf8');
const SESS = D('sessions-ui.js');
const APP = D('app.js');
const CSS = D('style.css');
const ICONS = D('icons.js');
// dời chữ tiếng Việt vào từ điển i18n, nên câu chữ phải tra ở đây chứ không
// còn nằm literal trong .js nữa.
const VI = JSON.parse(D(path.join('i18n', 'vi.json')));

const fails = [];
const check = (name, cond) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
};

// ============================================================
// 1. Thanh Project và các nút
// ============================================================
check('cột trái có thanh Project', SESS.indexOf('class="cside-proj"') !== -1);
check('gọi API danh sách project', /fetch\(\s*`\/projects\?brain=/.test(SESS));
check('tạo project qua POST /projects', SESS.indexOf("postForm('/projects', { name, brain: activeBrain() })") !== -1);
check(
  'xoá project qua endpoint riêng',
  SESS.indexOf('"/delete"') !== -1 || /projects\/.*\/delete/.test(SESS),
);
check(
  'lọc danh sách theo project',
  SESS.indexOf('if (projectId) params.push(`project=${encodeURIComponent(projectId)}`);') !== -1,
);
check('CSS có thanh project', /\.cside-proj \{/.test(CSS));
check('CSS có popover menu', /\.cs-menu \{/.test(CSS));
check('CSS có bộ chọn icon', /\.cs-ico-grid \{/.test(CSS));

// Bộ chọn icon phải dùng CHÍNH bộ icon Lucide app đã vendor, không phải emoji: icon Lucide
// tự đổi màu theo tông sáng/tối và vẽ giống hệt nhau trên mọi máy, emoji thì mỗi hệ điều
// hành một kiểu và màu cứng. Cả dashboard đã bỏ emoji đúng vì lý do đó (test_icons.py canh),
// nên để riêng chỗ này dùng emoji là lệch khỏi phần còn lại.
check(
  'CANARY: bộ chọn icon lấy tên từ tầng icon chung, không tự nuôi bảng riêng',
  /window\.Icons && window\.Icons\.names && window\.Icons\.names\(\)/.test(SESS),
);
check(
  'tầng icon có phơi danh sách tên ra',
  /names: function \(\) \{\s*return Object\.keys\(RAW\)\.sort\(\);\s*\}/.test(ICONS),
);
check(
  'vẽ icon đã chọn bằng ic(), không phải đổ chữ ra',
  /return ic\(iconName, \{ title: iconName \}\);/.test(SESS),
);
// Tên lạ (bộ icon đổi giữa hai phiên bản, hay ai đó sửa tay DB) mà đưa thẳng vào ic() thì
// mỗi lần render là một dấu hỏi kèm một dòng cảnh báo console.
check(
  'tên icon lạ thì bỏ qua chứ không vẽ dấu hỏi',
  /if \(!iconName \|\| !attempt\(\(\) => window\.Icons && window\.Icons\.has\(iconName\), false\)\) return '';/.test(
    SESS,
  ),
);
check('lưới icon có ô lọc theo tên', SESS.indexOf('class="cs-ico-in"') !== -1);
check('có nút gỡ icon', SESS.indexOf('class="cs-ico-clear"') !== -1);
check('CANARY: không còn bảng emoji trong nguồn', SESS.indexOf('var EMOJI') === -1);
// Nhãn project giờ là HTML (icon là thẻ <svg>) nên phần CHỮ phải tự escape - tên project do
// người dùng gõ, bọc cả cụm bằng esc() như cũ là icon hiện ra nguyên mã <svg>.
check(
  'nhãn project trả HTML và tự escape phần chữ',
  /function pickerLabelHtml\(\)/.test(SESS) &&
    /return `\$\{projectIcon\(proj\)\} \$\{escapeHtml\(proj\.name\)\}`;/.test(SESS),
);

// Project đang mở là chỗ đứng trên MỘT máy -> localStorage, không đẩy lên server.
// Each history column (the Chat page, each assistant's) keeps its own pick; the Chat page keeps its old key.
check(
  'project đang mở nhớ ở localStorage theo brain',
  SESS.indexOf('PROJECT_PICK_KEY') !== -1 &&
    /function pickKeyFor\(channel\) \{\s*return `\$\{PROJECT_PICK_KEY\}\.\$\{activeBrain\(\)\}\$\{channel \? `\|\$\{channel\}` : ''\}`;\s*\}/.test(
      SESS,
    ) &&
    /const pickKey = \(\) => pickKeyFor\(channelFilter\);/.test(SESS) &&
    /localStorage\.getItem\(key\)/.test(SESS),
);

// ============================================================
// 2. Xoá project phải NÓI RÕ hội thoại không mất
// ============================================================
// Đây là ràng buộc UX chứ không chỉ là chữ: người dùng sẽ không bấm nếu tưởng mất hội thoại,
// và tệ hơn là bấm rồi tưởng mất thật.
// Chữ đã vào từ điển i18n nên kiểm ĐỦ HAI VẾ: giao diện gọi đúng khoá, VÀ khoá đó
// mang đúng câu trấn an. Thiếu vế nào cũng là test hở - chỉ kiểm khoá thì đổi nội dung khoá
// thành câu ngược nghĩa vẫn xanh, chỉ kiểm từ điển thì gỡ hẳn dòng chữ khỏi giao diện vẫn xanh.
check(
  'CANARY: hộp xác nhận xoá project nói rõ hội thoại KHÔNG bị xoá',
  SESS.indexOf("window.t('sess.proj_del_n'") !== -1 &&
    /KHÔNG bị xoá/.test(VI['sess.proj_del_n'] || ''),
);

// ============================================================
// 3. Ghim và xếp vào nhóm nằm trong menu "..." của hàng
// ============================================================
// "Chuyển vào project" có ở mọi cột có project: trang Trò chuyện và lịch sử của một trợ lý (một trợ
// lý làm nhiều project). Lịch sử của quy trình vẫn không có (projectsOn).
check(
  'menu của hàng có ghim / bỏ ghim',
  /rowMenuItem\(\s*'pin',\s*chat\.pinned \? 'pin-off' : 'pin',\s*chat\.pinned \? 'proj\.pin_off' : 'sess\.pin_top',\s*\)/.test(
    SESS,
  ),
);
check(
  'CANARY: Chuyển vào project chỉ vắng ở cột không có project, chứ không bị gỡ hẳn',
  SESS.indexOf(
    "if (usesProjects()) markup += rowMenuItem('proj', 'folder', 'sess.move_to', { more: true });",
  ) !== -1,
);
check(
  'chọn project trong menu đi đúng đường moveTo',
  /const quick = action\.indexOf\('move:'\) === 0 \? \(\) => assignProject\(chat, action\.slice\(5\)\) : null;/.test(
    SESS,
  ) && /closeRowMenu\(false\);\s*return run\(chat, trigger\);/.test(SESS),
);

// ============================================================
// 4. KHÔNG được nhét nhánh mới vào item.onclick
// ============================================================
// test_chat_side_actions.js chạy CHÍNH khối onRowClick với đúng 5 tham số. Thêm tên lạ vào là nó nổ.
const m = SESS.match(/function onRowClick\(evt, rowEl, chat, open\) \{\n([\s\S]*?)\n\t\}/);
check('vẫn tìm được khối onRowClick (test kia dựa vào nó)', !!m);
if (m) {
  const than = m[1];
  ['flipChatPin', 'projectMoveMenu', 'postForm(', 'showPopover'].forEach((ten) => {
    check(
      `onRowClick KHÔNG gọi ${ten} (test_chat_side_actions bóc khối này ra chạy riêng)`,
      than.indexOf(ten) === -1,
    );
  });
  check('onRowClick chỉ dò nút ...', than.indexOf("closest('.ci-more')") !== -1);
}

// ============================================================
// 5. Ghim: nhóm riêng trên đầu, và server sắp trước
// ============================================================
// Hai vế, vì nhãn nhóm đã vào từ điển i18n.
check(
  'mục đã ghim gom thành nhóm riêng',
  SESS.indexOf("window.t('sess.grp_pinned')") !== -1 && /ghim/i.test(VI['sess.grp_pinned'] || ''),
);
// Icon để PHÂN LOẠI thuộc về Project, không phải từng hội thoại: hàng nào trong danh sách
// cũng là một cuộc trò chuyện nên icon ở đó không phân loại được gì, chỉ thêm một nút phải
// bấm vào hàng nút vốn đã chật. Đã chốt, sau khi bản đầu làm ngược lại.
check('CANARY: KHÔNG có nút đổi icon trên từng hội thoại', SESS.indexOf('class="emo"') === -1);
check('CANARY: hàng hội thoại không vẽ icon riêng', SESS.indexOf('class="ci-icon"') === -1);
check(
  'CANARY: không còn gọi endpoint icon của hội thoại',
  SESS.indexOf('/icon"') === -1 &&
    SESS.indexOf('/sessions/${encodeURIComponent(chat.id)}/icon') === -1,
);

// Hai tab chỉ khác nhau bằng chữ thì liếc qua phải ĐỌC mới biết đang ở đâu.
check(
  'tab Hội thoại có icon',
  /data-tab="\$\{key\}" type="button">\$\{ic\(icon\)\}/.test(SESS) &&
    SESS.includes("tab('chat', 'message-circle', 'sess.tab_chat')"),
);
check('tab Thư mục có icon', SESS.includes("tab('files', 'folder-tree', 'sess.tab_files')"));
check('CSS xếp icon cạnh chữ trong tab', /\.cside-tab \{[^}]*display: inline-flex/.test(CSS));

// Project là nơi icon thật sự phân loại, nên hàng nào cũng phải có icon - chưa đặt thì mượn
// icon thư mục, để mắt quét được theo cột icon và người dùng thấy chỗ này đổi icon được.
check(
  'project chưa đặt icon vẫn có icon mặc định',
  /function projectIcon\(proj\) \{\s*return projectIconSvg\(\(proj \|\| \{\}\)\.icon\) \|\| ic\('folder'\);\s*\}/.test(
    SESS,
  ),
);
check('hàng project trong menu dùng icon mặc định', /icon: proj\.icon \|\| 'folder'/.test(SESS));
// dời bốn icon hover vào một hộp chức năng mở bằng nút ba chấm, nên chỗ này không
// còn là `title:` một icon trần nữa mà là một hàng có NHÃN CHỮ. Khả năng thì vẫn nguyên -
// đó mới là thứ mục này canh.
// Nhãn hàng đã vào từ điển i18n, nên vế "hộp có hàng Đổi icon" kiểm bằng khoá +
// nội dung khoá; vế "bấm vào thì mở được bộ chọn icon" vẫn là mã nên giữ nguyên.
check(
  'vẫn đổi được icon của project',
  /label: window\.t\('sess\.proj_icon'\),\s*icon: 'palette'/.test(SESS) &&
    /Đổi icon/.test(VI['sess.proj_icon'] || '') &&
    /showIconPicker\(anchorEl, proj\.icon \|\| ''/.test(SESS),
);
// Ghim đổi THỨ TỰ danh sách, mà cache lại giữ thứ tự cũ -> phải bỏ cache rồi tải lại,
// không thì bấm ghim xong nhìn như không có gì xảy ra.
check(
  'CANARY: ghim xong thì bỏ cache danh sách (nếu không thứ tự cũ còn nguyên trên màn hình)',
  /async function flipChatPin[\s\S]{0,320}listCache = null;/.test(SESS),
);
check(
  'cache phân biệt theo cả bộ lọc project, không chỉ brain',
  /listCache\.project === filterProject\(\)/.test(SESS) && /projectId = filterProject\(\)/.test(SESS),
);
// Cùng lý do, và là cái bẫy mới: hai chỗ gắn (cột lịch sử trang Trò chuyện và cột
// lịch sử của một cộng sự) dùng CHUNG một biến cache, nên thiếu kênh trong khoá là mở trang
// Cộng sự thấy nháy một nhịp danh sách hội thoại của cả brain rồi mới đúng.
check('cache phân biệt theo cả KÊNH đang lọc', /listCache\.kenh === channelFilter/.test(SESS));

// ============================================================
// 6. Chat mới rơi vào project đang mở
// ============================================================
check('sessions-ui phơi cầu nối NaotaProjects', SESS.indexOf('window.NaotaProjects = {') !== -1);
check(
  'claim gửi kèm brain (để server tạo được hàng chưa tồn tại)',
  /claim(?:: \(sid\) =>|\(sid\)) \{[\s\S]{0,320}setChatProject\(sid, proj\)/.test(SESS) &&
    /const setChatProject = \(sid, pid\) =>\s*postForm\(`[^`]*`, \{\s*project_id: pid,\s*brain: activeBrain\(\),\s*\}\)/.test(
      SESS,
    ),
);
check(
  "không claim khi đang xem 'Tất cả' hay 'Chưa xếp nhóm'",
  /if \(!sid \|\| !proj \|\| proj === 'none'\) return;/.test(SESS),
);
// Phải gọi NGAY tại chỗ mint id: đó là nơi duy nhất biết "id này vừa sinh ra".
check(
  'CANARY: app.js gọi claim ngay khi mint id hội thoại mới',
  /activeSid = newSid\(\);[\s\S]{0,400}NaotaProjects\.claim\(activeSid\)/.test(APP),
);
check(
  'claim bọc try/catch (thiếu module không được làm hỏng đường gửi tin)',
  /try \{\s*if \(window\.NaotaProjects\) (projectClaim = )?window\.NaotaProjects\.claim/.test(APP),
);
// 2026-11-15: the first message waits for the claim, so the project's GitHub repos (and instructions) reach the very
// first turn: the server reads the chat's project when the turn starts (main._seed_chat_repos).
check(
  'claim trả về lời gọi để tin đầu tiên chờ nó',
  /claim(?:: \(sid\) =>|\(sid\)) \{[\s\S]{0,200}return setChatProject\(/.test(SESS),
);
check(
  'tin đầu tiên chờ claim cùng lúc với ghim thư mục và repo',
  /pinPending = Promise\.all\(\[prevPinWait\.catch\(ignoreError\), projectClaim\.catch\(ignoreError\)\]\)/.test(
    APP,
  ),
);

// ============================================================
// 7. Đổi brain thì project đi theo
// ============================================================
check(
  'đổi brain thì nạp lại danh sách project',
  /if \(brainSwitched\) \{[\s\S]{0,400}fetchProjects\(\);/.test(SESS),
);

if (fails.length) {
  console.log('\nFAIL - test_hoi_thoai_nhom_ui: ' + fails.length + ' lỗi: ' + fails.join(', '));
  process.exit(1);
}
console.log('\nOK - test_hoi_thoai_nhom_ui: tất cả pass');
