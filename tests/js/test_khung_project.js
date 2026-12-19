/* The project drawer: the chip in the chat title bar plus the Instructions / Files / Links drawer.

       node tests/js/test_khung_project.js

   Third round of the Project feature (round one built the store and API, round two fed it into
   the system prompt). This round is the first way for the owner to PUT content in, so the spots
   that are easiest to get wrong are watched one by one:

   - The chip must describe the project OF THE CHAT TURN, not the filter of the left column. The
     server injects instructions by `sessions.project_id`; a chip that reads the filter lies at the
     exact moment the owner opens it to see which instructions Naota is getting.
   - Instructions are saved on a debounce, so there has to be a FLUSH when the drawer closes, the
     tab changes or the text box loses focus. Without it, typing and closing quickly loses the
     words, silently.
   - Uploaded documents must land in SOURCES, and the folder name must come from the SERVER. Two
     traps sit side by side: attachments is a cache that media_gc prunes by age, so a document
     there has an expiry date; and guessing the folder with a fixed string sends files astray into
     a second folder with the same meaning on a brain that named it "01 - Sources". */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const readDashboard = (file) => fs.readFileSync(path.join(ROOT, 'dashboard', file), 'utf8');
const readServer = (file) => fs.readFileSync(path.join(ROOT, 'server', file), 'utf8');

const SESSIONS_UI = readDashboard('sessions-ui.js');
const CONSOLE_JS = readDashboard('console.js');
const INDEX_HTML = readDashboard('index.html');
const STYLE_CSS = readDashboard('style.css');
const APP_JS = readDashboard('app.js');
const SESSIONS_PY = readServer('sessions.py');
const VI = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
const EN = JSON.parse(readDashboard(path.join('i18n', 'en.json')));

const failures = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failures.push(label);
}

// The first match of `pattern` in `text`, or '' when there is none.
const firstMatch = (text, pattern) => (text.match(pattern) || [''])[0];
const countOf = (text, pattern) => (text.match(pattern) || []).length;
const viText = (key) => VI[key] || '';

function chipPlacement() {
  // The chip needs a slot in BOTH chat frames.
  check(
    'chip có chỗ đứng ở thanh nhãn khung chat màn Naota',
    /<span class="proj-chip-host" id="projChipHost"><\/span>/.test(INDEX_HTML),
  );
  check(
    'và ở thanh tiêu đề trang Trò chuyện',
    /'<span class="proj-chip-host"><\/span>' \+/.test(CONSOLE_JS),
  );
  // The Chat page rebuilds its title bar from scratch on every visit, so the chip has to be drawn
  // again afterwards; otherwise it only exists on the Naota screen, where people chat the least.
  check(
    'renderChat vẽ lại chip sau khi dựng thanh tiêu đề',
    /NaotaChatSide\.chip\(\)/.test(CONSOLE_JS),
  );
  check(
    'module xuất hàm vẽ chip và hàm mở khung',
    /chip: drawChatChips,\s*\n\s*moKhung: showProjectDrawer,/.test(SESSIONS_UI),
  );

  // The "open project drawer" menu entry was turned into a PIN entry on request. The drawer is
  // still reachable through the chip (pick a project, open a chat, the chip shows), so that menu
  // entry was never the only way in, while reordering had no way at all.
  check('menu project không còn nút mở khung', !/Mở khung project/.test(SESSIONS_UI));
  // Pin later moved INTO the three-dot actions box (section 11), so it is no longer a hover icon on
  // the row. What must stay on the row is the pin MARK, which explains the list order.
  check(
    'ghim nằm trong hộp chức năng',
    /icon: 'pin',\s*\n\s*run: \(\) => toggleProjectPin\(proj\),/.test(SESSIONS_UI),
  );
  check(
    'ghim gọi đúng route project (không phải route ghim file/link)',
    /postForm\(pinUrl\('projects', proj\.id\), \{ pinned:/.test(SESSIONS_UI) &&
      /const pinUrl = \(kind, id\) => `\/\$\{kind\}\/\$\{encodeURIComponent\(id\)\}\/pin`;/.test(SESSIONS_UI),
  );
  // showPopover keeps `giuMo` as an ability of the menu even though no row uses it right now (pin
  // moved into the actions box, and pressing it returns to the reordered list).
  check(
    'showPopover vẫn cho phép một nút giữ menu mở',
    /if \(!action\.giuMo\) dismissPopover\(\);/.test(SESSIONS_UI),
  );
  // The project bar redraw swaps the anchor node for a new one; holding the old reference would place the
  // menu off screen.
  check(
    'và mở lại menu bằng neo HỎI LẠI chứ không giữ tham chiếu cũ',
    /const anchorBtn = projectBar && projectBar\.querySelector\('\.cs-proj-cur'\);/.test(SESSIONS_UI) &&
      /if \(anchorBtn\) showProjectPicker\(anchorBtn\);/.test(SESSIONS_UI),
  );
  // The button row of the menu only shows on hover, so the pin mark must live OUTSIDE that row.
  check(
    'dấu ghim nằm ngoài hàng nút hover',
    /item\.pinIcon && `<span class="cs-menu-pin">/.test(SESSIONS_UI),
  );
  const menuRow = firstMatch(
    SESSIONS_UI,
    /function popoverRowHtml\(item\) \{[\s\S]*?cs-menu-acts[^;]*;/,
  );
  const pinAt = menuRow.indexOf('cs-menu-pin');
  check(
    'dấu ghim nằm TRONG nút chính (luôn hiện), trước hàng nút hover',
    pinAt > 0 && pinAt < menuRow.indexOf('cs-menu-acts'),
    menuRow.slice(0, 80),
  );
  check(
    'và CSS của nó không bị hạ opacity như hàng nút hover',
    /\.cs-menu-pin \{[^}]*\}/.test(STYLE_CSS) && !/\.cs-menu-pin \{[^}]*opacity/.test(STYLE_CSS),
  );

  // The store puts pinned projects first and leaves updated_at alone. The owner's own order
  // (table project_order, drag to reorder) wins; among projects never ordered by hand, pinned ones
  // still go on top. tests/python/test_reorder.py covers the behaviour against a real store.
  check(
    'kho xếp project ghim lên đầu',
    /ORDER BY \(po\.pos IS NULL\), po\.pos, p\.pinned DESC, p\.updated_at DESC/.test(SESSIONS_PY),
  );
  check(
    'ghim không bump updated_at (nếu không, bỏ ghim là nhảy lên đầu nhóm chưa ghim)',
    /UPDATE projects SET pinned = \? WHERE id = \?/.test(SESSIONS_PY),
  );
  check(
    'DB cũ được thêm cột pinned qua migration',
    /\(['"]pinned['"], ['"]INTEGER NOT NULL DEFAULT 0['"]\)/.test(SESSIONS_PY),
  );
}

function chatPageBar() {
  // The Chat page title bar dropped its static title, and the chip moved to the right edge.
  check('không còn thẻ tiêu đề tĩnh trong thanh', !/<span class="cp-title">/.test(CONSOLE_JS));
  check('và không còn CSS .cp-title mồ côi', !/\.cp-title\{/.test(CONSOLE_JS));
  check(
    'chip lùi hẳn về mép phải thanh đó',
    /\.chatpage-bar \.proj-chip-host\{ margin-left:auto; \}/.test(CONSOLE_JS),
  );
}

function narrowChip() {
  // On narrow screens the chip shows the FULL project name instead of shrinking to a round icon.
  const narrowBlock = firstMatch(
    STYLE_CSS,
    /@media \(max-width: 860px\) \{\s*\n\s*\.proj-chip \{[\s\S]*?\n\}/,
  );
  check('tìm được khối bản hẹp của chip', !!narrowBlock);
  check(
    'bản hẹp KHÔNG giấu tên project nữa',
    !/\.pc-name[^}]*display: none/.test(narrowBlock),
    narrowBlock.slice(0, 160),
  );
  check(
    'và không bóp chip thành hình tròn',
    !/border-radius: 50%;[^}]*\}/.test(narrowBlock.split('.pc-dot')[0]),
  );
  check(
    'chỉ giấu hai con số file/link cho đỡ chật',
    /\.proj-chip \.pc-meta \{ display: none; \}/.test(narrowBlock),
  );
  check(
    'chip vẫn bị siết bề ngang để không đè nút bên cạnh',
    /\.proj-chip \{ max-width: 45vw; \}/.test(narrowBlock),
  );
}

function chipReadsSessionProject() {
  // The chip asks for the project OF THE SESSION, it does not read the left column filter.
  const lookup = firstMatch(SESSIONS_UI, /async function projectOfChat\(\)[\s\S]*?\n\t\}/);
  check('có hàm hỏi project của lượt chat', !!lookup);
  check(
    'hỏi hàng phiên qua /sessions/{id}/meta chứ không đọc bộ lọc',
    /`\/sessions\/\$\{encodeURIComponent\(sid\)\}\/meta`/.test(lookup),
    lookup.slice(0, 120),
  );
  // A chat with no message sent yet has no row in the DB. Only then is the filter the right
  // answer, because NaotaProjects.claim files the first message under the filtered project.
  check('chưa có phiên thì mới rơi về bộ lọc', /if \(!sid\) return pickedReal;/.test(lookup));
  check('404 (id đã mint, chưa gửi tin) cũng rơi về bộ lọc', /pid = pickedReal;/.test(lookup));
  // Caching the answer of a broken network would keep that wrong answer until the session changes.
  check(
    'mạng hỏng thì KHÔNG ghi cache',
    /catch \(failure\) \{\s*return pickedReal;\s*\}/.test(lookup),
  );
  const onChange = firstMatch(SESSIONS_UI, /function onSessionsChanged\(evt\) \{[\s\S]*?\n\t\}/);
  check(
    'đổi phiên là bỏ cache rồi vẽ lại chip',
    /forgetChatMeta\(\);\s*\n\s*drawChatChips\(\);/.test(onChange) &&
      SESSIONS_UI.includes("window.addEventListener('naota:sessions-changed', onSessionsChanged);"),
  );
  // refresh() bails out early while the left column is not mounted, yet the chip also lives on the
  // Naota screen, where that column never mounts. So the chip needs a listener of its OWN: the one
  // handler draws the chip itself, outside scheduleRefresh, which returns early when unmounted.
  check(
    'chip có listener riêng, không dựa vào refresh() của cột trái',
    countOf(SESSIONS_UI, /addEventListener\('naota:sessions-changed'/g) === 1 &&
      /drawChatChips\(\);/.test(onChange) &&
      !/drawChatChips/.test(firstMatch(SESSIONS_UI, /function scheduleRefresh\([\s\S]*?\n\t\}/)),
  );
  check(
    'đổi project của một cuộc cũng làm chip vẽ lại',
    /forgetChatMeta\(\);\s*\n\s*drawChatChips\(\);\s*\n\s*listCache = null;/.test(SESSIONS_UI),
  );
}

function instructionsFlush() {
  // Instructions: a debounced save MUST have a way to flush.
  check(
    'gõ xong 800ms mới lưu',
    /setTimeout\(\(\) => saveInstructions\(ta\.value\), 800\)/.test(SESSIONS_UI),
  );
  const flush = firstMatch(SESSIONS_UI, /function flushInstructions\(\)[\s\S]*?\n\t\}/);
  check(
    'có hàm xả cái đang chờ',
    /clearTimeout\(instructionsTimer\)/.test(flush) && /saveInstructions\(ta\.value\)/.test(flush),
  );
  check(
    'đóng ngăn kéo thì xả',
    /function closeDrawer\(\) \{\s*\n(?:.*\n)*?\s*flushInstructions\(\);/.test(SESSIONS_UI),
  );
  check(
    'rời tab thì xả',
    /function selectDrawerTab\(tab\) \{\s*\n\s*flushInstructions\(\);/.test(SESSIONS_UI),
  );
  check(
    'rời ô nhập thì xả',
    /ta\.onblur = flushInstructions;/.test(SESSIONS_UI),
  );
  check('trần ký tự khớp server', /INSTRUCTIONS_CHAR_LIMIT = 4000/.test(SESSIONS_UI));
  check(
    'và 4000 đúng là trần server đang cắt',
    /PROJECT_INSTRUCTIONS_MAX = 4000/.test(SESSIONS_PY),
  );
  check(
    'ô nhập tự chặn ở 4000 chứ không để gõ thừa rồi bị cắt lặng lẽ',
    /maxlength="`?,?\s*`?\$\{INSTRUCTIONS_CHAR_LIMIT\}"/.test(SESSIONS_UI),
  );
  // The chip reads has_instructions from the project list, so a save must reload that list.
  check(
    'lưu hướng dẫn xong thì nạp lại danh sách để chấm báo trên chip đúng',
    /setSaveState\('saved'\);\s*\n(?:.*\n)*?\s*fetchProjects\(\);/.test(SESSIONS_UI),
  );
}

function uploadsGoToSources() {
  // A bug we hit: files uploaded in the Project drawer went into attachments. That folder is a
  // CACHE that media_gc prunes by age (30 days by default) and by a size cap, so a project document
  // kept there is bound to vanish, leaving the project with a row that points at nothing.
  const uploadOne = firstMatch(SESSIONS_UI, /async function uploadOne\([\s\S]*?\n\t\}/);
  check('có hàm tải file lên', !!uploadOne);
  check(
    'CANARY: tải vào sources, KHÔNG còn nhắc attachments',
    /'folder', 'sources'/.test(uploadOne) && !/attachments/.test(uploadOne),
  );
  // The hint under the drop zone used to say "in the attachments folder". It went wrong when the
  // upload moved to sources, and it is the ONLY thing the owner reads to learn where a file went.
  check(
    'chú thích dưới ô thả nói đúng thư mục',
    /sources/.test(VI['proj.upload_dest']) &&
      !/attachments/.test(VI['proj.upload_dest'] + EN['proj.upload_dest']),
  );
  // The old frontend guessed the folder with the fixed string "attachments". On a brain that named
  // it "01 - Sources" or "05 - Attachments" that created a second folder meaning the same thing, and
  // files drifted away from where the owner looks. Only the server knows the real folder name.
  check(
    'CANARY: không còn đoán tên thư mục ở frontend',
    !/homeCuaBrain/.test(SESSIONS_UI) && !/pdHome/.test(SESSIONS_UI),
  );
  check(
    'đăng ký vào project đúng đường SERVER trả về',
    /attachFile\(uploaded\.path, uploaded\.name, null\)/.test(uploadOne),
  );
  check(
    'tìm file trong brain dùng /files/search mode=name',
    /\/files\/search\?brain=[\s\S]{0,80}mode=name/.test(SESSIONS_UI),
  );

  // The button of an already added file used to be a disabled "Added" label, so undoing a wrong
  // add meant closing the form, hunting for the file in the list above and removing it there. It
  // now flips to "Remove" right on the result row: add and undo in the same place and the same tap.
  const resultButton = firstMatch(SESSIONS_UI, /function paintResultButtons\([\s\S]*?\n\t\}/);
  check(
    'kết quả tìm kiếm có nút đổi Thêm / Gỡ',
    !!resultButton && /proj\.remove_short/.test(resultButton) && /proj\.add/.test(resultButton),
  );
  check(
    'nút đọc lại trạng thái từ dữ liệu đang mở chứ không đóng cứng lúc vẽ',
    /const data = drawerData\(\);/.test(resultButton) &&
      /for \(const file of data\.files \|\| \[\]\) \{\s*if \(file\.id\) byPath\[file\.path\] = file;\s*\}/.test(
        resultButton,
      ),
  );
  check(
    'và gỡ ngay tại kết quả gọi đúng route xoá file khỏi project',
    /async function detachFromResults\(file, button\)[\s\S]*?postAsset\(detachPath\(file\), \{\}\)/.test(
      SESSIONS_UI,
    ) &&
      /const detachPath = \(file\) => `\/files\/\$\{encodeURIComponent\(file\.id\)\}\/delete`;/.test(
        SESSIONS_UI,
      ),
  );
  // attachFile and detachFromResults both end in the shared reload that repaints the buttons.
  check(
    'thêm hoặc gỡ xong thì vẽ lại nút, không phải tìm lại từ đầu',
    /if \(withResults\) paintResultButtons\(\);/.test(SESSIONS_UI) &&
      countOf(SESSIONS_UI, /afterDocumentChange\(true\);/g) >= 2 &&
      /boxEl\.innerHTML = rows\.map\(searchResultHtml\)\.join\(''\);\s*\n\s*paintResultButtons\(\);/.test(
        SESSIONS_UI,
      ),
  );
  check('nhãn Gỡ có ở cả hai từ điển', !!VI['proj.remove_short'] && !!EN['proj.remove_short']);
}

function multiFileAndLocalDrop() {
  // The file picker used to take one file, and a file dropped on "drag files here" jumped into the
  // chat: app.js has a page-wide drop handler, and the old drop zone prevented the default but let
  // the event bubble, so window handled it as well.
  check(
    'ô chọn file nhận nhiều file',
    /<input type="file" class="pd-file" multiple hidden>/.test(SESSIONS_UI),
  );
  check(
    'có vòng tải lần lượt từng file kèm đếm n/tổng',
    /async function uploadAll\(incoming, dropBtn\)/.test(SESSIONS_UI) &&
      /\$\{pos \+ 1\}\/\$\{list\.length\}/.test(SESSIONS_UI),
  );
  check(
    'một file hỏng không chặn những file còn lại',
    /failures\.push\(`\$\{list\[pos\]\.name\}/.test(SESSIONS_UI),
  );
  check(
    'CANARY: cả tấm ngăn kéo là vùng thả, tự chặn bọt lên window',
    /\.setAttribute\('data-localdrop', '1'\)/.test(SESSIONS_UI) &&
      /panel\.addEventListener\('drop', \(evt\) => \{[\s\S]{0,160}evt\.stopPropagation\(\);/.test(SESSIONS_UI),
  );
  check(
    'CANARY: app.js bỏ qua drop rơi vào vùng thả riêng',
    /closest\('\[data-localdrop\]'\)/.test(APP_JS) &&
      /if \(isLocalDrop\(ev\)\) return;/.test(APP_JS),
  );
  check(
    'và ô .pd-drop không còn bắt drop lần thứ hai (thả trúng nút là tải lên hai lần)',
    !/drop\.ondrop/.test(SESSIONS_UI),
  );

  // With 9 files attached, the 140px attachment strip cut off at the third row and overflow:hidden
  // stopped it scrolling, so the last files were there but their X could not be reached.
  const attachStrip = firstMatch(STYLE_CSS, /\.attach-bar\.has-items \{[\s\S]*?\}/);
  check(
    'dải đính kèm cuộn được khi tràn',
    /overflow-y:\s*auto/.test(attachStrip),
    attachStrip.slice(0, 90),
  );
}

function pinAndRemoveFiles() {
  // Pinning a file loads its content. Removing a file from a project does NOT delete it from the brain.
  check(
    'nút ghim gọi đúng route ghim file',
    /postAsset\(pinUrl\('files', file\.id\)/.test(SESSIONS_UI),
  );
  check(
    'ghim đảo trạng thái hiện tại',
    /pinned: flag\(!file\.pinned\)/.test(SESSIONS_UI) &&
      /const flag = \(on\) => \(on \? '1' : '0'\);/.test(SESSIONS_UI),
  );
  check(
    'chú thích nói rõ ghim là nạp sẵn NỘI DUNG, không phải đổi thứ tự',
    /nạp sẵn/.test(viText('proj.pin_on')) && /2000/.test(viText('proj.pin_note')),
  );
  check(
    'hai trần trong chú thích khớp server',
    /PROJECT_GHIM_FILE_MAX = 2000/.test(readServer('main.py')),
  );
  // modeKey() picks the key prefix for the open mode (proj. / cts. / ags.), so the question always
  // names the right thing the file is about to be removed from.
  check(
    'hỏi lại trước khi gỡ file, và nói rõ file vẫn còn trong brain',
    /phrase\(modeKey\('confirm_remove_file'\)/.test(SESSIONS_UI) &&
      /if \(!confirm\(question\)\) return;/.test(SESSIONS_UI) &&
      /vẫn còn trong bộ não/.test(viText('proj.confirm_remove_file')),
  );
  check(
    'link nói rõ chỉ mở được khi bộ não có công cụ duyệt web',
    /duyệt web/.test(viText('proj.link_note')),
  );
  check('link mở ở tab mới có rel=noopener', /rel="noopener noreferrer"/.test(SESSIONS_UI));
}

function onboarding() {
  // Creating a project opens its drawer straight away.
  const createProject = firstMatch(SESSIONS_UI, /async function createProject\(\)[\s\S]*?\n\t\}/);
  const closeDrawer = firstMatch(SESSIONS_UI, /function closeDrawer\(\)[\s\S]*?\n\t\}/);
  check('tạo xong thì mở luôn khung project', /showProjectDrawer\(created\.id\)/.test(createProject));
  check('kèm banner chào', /showWelcome = true;/.test(createProject));
  check(
    'và mở sẵn một hội thoại trống để tin đầu rơi vào project mới',
    /sessionsApi\(\) && sessionsApi\(\)\.new\(\)/.test(createProject) &&
      /const sessionsApi = \(\) => window\.NaotaSessions;/.test(SESSIONS_UI),
  );
  check(
    'banner chỉ sống trong lần mở đó, đóng khung là tắt',
    /showWelcome = false;/.test(closeDrawer),
  );
  check(
    'xoá project đang mở thì đóng khung theo',
    /if \(projectDetail && projectDetail\.id === proj\.id\) \{\s*projectDetail = null;\s*closeDrawer\(\);\s*\}/.test(
      SESSIONS_UI,
    ),
  );
}

function oneDrawerEveryWidth() {
  // One drawer serves both widths, and every familiar gesture closes it.
  check(
    'chỉ có MỘT khung .pd-panel, không nhân đôi DOM cho mobile',
    countOf(SESSIONS_UI, /class="pd-panel"/g) === 1,
  );
  check(
    'màn hẹp đổi khung thành tấm trượt từ đáy',
    /@media \(max-width: 860px\) \{[\s\S]*?\.pd-panel \{ top: auto; left: 0;/.test(STYLE_CSS),
  );
  check(
    'có vạch kéo, chỉ hiện ở bản hẹp',
    /\.pd-grip \{ display: none; \}/.test(STYLE_CSS) &&
      /\.pd-grip \{ display: block;/.test(STYLE_CSS),
  );
  check('chạm nền mờ là đóng', /\.pd-scrim'\)\.onclick = closeDrawer/.test(SESSIONS_UI));
  check(
    'Esc cũng đóng',
    /evt\.key === 'Escape' && drawerOpen\(\) && closeDrawer\(\)/.test(SESSIONS_UI) &&
      /const drawerOpen = \(\) => !!\(drawerEl && drawerEl\.classList\.contains\('on'\)\);/.test(
        SESSIONS_UI,
      ),
  );
  check(
    'nền mờ dùng token --scrim (tông sáng không bị phủ đen)',
    /\.pd-scrim \{[^}]*background: var\(--scrim\)/.test(STYLE_CSS),
  );
  // The drawer is built ONCE, so its close and rename buttons are not redrawn like its body. If a
  // language switch kept the node, those two buttons would speak the old language forever.
  check(
    'đổi ngôn ngữ thì bỏ node khung đi để lần sau dựng lại',
    /function onLanguageChange\(\) \{[\s\S]*?drawerEl = null;/.test(SESSIONS_UI) &&
      SESSIONS_UI.includes("window.addEventListener('naota:i18n', onLanguageChange);"),
  );
}

function drawerTranslations() {
  // The new drawer must not be an island of hard-coded Vietnamese.
  const usedKeys = [
    ...new Set((SESSIONS_UI.match(/phrase\('([\w.]+)'/g) || []).map((call) => call.slice(8, -1))),
  ];
  check('có dùng t() cho chuỗi của khung', usedKeys.length > 20, String(usedKeys.length));
  const missingVi = usedKeys.filter((key) => !(key in VI));
  check('mọi khoá đều có trong vi.json', missingVi.length === 0, missingVi.join(', '));
  const missingEn = usedKeys.filter((key) => !(key in EN));
  check('và trong en.json', missingEn.length === 0, missingEn.join(', '));
  const drawerPart = SESSIONS_UI.split('// ===== Khung project')[1] || '';
  check(
    'không dùng emoji thay icon (mockup dùng emoji, app dùng Lucide)',
    !/[\u{1F300}-\u{1FAFF}]/u.test(drawerPart),
  );
}

function feedbackRound() {
  // Feedback: open a file, delete it for good, tab icons, keep the search form.
  // Clicking a document name and not being able to read it breaks a reflex: this list is exactly
  // where people go looking for their documents.
  check(
    "tên file là NÚT mở, dùng lại ba nấc của chip 'file đang mở'",
    /hasNoteEditor && attempt\(\(\) => window\.NaotaOpenNoteAt\(file\.path, title\), false\)/.test(
      SESSIONS_UI,
    ) &&
      /const hasNoteEditor = typeof window\.NaotaOpenNoteAt === 'function';/.test(SESSIONS_UI) &&
      /NaotaEditFile === 'function'/.test(SESSIONS_UI) &&
      /NaotaOpenFiles === 'function'/.test(SESSIONS_UI),
  );
  check(
    'mở file thì đóng ngăn kéo (trình sửa hiện ra sau nó)',
    /function openDocument\(file\) \{[\s\S]*?closeDrawer\(\);/.test(SESSIONS_UI),
  );
  // An <a> inside a <button> is invalid HTML, and the browser swallows the click on the link.
  check(
    'hàng LINK không bọc thẻ <a> trong <button>',
    /: '<span class="pd-row-body">';/.test(SESSIONS_UI),
  );
  check(
    'có nút xoá HẲN khỏi brain, tách khỏi nút gỡ khỏi project',
    /rowActButton\('pd-xoa'/.test(SESSIONS_UI) &&
      /class="pd-row-act \$\{cls\}"/.test(SESSIONS_UI) &&
      /postForm\('\/files\/delete'/.test(SESSIONS_UI),
  );
  // Two actions with very different consequences need two clearly different confirmations.
  check(
    'hai câu xác nhận khác nhau và câu xoá hẳn nói rõ không hoàn tác',
    VI['proj.confirm_remove_file'] !== VI['proj.confirm_delete_file'] &&
      /không hoàn tác/i.test(viText('proj.confirm_delete_file')),
  );
  check(
    'xoá file xong thì gỡ luôn khỏi project, không để lại dòng trỏ vào hư không',
    /function deleteFileForever[\s\S]*?postAsset\(detachPath\(file\), \{\}\)/.test(SESSIONS_UI),
  );
  check(
    'ba tab có icon',
    /tab\('instr', 'scroll-text'/.test(SESSIONS_UI) &&
      /const tab = \(k, ico, labelKey, n\) => \(\{ k, ico, nhan: phrase\(labelKey\), n \}\);/.test(
        SESSIONS_UI,
      ) &&
      /\.pd-tab \.ic \{/.test(STYLE_CSS),
  );
  // Redrawing the whole drawer rebuilds the search form: the typed text and the results are gone,
  // and adding a second file means typing again. That is the bug we hit.
  check(
    'thêm file xong chỉ vẽ lại danh sách, KHÔNG vẽ lại cả khung',
    /async function afterDocumentChange\(withResults\) \{[^}]*repaintDocuments\(\);[^}]*\}/.test(SESSIONS_UI) &&
      !/async function afterDocumentChange\(withResults\) \{[^}]*paintDrawer\(\)/.test(SESSIONS_UI),
  );
  check(
    'danh sách nằm trong hộp riêng để vẽ lại được',
    /<div class="pd-list">\$\{documentListHtml/.test(SESSIONS_UI),
  );
  check(
    'thêm link xong cũng giữ form và dọn ô để dán tiếp',
    /freshUrl\.value = '';\s*\n\s*freshUrl\.focus\(\);/.test(SESSIONS_UI),
  );
}

function chatAssets() {
  // Files and links that belong to ONE CHAT.
  check('có nút mở khung đó ở thanh tiêu đề', /class="cts-btn"/.test(SESSIONS_UI));
  // A REAL bug: this spot once read `html = '<button class="proj-chip...`, so whenever the chat
  // belonged to a project the button just built was overwritten. That is the most common case, so
  // the button practically did not exist. Hence the check is on the plus sign, not on the string.
  // The chip is built separately (`chipHtml`, the Partners page bar shows it alone) and then ADDED.
  check(
    'chip CỘNG THÊM vào nút đó chứ không gán đè',
    /const chipHtml = proj \? projectChipHtml\(proj\) : '';/.test(SESSIONS_UI) &&
      /return `<button class="proj-chip/.test(SESSIONS_UI) &&
      /markup \+= chipHtml;/.test(SESSIONS_UI) &&
      !/markup = `<button class="proj-chip/.test(SESSIONS_UI) &&
      !/markup = chipHtml/.test(SESSIONS_UI),
  );
  // Long chats produce documents in EVERY chat, including chats outside any project.
  check(
    'nút hiện theo phiên đã lưu, không phụ thuộc project',
    /let markup = openChatId\(\)\s*\n\s*\? \[\s*\n\s*`<button class="cts-btn"/.test(SESSIONS_UI),
  );
  check(
    'gọi endpoint tài sản của phiên',
    /`\/sessions\/\$\{encodeURIComponent\(sid\)\}\/assets\?brain=/.test(SESSIONS_UI),
  );
  // A second drawer for two lists that look alike and behave alike, differing only in their data
  // source, would double every place that needs fixing later.
  check(
    'dùng lại vỏ ngăn kéo của project chứ không dựng khung thứ hai',
    countOf(SESSIONS_UI, /class="pd-panel"/g) === 1 && /drawerMode = 'cuoc'/.test(SESSIONS_UI),
  );
  check(
    'thanh tab dựng động: chế độ cuộc và trợ lý chỉ có tab Tài liệu (file, thư mục, link gộp một chỗ)',
    /if \(inChatMode\(\) \|\| inAssistantMode\(\)\) return \[tabDocs\];/.test(SESSIONS_UI),
  );
  check(
    'mở khung project thì trả chế độ về project',
    /if \(!id \|\| !ensureDrawer\(\)\) return;\s*\n\s*drawerMode = 'project';/.test(SESSIONS_UI),
  );
  check(
    'file đã dời vẫn hiện, mờ đi và gạch ngang',
    /\.pd-row\.mat \{ opacity/.test(STYLE_CSS) &&
      /\.pd-row\.mat \.pd-row-name \{ text-decoration: line-through/.test(STYLE_CSS),
  );
  check('và nói rõ vì sao nó mờ', /đổi tên hoặc dời/i.test(viText('cts.file_gone')));
  // The owner has to know where this list is gathered from, or one missing file costs their trust.
  check('nói thẳng giới hạn: chỉ gom file Naota có nhắc tên', /nhắc tên/.test(viText('cts.note')));
  check('ghi rõ link do ai gửi', !!VI['cts.from_you'] && !!VI['cts.from_naota']);
}

function actionsMenuAndLabelBar() {
  // Three-dot button, room for the project name, and a chip that does not break the label bar.
  // Four hover icons took about 100px of a 280px popover, and hover does NOT exist on a touch
  // screen, where they were four actions nobody could reach. The text now lives in the i18n
  // catalogue, so both halves are checked: the actions row calls the right key, and the key holds
  // the right label. The negative half keeps its meaning: no bare icon action beside the button.
  check(
    'một nút ba chấm thay cho bốn icon hover',
    /icon: 'ellipsis-vertical',\s*\n\s*title: window\.t\('sess\.proj_acts'\)/.test(SESSIONS_UI) &&
      /Chức năng của project/.test(viText('sess.proj_acts')) &&
      !/icon: 'palette',\s*\n\s*title:/.test(SESSIONS_UI),
  );
  check(
    'icon ba chấm có thật trong bộ đã vendor',
    /"ellipsis-vertical":/.test(readDashboard(path.join('vendor', 'lucide-icons.js'))),
  );
  check(
    'và được khai trong manifest (để lần sinh lại còn giữ)',
    JSON.stringify(JSON.parse(readDashboard('icons.manifest.json')).groups).includes(
      'ellipsis-vertical',
    ),
  );
  // Since 0.55.14 every row checks both halves (the key in the .js and the sentence in vi.json).
  // It also covers all five rows the section promises; the old version skipped pin and change icon.
  const actionRows = [
    [/window\.t\('sess\.proj_pin'\)/, /ghim/i, 'sess.proj_pin'],
    [/window\.t\('sess\.proj_icon'\)/, /Đổi icon/, 'sess.proj_icon'],
    [/window\.t\('proj\.rename'\)/, /Đổi tên project/, 'proj.rename'],
    [/window\.t\('sess\.proj_delete'\)/, /Xoá project/, 'sess.proj_delete'],
    [/window\.t\('sess\.proj_back'\)/, /Quay lại danh sách/, 'sess.proj_back'],
  ];
  check(
    'hộp chức năng có đủ ghim, đổi icon, đổi tên, xoá, và lối quay lại',
    /function showProjectActions/.test(SESSIONS_UI) &&
      actionRows.every(
        ([callPattern, labelPattern, key]) =>
          callPattern.test(SESSIONS_UI) && labelPattern.test(viText(key)),
      ),
  );
  check(
    'và có cả lối mở khung Hướng dẫn / File / Link',
    /window\.t\('sess\.proj_drawer'\)/.test(SESSIONS_UI) &&
      /Mở khung Hướng dẫn/.test(viText('sess.proj_drawer')),
  );
  // Go deeper inside the SAME popover: with two floating layers, a click outside the inner one
  // would wrongly close both.
  check(
    'hộp đi sâu trong cùng popover, không bung lớp nổi thứ hai',
    /function showProjectActions\(anchorEl, proj\) \{\s*\n\s*showPopover\(anchorEl, \[/.test(SESSIONS_UI),
  );
  check(
    'nút chức năng không còn nấp sau hover',
    /\.cs-menu-acts \{[^}]*opacity: \.55/.test(STYLE_CSS),
  );
  // The width won back from the four icons must go to the NAME, or the fix changes nothing.
  check('popover rộng ra cho tên project', /\.cs-menu \{[^}]*max-width: 340px/.test(STYLE_CSS));
  check(
    'tên project ở đầu hộp hiện ĐỦ, xuống dòng thay vì cắt ba chấm',
    /wrap: true,/.test(SESSIONS_UI) &&
      /\.cs-menu-lbl\.nhieu-dong \{[^}]*white-space: normal/.test(STYLE_CSS),
  );

  // In a narrow column, a long project name used to push the "HỘI THOẠI" label onto two lines.
  check(
    'chữ HỘI THOẠI không co, không vỡ dòng',
    /\.panel-label > span:first-child \{ flex: none; white-space: nowrap; \}/.test(STYLE_CSS),
  );
  // The label row left an empty band: the chip was forced to fill a whole row EVEN WHEN EMPTY
  // (flex: 1 0 100%), so both buttons always dropped to the next row. Now the chip shares the row
  // and shrinks with an ellipsis, an empty chip takes no room, and only in a narrow column does a
  // chip WITH content take its own row so the project name keeps its full width.
  const consoleCss = readDashboard('console.css');
  check(
    'chip cùng hàng với nhãn, co được (flex: 1 1 auto; min-width: 0)',
    /\.panel-label \.proj-chip-host \{ flex: 1 1 auto; min-width: 0/.test(STYLE_CSS),
  );
  check(
    'CANARY: chip RỖNG không chiếm hàng nào',
    /\.panel-label \.proj-chip-host:empty \{ display: none; \}/.test(STYLE_CSS),
  );
  check(
    'hai nút dồn về mép phải cùng hàng nhãn',
    /\.panel-label \.panel-acts \{[^}]*margin-left: auto/.test(STYLE_CSS) &&
      /<span class="panel-acts">/.test(INDEX_HTML),
  );
  check(
    'cột hẹp: chip CÓ nội dung mới xuống hàng riêng',
    /\.hud-right \.panel-label \.proj-chip-host:not\(:empty\) \{ flex: 1 0 100%; order: 3; \}/.test(
      consoleCss,
    ) && /\.panel-label \{[^}]*flex-wrap: wrap/.test(STYLE_CSS),
  );
}

chipPlacement();
chatPageBar();
narrowChip();
chipReadsSessionProject();
instructionsFlush();
uploadsGoToSources();
multiFileAndLocalDrop();
pinAndRemoveFiles();
onboarding();
oneDrawerEveryWidth();
drawerTranslations();
feedbackRound();
chatAssets();
actionsMenuAndLabelBar();

console.log('');
if (failures.length) {
  console.log('ĐỎ ' + failures.length + ' mục');
  process.exit(1);
}
console.log('Tất cả xanh.');
