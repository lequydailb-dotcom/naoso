// Owner request: once a column is dragged below a certain width it should tuck itself away. This
// applies to every page with columns (graph, chat, partners, team); on the team page the list
// shrinks to a strip of team pictures with a hover card, the same as the partners list.
//
//     node tests/js/test_col_fold_0196.js
'use strict';
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(REPO, 'dashboard', name), 'utf8');
const ColResize = require(path.join(REPO, 'dashboard', 'col-resize.js'));
const CONSOLE_CSS = readDashboard('console.css');
const CONSOLE_JS = readDashboard('console.js');
const WORKSPACE_JS = readDashboard('workspace.js');
const TEAMS_JS = readDashboard('teams.js');
const COL_RESIZE_JS = readDashboard('col-resize.js');
const DICT_VI = JSON.parse(readDashboard('i18n/vi.json'));
const DICT_EN = JSON.parse(readDashboard('i18n/en.json'));

let failures = 0;
function check(label, passed, detail) {
  const suffix = passed || !detail ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failures++;
}

function installFakeStorage() {
  const saved = {};
  global.localStorage = {
    getItem: (key) => (key in saved ? saved[key] : null),
    setItem: (key, value) => {
      saved[key] = String(value);
    },
    removeItem: (key) => {
      delete saved[key];
    },
  };
  return saved;
}

// Attach col-resize to a pretend 300px column and return what is needed to drive and inspect it.
// `options` is merged over the defaults (min 220, max 560, right edge).
function mountColumn(options) {
  const store = installFakeStorage();
  const handlers = {};
  const handle = {
    className: '',
    attrs: {},
    parentNode: null,
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    addEventListener(eventName, handler) {
      handlers[eventName] = handler;
    },
    setPointerCapture() {},
  };
  global.document = {
    createElement: () => handle,
    body: { classList: { add() {}, remove() {} } },
  };
  const classes = new Set();
  const column = {
    w: 300,
    querySelector: () => null,
    appendChild(child) {
      child.parentNode = this;
    },
    getBoundingClientRect() {
      return { width: this.w };
    },
    classList: {
      toggle(name, on) {
        if (on) classes.add(name);
        else classes.delete(name);
      },
      remove(name) {
        classes.delete(name);
      },
    },
  };
  const cssVars = {};
  const host = {
    style: {
      setProperty: (name, value) => {
        cssVars[name] = value;
        column.w = parseInt(value, 10);
      },
      removeProperty: (name) => {
        delete cssVars[name];
      },
    },
  };
  const settings = {
    host,
    varName: '--x-w',
    key: 'x_w',
    min: 220,
    max: 560,
    edge: 'right',
    ...options,
  };
  ColResize.attach(column, settings);
  return {
    store,
    cssVars,
    classes,
    settings,
    release: () => handlers.pointerup({}),
    drag(fromX, toX) {
      handlers.pointerdown({ button: 0, clientX: fromX, preventDefault() {}, pointerId: 1 });
      handlers.pointermove({ clientX: toX });
    },
  };
}

check(
  'FOLD_AT puts the fold point 60px below the minimum, like the partners list (220 -> 160)',
  ColResize.FOLD_AT(220) === 160,
);

// ---- collapse mode ----
let foldCount = 0;
const collapseOptions = () => ({ collapse: { below: 160, run: () => foldCount++ } });
let column = mountColumn(collapseOptions());
column.drag(500, 300); // width becomes 300 - 200 = 100, under 160
check(
  'dragging under the fold point dims the column with col-resize-folding',
  column.classes.has('col-resize-folding'),
);
column.release();
check('releasing there runs the page collapse once', foldCount === 1);
check(
  'and the width from before the drag is kept for reopening',
  column.cssVars['--x-w'] === '300px' && column.store.x_w === '300',
  JSON.stringify([column.cssVars, column.store]),
);
check('the dimming is removed on release', !column.classes.has('col-resize-folding'));
column = mountColumn(collapseOptions());
column.drag(500, 440);
column.release();
check(
  'a drag that stays wide enough just resizes',
  foldCount === 1 && column.cssVars['--x-w'] === '240px',
  JSON.stringify(column.cssVars),
);

// ---- snap mode ----
const snapEvents = [];
column = mountColumn({ snap: { below: 160, to: 72, onSnap: (on) => snapEvents.push(on) } });
const lastSnap = () => snapEvents[snapEvents.length - 1];
column.drag(500, 300);
check(
  'snap: going under the point gives the 72px strip and notifies the page',
  column.cssVars['--x-w'] === '72px' && lastSnap() === true,
);
column.release();
check('snap: the strip width is saved', column.store.x_w === '72');
column.drag(100, 400);
check(
  'snap: dragging outwards brings the full list back',
  column.cssVars['--x-w'] === '372px' && lastSnap() === false,
  JSON.stringify(column.cssVars),
);
check(
  'fit() snaps under the point and clamps above it',
  ColResize.fit(column.settings, 100) === 72 &&
    ColResize.fit(column.settings, 180) === 220 &&
    ColResize.fit(column.settings, 900) === 560,
);

// ---- the shared hover card ----
const cardHtml = ColResize.miniTip.html({
  ava: '<i></i>',
  name: 'A <b>',
  time: '10:00',
  sub: 'Last line',
  stText: 'Cần bạn',
  st: 'need',
});
check(
  'hover card: escaped name, time, last line and state with its colour key',
  cardHtml.includes('<strong>A &lt;b&gt;</strong>') &&
    cardHtml.includes('ws-mini-tip-time">10:00') &&
    cardHtml.includes('Last line') &&
    cardHtml.includes('data-st="need">Cần bạn'),
);
check(
  'there is one card for the whole app, now living in col-resize.js',
  COL_RESIZE_JS.includes("el.id = 'wsMiniTip'") &&
    !WORKSPACE_JS.includes('the.id = "wsMiniTip"') &&
    WORKSPACE_JS.includes('window.NaotaColResize.miniTip.show(btn,'),
);

// ---- every page wires it ----
check(
  'graph page: both columns fold through their own buttons',
  COL_RESIZE_JS.includes("collapse: { below: FOLD_AT(200), run: press('#vtCollapse') }") &&
    COL_RESIZE_JS.includes("collapse: { below: FOLD_AT(280), run: press('#chatColThu') }"),
);
check(
  'chat page: the conversation column folds the same way as its collapse button',
  CONSOLE_JS.includes(
    'collapse: { below: window.NaotaColResize.FOLD_AT(220), run: () => datSideThu(true) }',
  ),
);
check(
  'partners page: the right panel hides when released narrow, its width kept',
  /if \(side === 'right' && rawWidth && rawWidth < FOLD_RIGHT_AT\) \{[\s\S]{0,400}storeWidth\(side, clampWidth\(side, startWidth, pageEl\), pageEl\);[\s\S]{0,80}setRight\(false\);/.test(
    WORKSPACE_JS,
  ),
);
const teamListSnaps =
  /snap: \{\s*below: COL_RESIZE\.FOLD_AT\(220\),\s*to: LIST_COMPACT_WIDTH,/.test(TEAMS_JS);
const teamSideCollapses =
  /collapse: \{\s*below: COL_RESIZE\.FOLD_AT\(300\),\s*run: function \(\) \{\s*hideSidePanel\(\);\s*\},\s*\}/.test(
    TEAMS_JS,
  );
check(
  'team page: the list snaps to a 72px picture strip (tm-mini), the side panel folds via hideSidePanel',
  teamListSnaps &&
    TEAMS_JS.includes("pageEl.classList.toggle('tm-mini', !!isOn)") &&
    teamSideCollapses &&
    TEAMS_JS.includes('var LIST_COMPACT_WIDTH = 72;'),
);
check(
  'team page: the side handle is attached again after each side redraw',
  /wireSideResize\(sidePanel\);/.test(TEAMS_JS),
);
check(
  'team page: hovering a picture in the strip shows the shared card',
  TEAMS_JS.includes('COL_RESIZE.miniTip.show(rowEl, {'),
);
check(
  'team CSS: widths come from the handles, the strip hides names and menus, handles only when wide',
  CONSOLE_CSS.includes(
    'grid-template-columns: var(--tm-list-w, 280px) minmax(0, 1fr) var(--tm-side-w, 360px)',
  ) &&
    /\.tm-page\.tm-mini \.tm-team-main/.test(CONSOLE_CSS) &&
    /\.tm-list > \.col-resize, \.tm-side > \.col-resize \{ display: block;/.test(CONSOLE_CSS) &&
    CONSOLE_CSS.includes('.col-resize-folding { opacity: .45;'),
);
for (const key of ['teams.resize_list', 'teams.resize_side']) {
  check('i18n ' + key, !!DICT_VI[key] && !!DICT_EN[key]);
}
for (const name of ['col-resize.js', 'teams.js', 'workspace.js']) {
  check(name + ' has no long dash', !/[\u2013\u2014]/.test(readDashboard(name)));
}

process.exit(failures ? 1 : 0);
