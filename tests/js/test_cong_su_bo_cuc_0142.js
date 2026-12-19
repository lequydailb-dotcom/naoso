// Requests made after looking at the Partners (Cộng sự) page:
// - an assistant card shows the TIME OF THE LAST MESSAGE on the name row, as the chat list does;
// - the right column (History, Jobs, Settings) is HIDDEN by default on wide screens, a button
//   shows it, and the choice is remembered;
// - the list column is wider and can be DRAGGED at its edge (the right column too), with the
//   width remembered;
// - with the right column hidden, chat text spreads out instead of stopping at 72 characters.
//
//     python tests/run.py --js cong_su_bo_cuc_0142 -v
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const ROOT = path.join(__dirname, '..', '..');
const readDashboard = (...parts) => fs.readFileSync(path.join(ROOT, 'dashboard', ...parts), 'utf8');
const src = readDashboard('workspace.js');
const css = readDashboard('console.css');
const vi = JSON.parse(readDashboard('i18n', 'vi.json'));
const en = JSON.parse(readDashboard('i18n', 'en.json'));

let failureCount = 0;
function check(name, passed, detail) {
  const extra = passed || !detail ? '' : '  ' + detail;
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failureCount += 1;
}

// The slice of workspace.js from `startMarker` up to the next `endMarker`.
function sourceBetween(startMarker, endMarker) {
  const start = src.indexOf(startMarker);
  return src.slice(start, src.indexOf(endMarker, start + startMarker.length));
}

// Run a slice of workspace.js in a sandbox, then return what `exportLine` put on globalThis.
function runSlice(code, globals, exportLine) {
  const sandbox = vm.createContext(globals);
  vm.runInContext(code + '\n' + exportLine, sandbox);
  return sandbox;
}

// ---------- time of the last message ----------

function checkLastMessageTime() {
  const timeCode = sourceBetween('\tfunction shortTime(stamp, now) {', '\tfunction timeHtml(stamp) {');
  const { shortTime } = runSlice(
    timeCode,
    { t: (key) => (key === 'ws.yesterday' ? vi['ws.yesterday'] : key) },
    'globalThis.shortTime = shortTime;',
  );
  const now = new Date(2026, 9, 14, 22, 30).getTime();
  const seconds = (y, mo, d, h, mi) => new Date(y, mo, d, h, mi).getTime() / 1000;
  const today = shortTime(seconds(2026, 9, 14, 9, 5), now);
  check('today: hour:minute', today === '09:05', today);
  check('yesterday: the word Hôm qua', shortTime(seconds(2026, 9, 13, 23, 59), now) === 'Hôm qua');
  check(
    'older: day/month, with the year when it differs',
    shortTime(seconds(2026, 8, 30, 8, 0), now) === '30/09' &&
      shortTime(seconds(2025, 11, 31, 8, 0), now) === '31/12/2025',
  );
  check(
    'never messaged: nothing shown',
    shortTime(0, now) === '' && shortTime(undefined, now) === '',
  );
  check(
    'assistant card: the small time sits with the Auto switch at the bottom right, Assistants tab only',
    /\(isAgent \? rowCorner\(member, isCore\) : ''\)/.test(src) &&
      /return `<div class="ws-item-end">\$\{timeHtml\(member\.last_chat_at\)\}/.test(src) &&
      !/<\/strong>[^\n]*timeHtml/.test(src) &&
      /var isAgent = view\.loai === 'agent';/.test(src),
  );
  check(
    'a finished chat turn updates the card time at once',
    /function turnEnded\(sessionId\) \{[\s\S]{0,400}partner\.last_chat_at = Date\.now\(\) \/ 1000/.test(
      src,
    ),
  );
  check(
    'CSS: the name flexes; the time is small 12px and does not grow on narrow screens',
    /\.ws-item-top \{ display: flex;/.test(css) &&
      /\.ws-item-top > strong \{ flex: 1 1 auto; min-width: 0; \}/.test(css) &&
      /\.ws-item-time \{ flex: none; font-size: 12px;/.test(css) &&
      !/\.ws-item-time \{ font-size: 14px; \}/.test(css),
  );
}

// ---------- right column hidden by default, choice remembered ----------

const rightColumnCode = sourceBetween('\tfunction isWide() {', '\tvar COLUMNS = {');

// Load the right column helpers for a screen that is `narrow` or not, with `saved` in storage.
function rightColumn(narrow, saved) {
  const classes = new Set();
  const storage = saved == null ? {} : { naota_ws_right: saved };
  const page = {
    classList: {
      contains: (name) => classes.has(name),
      toggle: (name, on) => (on ? classes.add(name) : classes.delete(name)),
    },
  };
  const sandbox = runSlice(
    rightColumnCode,
    {
      view: { el: { querySelector: () => page } },
      window: { matchMedia: () => ({ matches: narrow }) },
      localStorage: {
        getItem: (key) => (key in storage ? storage[key] : null),
        setItem: (key, value) => {
          storage[key] = value;
        },
      },
    },
    'globalThis.api = { manRong: isWide, nhoPhaiHien: rightRemembered, phaiDangHien: rightVisible, datPhai: setRight };',
  );
  return { api: sandbox.api, classes, storage };
}

function checkRightColumn() {
  let column = rightColumn(false, null);
  // What render() does: on a wide screen with no remembered "show", add right-open, which there
  // means "hidden".
  if (column.api.manRong() && !column.api.nhoPhaiHien()) column.classes.add('right-open');
  check(
    'wide screen, first visit: the right column is HIDDEN',
    !column.api.phaiDangHien() && column.classes.has('right-open'),
  );
  column.api.datPhai(true);
  check(
    'pressing the button shows it and remembers',
    column.api.phaiDangHien() && column.storage.naota_ws_right === '1',
  );
  column.api.datPhai(false);
  check(
    'pressing again hides it and remembers',
    !column.api.phaiDangHien() && column.storage.naota_ws_right === '0',
  );

  column = rightColumn(false, '1');
  check('remembered as shown: the page opens with it shown', column.api.nhoPhaiHien() === true);
  column.api.datPhai(true, true);
  check(
    'a temporary show (Settings opened to confirm an assistant) does not overwrite the choice',
    column.storage.naota_ws_right === '1',
  );

  column = rightColumn(true, null);
  column.api.datPhai(true);
  check(
    'narrow screen: the right column is a drawer, showing opens it, nothing remembered',
    column.classes.has('right-open') && !('naota_ws_right' in column.storage),
  );
  check(
    'render: a wide screen adds right-open by default when nothing says show',
    /if \(isWide\(\) && !rightRemembered\(\)\) pageEl\.classList\.add\('right-open'\);/.test(src),
  );
}

// ---------- dragging the edge ----------

const resizeCode = sourceBetween('\tvar COLUMNS = {', '\tfunction foldRight() {');

function checkEdgeDrag() {
  const cssVars = {};
  const storage = {};
  const handlers = {};
  const dragHandle = {
    dataset: { resize: 'left' },
    addEventListener: (event, fn) => {
      handlers[event] = fn;
    },
    setPointerCapture() {},
  };
  const leftColumn = {
    w: 300,
    getBoundingClientRect() {
      return { width: this.w };
    },
  };
  const page = {
    clientWidth: 1200,
    style: {
      setProperty: (name, value) => {
        cssVars[name] = value;
        leftColumn.w = parseInt(value, 10);
      },
      removeProperty: (name) => {
        delete cssVars[name];
      },
    },
    classList: {
      _c: {},
      add() {},
      remove() {},
      toggle(name, on) {
        this._c[name] = !!on;
      },
    },
    querySelectorAll: () => [dragHandle],
    querySelector: () => leftColumn,
  };
  const { api } = runSlice(
    resizeCode,
    {
      view: { el: null },
      document: { getElementById: () => null },
      isDrawerWidth: () => false,
      escapeHtml: String,
      localStorage: {
        getItem: (key) => storage[key] || null,
        setItem: (key, value) => {
          storage[key] = value;
        },
        removeItem: (key) => {
          delete storage[key];
        },
      },
    },
    'globalThis.api = { chanBeRong: clampWidth, apBeRong: restoreWidths, noiKeoBien: wireResizers };',
  );
  api.noiKeoBien(page);

  const drag = (fromX, toX) => {
    handlers.pointerdown({ button: 0, clientX: fromX, preventDefault() {}, pointerId: 1 });
    handlers.pointermove({ clientX: toX });
    handlers.pointerup({});
  };
  const leftWidth = () => cssVars['--ws-left-w'];

  drag(300, 380);
  check(
    'dragging the left edge 80px right: the column is 380px and remembered',
    leftWidth() === '380px' && storage.naota_ws_left_w === '380',
    JSON.stringify([cssVars, storage]),
  );
  drag(380, 10);
  check(
    'dragged too narrow: it folds to the 72px avatar strip and the page gets ws-mini',
    leftWidth() === '72px' && page.classList._c['ws-mini'] === true,
    leftWidth(),
  );
  drag(72, 190);
  check(
    'dragged past the threshold: the full list, at least 220px, ws-mini removed',
    leftWidth() === '220px' && page.classList._c['ws-mini'] === false,
    leftWidth(),
  );
  check(
    'never wider than 45% of the page',
    api.chanBeRong('left', 2000, page) === 540 && api.chanBeRong('right', 2000, page) === 600,
  );
  handlers.keydown({ key: 'ArrowRight', preventDefault() {} });
  check('keyboard: the right arrow widens by 16px', leftWidth() === '236px', leftWidth());
  handlers.dblclick();
  check(
    'double click: back to the default width, the stored number forgotten',
    !('--ws-left-w' in cssVars) && !storage.naota_ws_left_w,
  );
  storage.naota_ws_right_w = '900';
  api.apBeRong(page);
  check(
    'opening the page reapplies the stored width, still capped',
    cssVars['--ws-right-w'] === '600px',
    cssVars['--ws-right-w'],
  );
}

function checkLayoutRules() {
  check(
    'CSS: the left column is wider by default and follows the drag variable; handles only on wide screens',
    /\.wspage > \.ws-left \{ width: var\(--ws-left-w, clamp\(240px, 24vw, 320px\)\);/.test(css) &&
      /\.wspage > \.ws-right \{ width: var\(--ws-right-w, 350px\);/.test(css) &&
      /\.ws-resize \{ display: none; \}/.test(css) &&
      /cursor: col-resize; touch-action: none;/.test(css),
  );
  // The owner took back the 120ch widening (answers reached the outline bar); the assistant page
  // uses the main chat's measure, now 100ch (see test_answer_width.js).
  check(
    'CSS: no 120ch widening on the assistant page any more (same measure as the main chat)',
    !/\.wspage\.right-open \.ws-slot \.msg-naota \.bubble \{ max-width: min\(120ch/.test(css),
  );
  // Found in the pre-release review.
  check(
    'a screen size change resets right-open by its new meaning (narrow closes the drawer, wide follows the choice)',
    /function followWidth\(\)[\s\S]{0,600}pageEl\.classList\.toggle\('right-open', isWide\(\) \? !rightRemembered\(\) : false\)/.test(
      src,
    ) && /query\.addEventListener\('change', onChange\)/.test(src),
  );
  check(
    'saving settings does not fold the right column when the owner chose to show it',
    /function foldRight\(\) \{[\s\S]{0,200}if \(isWide\(\) && rightRemembered\(\)\) return;/.test(
      src,
    ),
  );
  check(
    'leaving the Jobs tab tears that tab down',
    /if \(view\.tabPhai === 'viec'\) mountJobs\(selectedItem\(\)\);[\s\S]{0,300}else if \(jobsPanel\) \{\s*jobsPanel\.destroy\(\);\s*jobsPanel = null;\s*\}/.test(
      src,
    ),
  );

  const widePage = {
    clientWidth: 1200,
    querySelector: () => ({ getBoundingClientRect: () => ({ width: 500 }) }),
  };
  const { chan: capWidth } = runSlice(
    resizeCode,
    { getComputedStyle: () => ({ display: 'block', position: 'relative' }) },
    'globalThis.chan = clampWidth;',
  );
  const capped = capWidth('left', 900, widePage);
  check(
    'dragging both columns: the middle chat always keeps at least 360px',
    capped === 340,
    capped,
  );

  check(
    'narrow laptops 1061-1240px: the right column keeps its old default width',
    /@media \(min-width: 1061px\) and \(max-width: 1240px\) \{\s*\.wspage > \.ws-right \{ width: var\(--ws-right-w, 272px\); \}/.test(
      css,
    ),
  );
  check(
    'the drag handle is a labelled, focusable separator',
    /role="separator" ` \+\s*`aria-orientation="vertical" tabindex="0"/.test(src),
  );
  const keys = [
    'ws.yesterday',
    'ws.last_chat',
    'ws.resize_list',
    'ws.resize_panel',
    'ws.resize_hint',
  ];
  check(
    'i18n complete in vi/en',
    keys.every((key) => vi[key] && en[key]),
  );
}

checkLastMessageTime();
checkRightColumn();
checkEdgeDrag();
checkLayoutRules();

console.log();
if (failureCount) {
  console.log(`ĐỎ ${failureCount} mục`);
  process.exit(1);
}
console.log('XANH');
