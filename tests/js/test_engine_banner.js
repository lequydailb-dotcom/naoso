/* Dải báo "chưa kết nối Model AI" trên thanh trạng thái.

       node tests/js/test_engine_banner.js

   Bản cũ nối tên engine, câu lỗi máy chủ trả về và lời hướng dẫn thành một chuỗi dài hơn cả
   thanh trạng thái, nên bị cắt ngang, mà phần bị cắt lại đúng là phần bảo người dùng phải làm
   gì. Lời hướng dẫn còn sai chỗ (mở terminal gõ /login) trong khi nay kết nối nằm ở trang
   Models, và người dùng cũng chẳng cần biết "bộ não claude" là gì.

   Test đọc mã thật của console.js chứ không dựa vào trí nhớ: ai sửa chữ mà quên rào thì CI đỏ. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readText = (...parts) => fs.readFileSync(path.join(dashboardDir, ...parts), 'utf8');

const consoleJs = readText('console.js');
const consoleCss = readText('console.css');
// Chữ của dải báo nay nằm trong từ điển: console.js gọi window.t("cs.eng_*"), câu tiếng Việt ở
// i18n/vi.json. Vì vậy mỗi điều về câu chữ phải kiểm cả hai phía: giao diện gọi đúng khoá, và
// khoá đó chứa đúng câu. Kiểm một phía thì test có lỗ.
const viDict = JSON.parse(readText('i18n', 'vi.json'));

const failures = [];
function check(label, passed, detail) {
  const extra = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + extra);
  if (!passed) failures.push(label);
}

const has = (haystack, needle) => haystack.indexOf(needle) !== -1;
// Khoá được gọi trong hàm (nháy đơn hay nháy kép đều được) và câu của khoá có chứa đoạn chữ mong đợi.
const quotedIn = (body, key) =>
  new RegExp('[\'"]' + key.replace(/\./g, '\\.') + '[\'"]').test(body);
const keyCarries = (body, key, phrase) => quotedIn(body, key) && has(viDict[key] || '', phrase);

// Cắt đúng thân refreshEngineBanner để không bắt nhầm chuỗi ở chỗ khác trong file.
const bannerStart = consoleJs.indexOf('async function refreshEngineBanner()');
const bannerEnd = consoleJs.indexOf('\n\tfunction boot()', bannerStart);
check('có hàm refreshEngineBanner', bannerStart !== -1 && bannerEnd > bannerStart);
const bannerFn = consoleJs.slice(bannerStart, bannerEnd);
// Tên biến mà hàm đặt cho phần tử dải báo (tra theo id).
const bannerVar =
  (bannerFn.match(/const (\w+) = document\.getElementById\(['"]engineBanner['"]\)/) || [])[1] || '?';

function checkNoJargon() {
  check('dải báo không nhắc chữ "Bộ não"', !has(bannerFn, '"Bộ não'));
  check('không còn bảo mở terminal gõ /login', !has(bannerFn, '/login'));
  check(
    'câu lỗi của máy chủ không bị nối vào dải báo',
    !/\w+\.message/.test(bannerFn) || has(bannerFn, bannerVar + '.title'),
  );
}

function checkTellsWhatToDo() {
  check(
    'nói rõ là chưa kết nối Model AI',
    keyCarries(bannerFn, 'cs.eng_nomodel', 'Chưa kết nối Model AI'),
  );
  check(
    'mời người dùng bấm vào',
    keyCarries(bannerFn, 'cs.eng_nomodel', 'bấm để kết nối'),
  );
}

// Dải báo nằm cùng hàng với các nút khác trên thanh trạng thái. Dài quá khoảng 60 ký tự là màn
// hình thường cắt mất, mà cắt thì mất luôn lời hướng dẫn. Câu thật không còn trong console.js,
// nên lấy tên khoá ở đây rồi tra câu trong vi.json, đó mới là chữ hiện lên.
function checkFitsStatusBar() {
  const keyMatch = bannerFn.match(
    new RegExp(bannerVar + '\\.innerHTML\\s*=\\s*WARN_ICON[^;]*?window\\.t\\([\'"]([\\w.]+)[\'"]\\)'),
  );
  check('lấy được câu của dải báo', !!keyMatch && !!viDict[keyMatch[1]]);
  if (!keyMatch) return;
  const shown = String(viDict[keyMatch[1]] || '').trim();
  check(`dải báo đủ ngắn (${shown.length} ký tự, tối đa 60)`, shown.length <= 60);
  check('không còn nối chuỗi hướng dẫn dài', !/\+ ['"] ['"] \+ \(ENGINE_FIX_UI/.test(bannerFn));
}

// Chi tiết kỹ thuật vẫn cần khi đi hỏi, chỉ dời vào tooltip cho khỏi chiếm chỗ.
function checkTooltip() {
  check('chi tiết kỹ thuật còn trong tooltip', has(bannerFn, bannerVar + '.title'));
  check(
    'tooltip chỉ sang trang Models',
    keyCarries(bannerFn, 'cs.eng_gotomodels', 'trang Models'),
  );
}

// Báo "chưa kết nối" mà không đưa người ta tới chỗ kết nối thì chỉ là kêu ca.
function checkClickable() {
  check('dải báo có bắt sự kiện bấm', /_eb\.addEventListener\(['"]click['"]/.test(consoleJs));
  check('bấm vào thì chuyển sang trang Models', /navigateTo\(['"]models['"]\)/.test(consoleJs));
  check(
    'CSS đổi con trỏ thành bàn tay',
    /\.engine-banner\s*\{[^}]*cursor:\s*pointer/s.test(consoleCss),
  );
  check('bảng tra ENGINE_FIX_UI cũ đã bỏ', !has(consoleJs, 'ENGINE_FIX_UI'));
}

// Lúc tải trang lần đầu, câu trả lời sức khoẻ engine hay về trước từ điển. Dải báo khi đó được
// vẽ bằng khoá thô `cs.eng_nomodel` và giữ nguyên tới lượt hỏi 90 giây sau. Chạy hàm thật: vẽ
// khi chưa có từ điển, cho từ điển tới, rồi dải báo phải mang câu thật mà không hỏi lại máy chủ.
function buildPage(drawFrom) {
  const handlers = {};
  const state = { dict: null, requests: 0 };
  const banner = { hidden: true, innerHTML: '', title: '' };
  const fakeWindow = {
    t: (key) => (state.dict && state.dict[key]) || key,
    addEventListener: (name, handler) => {
      (handlers[name] = handlers[name] || []).push(handler);
    },
  };
  const fakeDocument = { getElementById: (id) => (id === 'engineBanner' ? banner : null) };
  const fakeFetch = async () => {
    state.requests++;
    const health = { engines: { claude: { ok: false, message: 'not signed in' } } };
    return { ok: true, json: async () => health };
  };
  const factory = new Function(
    'window',
    'document',
    'fetch',
    'WARN_ICON',
    'esc',
    consoleJs.slice(drawFrom, bannerEnd) + '\nreturn { refreshEngineBanner: refreshEngineBanner };',
  );
  const exported = factory(fakeWindow, fakeDocument, fakeFetch, '<i></i>', (x) => String(x));
  const emit = (name) => (handlers[name] || []).forEach((handler) => handler());
  return { exported, banner, state, emit };
}

async function checkRedrawAfterDictionary() {
  const keptStart = consoleJs.indexOf('\tlet _engineDead = [];');
  check(
    'phần giữ kết quả sức khoẻ và hàm vẽ nằm ngay trước boot()',
    keptStart !== -1 && keptStart < bannerEnd,
  );
  const page = buildPage(keptStart !== -1 ? keptStart : bannerStart);
  await page.exported.refreshEngineBanner();
  check(
    'chưa có từ điển thì dải báo vẫn hiện (phần này chưa từng lỗi)',
    page.banner.hidden === false && page.state.requests === 1,
  );
  page.state.dict = viDict;
  page.emit('naota:i18n');
  const html = page.banner.innerHTML;
  check(
    'từ điển tới thì dải báo vẽ lại bằng câu thật',
    has(html, 'Chưa kết nối Model AI') && !has(html, 'cs.eng_nomodel'),
    html,
  );
  const tip = page.banner.title;
  check('tooltip cũng được vẽ lại', !has(tip, 'cs.eng_') && tip.length > 0, tip);
  check('vẽ lại không gọi máy chủ thêm lần nào', page.state.requests === 1);
}

checkNoJargon();
checkTellsWhatToDo();
checkFitsStatusBar();
checkTooltip();
checkClickable();

checkRedrawAfterDictionary().then(() => {
  console.log();
  if (failures.length) {
    console.log('THAT BAI ' + failures.length + ': ' + failures.join(', '));
    process.exit(1);
  }
  console.log('OK - test_engine_banner: tat ca pass');
});
