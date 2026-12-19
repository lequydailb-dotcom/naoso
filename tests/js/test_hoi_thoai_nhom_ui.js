/* History column: pinning, Projects and icons.

       node tests/js/test_hoi_thoai_nhom_ui.js

   Three things are guarded here, all of the kind that only shows up when someone clicks:

   1. NEW BUTTONS MUST NOT OPEN THE WRONG CHAT. The whole .cside-item row has an onclick that
      opens the conversation, and the buttons sit inside it. That is the bug seen before
      (clicking Delete opened the chat) which test_chat_side_actions.js watches: the new buttons
      have to stop the click from bubbling, or pressing Pin jumps to another conversation.

   2. THE OLD HANDLER KEEPS ITS SIGNATURE. test_chat_side_actions.js cuts the onRowClick block
      out of the source and runs it with exactly five names (e, s, delSession, renSession,
      openSession). Any new function name inside that block makes that test throw a
      ReferenceError, so new buttons get their own handlers and this file checks that.

   3. "A NEW CHAT LANDS IN THE OPEN PROJECT" has to hook in where app.js mints the id. One beat
      later and the first message is already sent while the chat still has no project. */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(DASHBOARD, name), 'utf8');
const SESS = readDashboard('sessions-ui.js');
const APP = readDashboard('app.js');
const CSS = readDashboard('style.css');
const ICONS = readDashboard('icons.js');
// Interface wording now lives in the i18n dictionary rather than as literals in the .js files,
// so sentences are looked up here.
const VI = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));

const has = (text, needle) => text.indexOf(needle) !== -1;
const viText = (key) => VI[key] || '';

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}
// Each row is one check: [label, predicate].
function runRows(rows) {
  for (const [label, predicate] of rows) check(label, predicate());
}

// ---- 1. Project bar and its buttons --------------------------------------------------
runRows([
  ['cột trái có thanh Project', () => has(SESS, 'class="cside-proj"')],
  ['gọi API danh sách project', () => /fetch\(\s*`\/projects\?brain=/.test(SESS)],
  ['tạo project qua POST /projects', () => has(SESS, "postForm('/projects', { name, brain: activeBrain() })")],
  [
    'xoá project qua endpoint riêng',
    () => has(SESS, '"/delete"') || /projects\/.*\/delete/.test(SESS),
  ],
  ['lọc danh sách theo project', () => has(SESS, 'if (projectId) params.push(`project=${encodeURIComponent(projectId)}`);')],
  ['CSS có thanh project', () => /\.cside-proj \{/.test(CSS)],
  ['CSS có popover menu', () => /\.cs-menu \{/.test(CSS)],
  ['CSS có bộ chọn icon', () => /\.cs-ico-grid \{/.test(CSS)],
]);

// The icon picker uses the vendored Lucide set, never emoji: Lucide icons follow the light or
// dark theme and render identically everywhere, while emoji differ per operating system and
// carry fixed colours. The rest of the dashboard dropped emoji for that reason (test_icons.py).
// An unknown name (the icon set changed between versions, or the DB was edited by hand) passed
// straight to ic() would draw a question mark and log a console warning on every render.
// The project label is now HTML (the icon is an <svg>), so the TEXT part escapes itself: the
// name is typed by the user, and wrapping the whole thing in esc() would print raw <svg> code.
runRows([
  [
    'CANARY: bộ chọn icon lấy tên từ tầng icon chung, không tự nuôi bảng riêng',
    () => /window\.Icons && window\.Icons\.names && window\.Icons\.names\(\)/.test(SESS),
  ],
  [
    'tầng icon có phơi danh sách tên ra',
    () => /names: function \(\) \{\s*return Object\.keys\(RAW\)\.sort\(\);\s*\}/.test(ICONS),
  ],
  [
    'vẽ icon đã chọn bằng ic(), không phải đổ chữ ra',
    () => /return ic\(iconName, \{ title: iconName \}\);/.test(SESS),
  ],
  [
    'tên icon lạ thì bỏ qua chứ không vẽ dấu hỏi',
    () =>
      /if \(!iconName \|\| !attempt\(\(\) => window\.Icons && window\.Icons\.has\(iconName\), false\)\) return '';/.test(
        SESS,
      ),
  ],
  ['lưới icon có ô lọc theo tên', () => has(SESS, 'class="cs-ico-in"')],
  ['có nút gỡ icon', () => has(SESS, 'class="cs-ico-clear"')],
  ['CANARY: không còn bảng emoji trong nguồn', () => !has(SESS, 'var EMOJI')],
  [
    'nhãn project trả HTML và tự escape phần chữ',
    () =>
      /function pickerLabelHtml\(\)/.test(SESS) &&
      /return `\$\{projectIcon\(proj\)\} \$\{escapeHtml\(proj\.name\)\}`;/.test(SESS),
  ],
]);

// The open project is a per-device position, so it is kept in localStorage, not on the server.
// Each history column (the Chat page and every assistant's) keeps its own pick; the Chat page
// keeps its original key.
const projectKeyByChannel =
  /function pickKeyFor\(channel\) \{\s*return `\$\{PROJECT_PICK_KEY\}\.\$\{activeBrain\(\)\}\$\{channel \? `\|\$\{channel\}` : ''\}`;\s*\}/;
check(
  'project đang mở nhớ ở localStorage theo brain',
  has(SESS, 'PROJECT_PICK_KEY') &&
    projectKeyByChannel.test(SESS) &&
    /const pickKey = \(\) => pickKeyFor\(channelFilter\);/.test(SESS) &&
    /localStorage\.getItem\(key\)/.test(SESS),
);

// ---- 2. Deleting a project must SAY the chats survive --------------------------------
// This is a UX promise, not just wording: nobody clicks if they fear losing their chats, and
// worse, someone who clicks may believe they did. Both halves are checked: the UI calls the
// key AND the key carries the reassurance. Checking only the key lets the sentence flip
// meaning; checking only the dictionary lets the line vanish from the UI.
check(
  'CANARY: hộp xác nhận xoá project nói rõ hội thoại KHÔNG bị xoá',
  has(SESS, "window.t('sess.proj_del_n'") && /KHÔNG bị xoá/.test(viText('sess.proj_del_n')),
);

// ---- 3. Pin and move-to-project live in the row's "..." menu --------------------------
// "Move to project" appears in every column that has projects: the Chat page and an
// assistant's history (one assistant works across projects). Workflow history still lacks it
// (usesProjects).
runRows([
  [
    'menu của hàng có ghim / bỏ ghim',
    () =>
      /rowMenuItem\(\s*'pin',\s*chat\.pinned \? 'pin-off' : 'pin',\s*chat\.pinned \? 'proj\.pin_off' : 'sess\.pin_top',\s*\)/.test(
        SESS,
      ),
  ],
  [
    'CANARY: Chuyển vào project chỉ vắng ở cột không có project, chứ không bị gỡ hẳn',
    () =>
      has(
        SESS,
        "if (usesProjects()) markup += rowMenuItem('proj', 'folder', 'sess.move_to', { more: true });",
      ),
  ],
  [
    'chọn project trong menu đi đúng đường assignProject',
    () =>
      /const quick = action\.indexOf\('move:'\) === 0 \? \(\) => assignProject\(chat, action\.slice\(5\)\) : null;/.test(
        SESS,
      ) && /closeRowMenu\(false\);\s*return run\(chat, trigger\);/.test(SESS),
  ],
]);

// ---- 4. No new branches inside onRowClick ---------------------------------------------
// test_chat_side_actions.js runs this exact block with five parameters; a stray name breaks it.
const onclickBlock = SESS.match(/function onRowClick\(evt, rowEl, chat, open\) \{\n([\s\S]*?)\n\t\}/);
check('vẫn tìm được khối onRowClick (test kia dựa vào nó)', !!onclickBlock);
if (onclickBlock) {
  const body = onclickBlock[1];
  for (const forbidden of ['flipChatPin', 'projectMoveMenu', 'postForm(', 'showPopover']) {
    check(
      `onRowClick KHÔNG gọi ${forbidden} (test_chat_side_actions bóc khối này ra chạy riêng)`,
      !has(body, forbidden),
    );
  }
  check('onRowClick chỉ dò nút ...', has(body, "closest('.ci-more')"));
}

// ---- 5. Pinned items: their own group on top, sorted first by the server ---------------
// Two halves again, since the group label lives in the dictionary.
check(
  'mục đã ghim gom thành nhóm riêng',
  has(SESS, "window.t('sess.grp_pinned')") && /ghim/i.test(viText('sess.grp_pinned')),
);
// Icons for SORTING belong to Projects, not to single chats: every row in the list is a chat,
// so a per-row icon classifies nothing and only adds a button to an already crowded row. This
// was settled after the first version did the opposite.
runRows([
  ['CANARY: KHÔNG có nút đổi icon trên từng hội thoại', () => !has(SESS, 'class="emo"')],
  ['CANARY: hàng hội thoại không vẽ icon riêng', () => !has(SESS, 'class="ci-icon"')],
  [
    'CANARY: không còn gọi endpoint icon của hội thoại',
    () => !has(SESS, '/icon"') && !has(SESS, '/sessions/${encodeURIComponent(chat.id)}/icon'),
  ],
]);

// Two tabs that differ only by text have to be READ to know where you are.
runRows([
  [
    'tab Hội thoại có icon',
    () =>
      /data-tab="\$\{key\}" type="button">\$\{ic\(icon\)\}/.test(SESS) &&
      has(SESS, "tab('chat', 'message-circle', 'sess.tab_chat')"),
  ],
  ['tab Thư mục có icon', () => has(SESS, "tab('files', 'folder-tree', 'sess.tab_files')")],
  ['CSS xếp icon cạnh chữ trong tab', () => /\.cside-tab \{[^}]*display: inline-flex/.test(CSS)],
]);

// Projects are where icons really sort things, so every row gets one; without a chosen icon it
// borrows the folder icon, so the eye can scan the icon column and users see it can change.
// The four hover icons moved into a "..." action box, so this is now a row with a TEXT label
// rather than a bare icon `title:`. The ability itself is what is guarded: the label half is
// key plus dictionary text, the "opens the picker" half is still code.
// Pinning changes the ORDER of the list while the cache keeps the old one, so the cache must
// be dropped and reloaded, otherwise pressing Pin looks like nothing happened.
// Same reason, newer trap: both mount points (the Chat page's history and a teammate's
// history) share ONE cache variable, so a key without the channel flashes the whole brain's
// chat list for a beat on the teammate page.
runRows([
  [
    'project chưa đặt icon vẫn có icon mặc định',
    () =>
      /function projectIcon\(proj\) \{\s*return projectIconSvg\(\(proj \|\| \{\}\)\.icon\) \|\| ic\('folder'\);\s*\}/.test(
        SESS,
      ),
  ],
  ['hàng project trong menu dùng icon mặc định', () => /icon: proj\.icon \|\| 'folder'/.test(SESS)],
  [
    'vẫn đổi được icon của project',
    () =>
      /label: window\.t\('sess\.proj_icon'\),\s*icon: 'palette'/.test(SESS) &&
      /Đổi icon/.test(viText('sess.proj_icon')) &&
      /showIconPicker\(anchorEl, proj\.icon \|\| ''/.test(SESS),
  ],
  [
    'CANARY: ghim xong thì bỏ cache danh sách (nếu không thứ tự cũ còn nguyên trên màn hình)',
    () => /async function flipChatPin[\s\S]{0,320}listCache = null;/.test(SESS),
  ],
  [
    'cache phân biệt theo cả bộ lọc project, không chỉ brain',
    () => /listCache\.project === filterProject\(\)/.test(SESS) && /projectId = filterProject\(\)/.test(SESS),
  ],
  ['cache phân biệt theo cả KÊNH đang lọc', () => /listCache\.kenh === channelFilter/.test(SESS)],
]);

// ---- 6. A new chat lands in the open project -----------------------------------------
// The claim must fire right where the id is minted: that is the only place that knows "this
// id was just born". Since 2026-11-15 the first message waits for the claim, so the project's
// GitHub repos and instructions reach the very first turn (the server reads the chat's project
// when the turn starts, see main._seed_chat_repos).
const firstSendWaits =
  /pinPending = Promise\.all\(\[prevPinWait\.catch\(ignoreError\), projectClaim\.catch\(ignoreError\)\]\)/;
runRows([
  ['sessions-ui phơi cầu nối NaotaProjects', () => has(SESS, 'window.NaotaProjects = {')],
  [
    'claim gửi kèm brain (để server tạo được hàng chưa tồn tại)',
    () =>
      /claim(?:: \(sid\) =>|\(sid\)) \{[\s\S]{0,320}setChatProject\(sid, proj\)/.test(SESS) &&
      /const setChatProject = \(sid, pid\) =>\s*postForm\(`[^`]*`, \{\s*project_id: pid,\s*brain: activeBrain\(\),\s*\}\)/.test(
        SESS,
      ),
  ],
  [
    "không claim khi đang xem 'Tất cả' hay 'Chưa xếp nhóm'",
    () => /if \(!sid \|\| !proj \|\| proj === 'none'\) return;/.test(SESS),
  ],
  [
    'CANARY: app.js gọi claim ngay khi mint id hội thoại mới',
    () =>
      /activeSid = newSid\(\);[\s\S]{0,400}NaotaProjects\.claim\(activeSid\)/.test(APP),
  ],
  [
    'claim bọc try/catch (thiếu module không được làm hỏng đường gửi tin)',
    () =>
      /try \{\s*if \(window\.NaotaProjects\) (projectClaim = )?window\.NaotaProjects\.claim/.test(APP),
  ],
  [
    'claim trả về lời gọi để tin đầu tiên chờ nó',
    () => /claim(?:: \(sid\) =>|\(sid\)) \{[\s\S]{0,200}return setChatProject\(/.test(SESS),
  ],
  ['tin đầu tiên chờ claim cùng lúc với ghim thư mục và repo', () => firstSendWaits.test(APP)],
]);

// ---- 7. Switching brain brings its projects along -------------------------------------
check(
  'đổi brain thì nạp lại danh sách project',
  /if \(brainSwitched\) \{[\s\S]{0,400}fetchProjects\(\);/.test(SESS),
);

if (failures.length) {
  console.log(
    '\nFAIL - test_hoi_thoai_nhom_ui: ' + failures.length + ' lỗi: ' + failures.join(', '),
  );
  process.exit(1);
}
console.log('\nOK - test_hoi_thoai_nhom_ui: tất cả pass');
