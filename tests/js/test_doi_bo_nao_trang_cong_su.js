/* Chuyển sang bộ não khác lúc đang mở trang Cộng sự.

       node tests/js/test_doi_bo_nao_trang_cong_su.js

   Anh Vương báo: vào phần agent thì giật, trợ lý và cài đặt tải rất chậm, đổi não thì màn hình
   đen hoặc trắng tinh, còn khung chat ở giữa lại hiện hội thoại cũ.

   Một cú bấm nhưng có ba nguyên nhân riêng:

     1. Treo màn hình. Ô chọn brain đổi là app.js tải lại toàn bộ số liệu của màn chính: /graph,
        rồi /agents, /skills, /workflows (loadBrainStats) trùng với những gì trang Cộng sự tự
        gọi, thêm /memory/stats và /vault/check. Trình duyệt chỉ mở 6 kết nối cùng lúc nên trang
        đang xem phải chờ. Thư viện đồ thị lại chạy warmupTicks đồng bộ trên mọi node ngay khi có
        dữ liệu, làm trắng màn vài giây cho một đồ thị nằm ở màn chính, không ai đang nhìn. Để
        dành tới lúc quay về màn chính là gỡ được cả hai.

     2. Hội thoại cũ. app.js nhớ phiên đang xem của từng brain để lúc quay lại thì mở tiếp. Ở
        trang Cộng sự, phiên đang xem là agent:<slug> của một trợ lý chứ không phải cuộc chính,
        nên nhớ rồi khôi phục nó là đè lên phiên trang Cộng sự vừa mở cho brain mới.

     3. Đồ thừa của brain cũ. Khi đổi brain, console.js gọi renderPage trực tiếp, không qua
        navigateTo, nên roi() của trang không chạy. Một moPhien đang đợi mạng vẫn mở phiên brain
        cũ vào khung mới dựng, và _phienTruoc vẫn chỉ vào cuộc chính của brain cũ.

   CI chỉ có node, nên ở đây khoá những gì đọc ra được từ mã nguồn. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readSource = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');

const appJs = readSource('app.js');
const consoleJs = readSource('console.js');
const workspaceJs = readSource('workspace.js');
const indexHtml = readSource('index.html');

const failures = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failures.push(label);
}

const contains = (text, needle) => text.indexOf(needle) !== -1;
// Lấy đoạn từ một mốc mở tới mốc đóng đầu tiên sau nó.
function sliceAfter(text, opener, closer) {
  const at = text.indexOf(opener);
  return { at, body: text.slice(at, text.indexOf(closer, at)) };
}

const brainChange = sliceAfter(appJs, "graphSource.addEventListener('change'", '\n});');
const onBrainChange = brainChange.body;
check('có handler đổi brain trong app.js', brainChange.at !== -1 && onBrainChange.length > 0);

// Phần 1: việc của màn chính phải chờ tới lúc người dùng quay về đó.
const homeRefresh = appJs.slice(
  appJs.indexOf('function refreshMainPane()'),
  appJs.indexOf('// Called by console.js on each page change'),
);
const graphRecompute = consoleJs.slice(
  consoleJs.indexOf('function recomputeGraph()'),
  consoleJs.indexOf('window.NaotaRecomputeGraph = recomputeGraph'),
);

function checkHomeWorkDeferred() {
  const directCalls = ['rebuildGraph()', 'loadBrainStats()', 'probeVault()', 'fetchMemoryStats()'];
  check(
    'handler không gọi trực tiếp việc của màn chính',
    directCalls.every((call) => !contains(onBrainChange, call)),
  );
  check(
    'handler đi qua refreshMainPane() (tên cũ capNhatManChinh)',
    contains(onBrainChange, 'refreshMainPane()'),
  );
  check(
    'refreshMainPane để dành việc khi chưa ở màn chính',
    /if \(!mainPaneOpen\(\)\) \{/.test(homeRefresh) && /cockpitPending = true;/.test(homeRefresh),
  );
  check(
    'lúc để dành thì xoá số note của brain cũ (ô này hiện cả ở trang quản lý)',
    /graphStats\.textContent = '-';/.test(homeRefresh),
  );
  const homeJobs = [
    'rebuildGraph()',
    'watchGraph()',
    'fetchMemoryStats()',
    'loadBrainStats()',
    'probeVault()',
  ];
  check(
    'về màn chính thì làm đủ năm việc',
    homeJobs.every((job) => contains(homeRefresh, job)),
  );
  check(
    'app.js mở NaotaCockpit.veManChinh cho console.js',
    /window\.NaotaCockpit = \{\s*veManChinh\(\)/.test(appJs),
  );
  check(
    'mainPaneOpen (tên cũ _oManChinh) hỏi NaotaNav, không có thì coi như đang ở màn chính (số liệu không bị treo)',
    /window\.NaotaNav\.active\(\) === 'home'/.test(appJs) &&
      /catch \(err\) \{\s*return true;\s*\}/.test(appJs),
  );
  // Việc để dành phải được làm đúng lúc về màn chính, không thì đồ thị cứ đứng ở brain cũ.
  check(
    'recomputeGraph làm việc để dành khi active === home',
    /current === ['"]home['"]/.test(graphRecompute) && /NaotaCockpit\.veManChinh\(\)/.test(graphRecompute),
  );
  check(
    'gọi veManChinh trước lối thoát khi không có đồ thị (bản lite vẫn cần số đúng)',
    graphRecompute.indexOf('veManChinh()') < graphRecompute.indexOf('if (!graph) return;'),
  );
}

// Phần 2: phiên của trợ lý không được coi là cuộc chính của brain.
function checkAgentSessionNotRemembered() {
  check(
    'console.js biết những trang nào giữ khung chat',
    /const TRANG_GIU_CHAT = \[['"]workspace['"], ['"]coding['"]\]/.test(consoleJs) &&
      /giuKhungChat\(\) \{\s*return _chatSlots\.length > 0/.test(consoleJs),
  );
  const chatHolders = /TRANG_GIU_CHAT = \[[^\]]*\]/.exec(consoleJs)[0];
  check(
    'trang Trò chuyện không có trong danh sách đó (vì nó là cuộc chính)',
    !/['"]chat['"]/.test(chatHolders),
  );
  check(
    'app.js kiểm trước rồi mới nhớ phiên của brain cũ',
    /if \(activeSid && !wantsChat\) lastViewedByBrain\[prevBrainPath\] = activeSid;/.test(
      onBrainChange,
    ),
  );
  check(
    'app.js không mở lại cuộc chính đè lên phiên trang kia vừa mở',
    /if \(!wantsChat && lastViewedByBrain\[newBrain\]\) loadSession/.test(onBrainChange),
  );
  check('khung của brain cũ luôn được xoá trắng', contains(onBrainChange, 'clearChatView();'));
}

// Phần 3: trang Cộng sự dựng lại từ đầu, không mang theo gì của brain cũ.
function checkWorkspaceStartsClean() {
  // mountPage() dọn qua resetForMount() trước khi dựng khung.
  const mountHead = workspaceJs.slice(
    workspaceJs.indexOf('function mountPage(root, options)'),
    workspaceJs.indexOf('root.innerHTML ='),
  );
  const resetAt = workspaceJs.indexOf('function resetForMount() {');
  const resetBody = workspaceJs.slice(resetAt, workspaceJs.indexOf('\n\t}\n', resetAt));
  const renderHead = /resetForMount\(\);/.test(mountHead) ? resetBody : '';
  check('render() vô hiệu các moPhien còn đợi mạng', /openTicket\+\+;/.test(renderHead));
  check('render() bỏ _phienTruoc của brain cũ', /mainChatBefore = null;/.test(renderHead));
  check(
    'render() làm rỗng sổ phiên và tiến độ',
    /view\.sessionCuaPhien = \{\};/.test(renderHead) && /view\.tienDo = \{\};/.test(renderHead),
  );
  check(
    'render() xoá danh sách cũ và hạ daTai (để không hiện nhầm màn đầu của brain mới)',
    /view\.agents = \[\];\s*view\.workflows = \[\];/.test(renderHead) &&
      /listLoaded = false;/.test(renderHead),
  );
  check('render() đóng menu nổi đang gắn vào body', /closeMenu\(\);/.test(renderHead));
}

// Phần 4: chọn folder ngoài cũng tính là đổi brain. Gán .value không phát sự kiện change, nên
// trước đây chỉ đồ thị vẽ lại, còn khung chat, trang Cộng sự và cây thư mục vẫn ở não cũ.
function checkExternalFolder() {
  const useFolder = sliceAfter(appJs, "document.getElementById('fmUse')", '\n});').body;
  check(
    'nút Dùng folder này phát sự kiện đổi brain',
    /graphSource\.dispatchEvent\(new Event\('change'\)\)/.test(useFolder),
  );
}

// Phần 5: mỗi script có ?v= để trình duyệt bỏ bản cũ trong bộ nhớ đệm.
function checkCacheBusting() {
  for (const script of ['app.js', 'console.js', 'workspace.js', 'studio.js']) {
    const tag = new RegExp('/static/' + script.replace('.', '\\.') + '\\?v=(\\d+)').exec(indexHtml);
    check(
      `index.html gắn ?v= cho ${script} (sửa file thì tăng số, kẻo máy khách chạy bản cũ)`,
      !!tag,
    );
  }
}

checkHomeWorkDeferred();
checkAgentSessionNotRemembered();
checkWorkspaceStartsClean();
checkExternalFolder();
checkCacheBusting();

console.log();
if (failures.length) {
  console.log('THAT BAI ' + failures.length + ': ' + failures.join(', '));
  process.exit(1);
}
console.log('OK - doi bo nao o trang Cong su');
