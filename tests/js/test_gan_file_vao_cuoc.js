/*
 * Attaching files and links by hand to ONE conversation (the "In this conversation" drawer).
 *
 *   node tests/js/test_gan_file_vao_cuoc.js
 *
 * The drawer already detected files and links by itself, but offered no way to add any, while the
 * Project drawer right beside it could search, upload, paste a link, pin and remove.
 *
 * The easiest places to get wrong each have their own guard:
 * - Both modes must share ONE set of panes. A copied documents pane for conversations doubles
 *   every future fix, and the copies drift apart at the very next change.
 * - Every add/remove/pin goes through ONE place that picks the URL root (assetBase). Hard-coding
 *   "/projects/" inside a function makes conversation mode quietly write into the last project.
 * - DETECTED rows have no id, so they must not show remove/pin buttons: a click would call the
 *   route with an empty id and fail without a word.
 * - If Naota cannot see what was attached, the button is just a list to look at.
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const readDashboard = (rel) => fs.readFileSync(path.join(ROOT, 'dashboard', rel), 'utf8');
const readServer = (rel) => fs.readFileSync(path.join(ROOT, 'server', rel), 'utf8');
const SU = readDashboard('sessions-ui.js');
const MAIN_PY = readServer('main.py');
const SESSIONS_PY = readServer('sessions.py');
const VI = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
const EN = JSON.parse(readDashboard(path.join('i18n', 'en.json')));

const failedNames = [];
function check(name, passed, detail) {
  const extra = !passed && detail ? `  [${detail}]` : '';
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failedNames.push(name);
}

// First match of `pattern` in `text`, or '' when there is none.
const firstMatch = (text, pattern) => (text.match(pattern) || [''])[0];
const countMatches = (text, pattern) => (text.match(pattern) || []).length;

// Build a small helper from sessions-ui.js into a real function, or a no-op stand-in.
function liftHelper(pattern, fallback, name) {
  return new Function(`${firstMatch(SU, pattern) || fallback}; return ${name};`)();
}

function checkSharedPanes() {
  // paneCuocFile/paneCuocLink were the old copies. If either survives, conversation mode still
  // takes its own road and nothing added to projects later will reach it.
  check(
    'bỏ hẳn hai pane riêng của chế độ cuộc',
    !/function paneCuocFile/.test(SU) && !/function paneCuocLink/.test(SU),
  );
  // Since 2026-11-13 (owner) files, folders and links live in ONE documents pane drawn by
  // documentsPaneHtml in every mode.
  check(
    'veDrawer dùng chung MỘT pane tài liệu (file, thư mục, link) cho mọi chế độ',
    /drawerTab === 'learned'\s*\? notesPaneHtml\(data\)\s*: drawerTab === 'instr'\s*\? instructionsPaneHtml\(data\)\s*: documentsPaneHtml\(data\)/.test(
      SU,
    ) &&
      countMatches(SU, /function documentsPaneHtml\(/g) === 1 &&
      !/function paneLink\(/.test(SU),
  );
  // Project, conversation and assistant share one drawer, so the data that is open is read in ONE
  // place. Branching again in each function means a fourth mode misses exactly one spot.
  check(
    'có hàm đọc dữ liệu đang mở, không rẽ nhánh ở từng chỗ',
    /function drawerData\(\) \{\s*return inChatMode\(\) \? chatDocs : inAssistantMode\(\) \? assistantDocs : projectDetail;\s*\}/.test(
      SU,
    ),
  );
}

const ROUTED_ACTIONS = [
  'attachFile',
  'detachFromResults',
  'toggleFilePin',
  'detachFile',
  'attachLink',
  'toggleLinkPin',
  'detachLink',
];

function checkSingleUrlRoot() {
  check(
    'có hàm assetBase trả gốc theo chế độ',
    /function assetBase\(\)[\s\S]{0,240}`\/sessions\/\$\{[\s\S]{0,80}\}\/assets`[\s\S]{0,120}`\/projects\//.test(
      SU,
    ),
  );
  for (const action of ROUTED_ACTIONS) {
    const body = firstMatch(SU, new RegExp('async function ' + action + '\\([\\s\\S]*?\\n\\t\\}'));
    // postAsset() is assetBase() plus the extra fields of the mode (assistant mode must send
    // `brain`).
    check(
      `${action} gọi qua assetBase()/postAsset(), không nhúng cứng /projects/`,
      /assetBase\(\)|postAsset\(/.test(body) && !/[`'"]\/projects\//.test(body),
      body.slice(0, 90),
    );
  }
  check(
    'nạp lại chi tiết cũng theo chế độ',
    /async function reloadDrawerData\(\)[\s\S]{0,200}loadChatDocs\(\)[\s\S]{0,160}loadProjectDetail/.test(
      SU,
    ),
  );
  // The chip only shows PROJECT counts. Calling fetchProjects() after each conversation attach
  // would rescan every project per click and change nothing on screen.
  check(
    'chỉ project mới nạp lại danh sách cho chip',
    /function refreshChipCounts\(\) \{\s*if \(drawerMode === 'project'\) fetchProjects\(\);\s*\}/.test(SU),
  );
}

// Detected rows have their own builder. Look only inside that function: scanning the whole of
// assetRowHtml lets the regex slide into the ordinary row, which always has pd-ghim, so the check
// would pass even when wrong.
const detectedBranch = firstMatch(SU, /function autoRowHtml\(spec\) \{[\s\S]*?\n\t\}\n/);

function checkDetectedRows() {
  check(
    'assetRowHtml chuyển hàng tự dò sang hàm riêng',
    /function assetRowHtml\(spec\) \{\s*if \(spec\.tuDong\) return autoRowHtml\(spec\);/.test(SU),
  );
  check(
    'hàng tự dò có nhánh riêng, không mang nút hành động',
    !!detectedBranch && !/pd-ghim/.test(detectedBranch) && !/pd-go/.test(detectedBranch),
  );
  check(
    'và vẫn mở ra đọc được - việc chính của nó',
    /rowBodyOpen\(spec, phrase\('proj\.open_file'\)\)/.test(detectedBranch) &&
      /function rowBodyOpen[\s\S]{0,160}pd-row-body mo-duoc/.test(SU),
  );
  check(
    'noiHang bỏ qua hàng không có id thay vì gọi route với id rỗng',
    /if \(!rowEl\.dataset\.id\) \{[\s\S]{0,220}return;/.test(SU),
  );
  check(
    'danh sách chia nhóm: gắn tay lên trên, tự dò xuống dưới',
    /cts\.added_group/.test(SU) && /cts\.auto_group/.test(SU) && /file\.manual/.test(SU),
  );
  check(
    'kết quả tìm kiếm chỉ đối chiếu file GẮN TAY (file tự dò không gỡ được)',
    /if \(file\.id\) byPath\[file\.path\] = file;/.test(SU),
  );
}

function checkDragAndDrop() {
  // Conversation mode used to leave dropped files to the chat box because it had nowhere to keep
  // documents. It has a place now, and the OPEN drawer covers most of the screen: a drop on it
  // that lands in the chat box is the same reflex bug already fixed for projects.
  check(
    'vùng thả không còn loại trừ chế độ cuộc',
    !/drawerMode !== 'project'/.test(SU) && !/carriesFiles\(evt\) \|\| drawerMode/.test(SU),
  );
  check(
    'cờ data-localdrop bật ở CẢ hai chế độ (không gỡ đi ở chế độ cuộc)',
    !/removeAttribute\(['"]data-localdrop['"]\)/.test(SU),
  );
}

function checkServerStore() {
  check(
    'kho có bảng riêng cho tài liệu của cuộc',
    /CREATE TABLE IF NOT EXISTS session_files/.test(SESSIONS_PY) &&
      /CREATE TABLE IF NOT EXISTS session_links/.test(SESSIONS_PY),
  );
  // Storing the brain again here would let a conversation point at another brain's files,
  // bypassing _safe_path through DATA rather than a code bug, which no fence would catch.
  // Cut out the exact CREATE TABLE statement first, for the same reason as above.
  const sessionFilesTable = firstMatch(
    SESSIONS_PY,
    /CREATE TABLE IF NOT EXISTS session_files \([\s\S]*?\);/,
  );
  check(
    'CANARY: bảng KHÔNG có cột brain (brain lấy từ phiên)',
    !!sessionFilesTable && !/brain/.test(sessionFilesTable),
  );
  check(
    'xoá hội thoại thì tài liệu đi theo (khoá ngoại)',
    /session_files \(id TEXT PRIMARY KEY, session_id TEXT NOT NULL\s+REFERENCES sessions\(id\) ON DELETE CASCADE, path/.test(
      SESSIONS_PY,
    ),
  );
  check(
    'có trần số lượng để một cuộc dài không âm thầm phình',
    /SESSION_ASSETS_MAX = \d+/.test(SESSIONS_PY) && /SESSION_ASSETS_MAX/.test(MAIN_PY),
  );
}

function checkServerRoutes() {
  // Order is checked inside the cut-out function body: a character window would turn red just
  // because someone added a comment line.
  const addFileRoute = firstMatch(MAIN_PY, /def sessions_add_file\([\s\S]*?\n\n\n/);
  // 2026-11-12 (owner asked to pick whole folders): the fence moved one call down into
  // `_asset_target`, shared by the project, chat and agent routes. It takes a file or a folder
  // and still refuses the empty path.
  const assetTarget = firstMatch(MAIN_PY, /def _asset_target\([\s\S]*?\n\n\n/);
  const targetCall = addFileRoute.indexOf('_asset_target(_session_brain_name(row), path)');
  check(
    'route thêm file kiểm đường dẫn TRƯỚC khi ghi kho',
    targetCall > 0 &&
      targetCall < addFileRoute.indexOf('add_session_file') &&
      assetTarget.indexOf('_safe_path(brain, path)') > 0,
  );
  // An empty path resolves to the brain root, and a folder "exists", so it stays refused by the
  // `if rel and ...` guard.
  check(
    'a file or a real folder is taken, the empty path (the ceiling itself) is not',
    /if rel and target\.is_dir\(\):\n\s+return f"\{rel\}\/", target\.name, True\n\s+if not target\.is_file\(\):/.test(
      assetTarget,
    ),
  );
  check(
    'brain lấy từ phiên, không nhận từ client',
    /sessions_add_file[\s\S]{0,300}_session_brain_name\(row\)/.test(MAIN_PY) &&
      /def _session_brain_name\(row: dict\) -> str:[\s\S]{0,150}row\.get\("brain"\)/.test(MAIN_PY),
  );
  check(
    'link chỉ nhận http/https',
    /sessions_add_link[\s\S]{0,500}_http_url_refusal\(clean\)/.test(MAIN_PY) &&
      /def _http_url_refusal\([\s\S]{0,300}\^https\?:\/\//.test(MAIN_PY),
  );
  check(
    'danh sách trộn hai nguồn, bản gắn tay thắng khi trùng',
    /files = hand_files \+ \[entry for entry in found_files/.test(MAIN_PY) &&
      /links = hand_links \+ \[entry for entry in found_links/.test(MAIN_PY),
  );
  // Cleaning away a document the user attached leaves a row pointing at nothing.
  check(
    'media_gc giữ lại file gắn tay của cuộc',
    /(get_store\(\)|store)\.all_project_file_paths\(\)\s*\n?\s*\| (get_store\(\)|store)\.all_session_file_paths\(\)/.test(
      MAIN_PY,
    ),
  );
}

function checkPromptSeesAttachments() {
  check(
    'có khối tài liệu của cuộc ghép vào system prompt',
    /def _session_block\(session_id: str\) -> str:/.test(MAIN_PY) &&
      /prompt = _append_optional\(prompt, _session_block, session_id\)/.test(MAIN_PY),
  );
  // Two copied blocks let the token ceiling drift, and a drifting ceiling stays invisible until
  // a bill or a quota error shows up.
  check(
    'dùng CHUNG bộ luật liệt kê/nạp ghim với project, không chép đôi',
    /def _liet_ke_tai_lieu\(/.test(MAIN_PY) &&
      countMatches(MAIN_PY, /PROJECT_GHIM_TONG_MAX\n/g) <= 1,
  );
  check(
    'lượt chat dashboard truyền session_id vào prompt',
    countMatches(MAIN_PY, /session_id=conv_sid/g) >= 3,
  );
}

const DRAWER_KEYS = [
  'cts.added_group',
  'cts.auto_group',
  'cts.auto_links_group',
  'cts.pin_note',
  'cts.confirm_remove_file',
  'cts.confirm_remove_link',
];

function checkLabelsAndRows() {
  for (const key of DRAWER_KEYS) check(`nhãn ${key} có ở cả vi và en`, !!VI[key] && !!EN[key]);
  check(
    'chú thích ghim nói rõ chỉ áp cho RIÊNG cuộc này',
    /RIÊNG cuộc này/.test(VI['cts.pin_note'] || ''),
  );
  const emptyText = VI['cts.files_empty'] || '';
  check(
    'ô rỗng chỉ luôn đường thêm vào chứ không chỉ báo trống',
    /Thêm tài liệu/.test(emptyText) &&
      /link/.test(emptyText) &&
      VI['proj.add_doc'] === 'Thêm tài liệu',
  );
  // A detected link shows its clickable address on the NAME line; the line below only says who
  // sent it. Putting the address on both lines makes a 40px row say the same thing twice.
  check(
    'link tự dò không lặp địa chỉ ở cả hai dòng',
    /tuDong: true,\s*icon: 'link',\s*tenHtml: linkTagHtml\(link\),\s*sub: link\.vai === 'user'/.test(SU),
  );
  // The strike-through means "this file has moved". Deriving it from moDuoc would strike every
  // link row, since a link has no notion of being openable.
  check(
    'gạch ngang là cờ RIÊNG, không suy từ moDuoc',
    detectedBranch.includes("`<div class=\"pd-row${spec.mat ? ' mat' : ''}\" data-path=") &&
      !/spec\.moDuoc \? ' mat'/.test(SU),
  );
  check(
    'chú thích ghim chỉ hiện khi đã có hàng ghim được',
    /function hasPinnableRows\(data\)/.test(SU) &&
      /hasPinnableRows\(data\)\s*\? `<div class="pd-note">/.test(SU),
  );
}

// Whole folders (2026-11-12, owner asked to pick folders). The drawer serves the project, the
// chat and the agent, so all of this holds for the three of them.
function checkFolders() {
  // The result row has its own builder, so the search code is that builder plus findFiles.
  const searchFn =
    firstMatch(SU, /function searchResultHtml\([\s\S]*?\n\t\}\n/) +
    firstMatch(SU, /async function findFiles\([\s\S]*?\n\t\}\n/);
  check(
    'the brain search asks for folders too',
    searchFn.includes('&mode=name&include_dirs=true&limit=20&q='),
  );
  check(
    'a folder result goes by its path with a trailing slash, the spelling the server stores',
    /const isDir = item\.type === 'dir';\s*const pathText = isDir \? asFolderPath\(item\.path\) : item\.path;/.test(
      searchFn,
    ) &&
      searchFn.includes('data-path="${escapeHtml(pathText)}"') &&
      searchFn.includes("ic(isDir ? 'folder' : fileIconName(item.name))") &&
      searchFn.includes('rows.map(searchResultHtml)'),
  );
  // The helpers really run: Add / Remove finds a row again only if both sides spell the path alike.
  const folderPath = liftHelper(
    /function asFolderPath\(raw\) \{[\s\S]*?\n\t\}/,
    'function asFolderPath(){}',
    'asFolderPath',
  );
  const isFolderRow = liftHelper(
    /function isFolderEntry\(file\) \{[\s\S]*?\n\t\}/,
    'function isFolderEntry(){}',
    'isFolderEntry',
  );
  check(
    'asFolderPath leaves exactly one trailing slash',
    folderPath('a/b') === 'a/b/' && folderPath('a/b//') === 'a/b/',
  );
  check(
    "a row is a folder by the server's flag or by its slash, never by a missing extension",
    isFolderRow({ dir: true, path: 'a' }) &&
      isFolderRow({ path: 'a/b/' }) &&
      !isFolderRow({ path: 'a/README' }) &&
      !isFolderRow(null),
  );
  check(
    "a folder row never gets the 'delete from the brain' button",
    SU.includes('xoaDuoc: present && !isDir'),
  );
  check(
    'a folder row opens the Files page instead of the editor',
    /function openDocument\(file\) \{\s*if \(isFolderEntry\(file\)\) \{\s*openFolderEntry\(file\);\s*return;\s*\}/.test(
      SU,
    ) && /window\.NaotaOpenFiles\(asFolderPath\(pathText\)\)/.test(SU),
  );
  check(
    "the folder's pin and open titles exist in both languages",
    ['proj.pin_on_dir', 'proj.open_dir'].every((key) => VI[key] && EN[key] && VI[key] !== EN[key]),
  );
  check(
    'the search box says folders can be found',
    /thư mục/.test(VI['proj.search_ph']) &&
      /folder/.test(EN['proj.search_ph']) &&
      /thư mục/.test(VI['teams.pick.doc_search_ph']) &&
      /folder/.test(EN['teams.pick.doc_search_ph']),
  );
}

checkSharedPanes();
checkSingleUrlRoot();
checkDetectedRows();
checkDragAndDrop();
checkServerStore();
checkServerRoutes();
checkPromptSeesAttachments();
checkLabelsAndRows();
checkFolders();

console.log('');
if (failedNames.length) {
  console.log(`ĐỎ ${failedNames.length} mục`);
  process.exit(1);
}
console.log('Tất cả xanh.');
