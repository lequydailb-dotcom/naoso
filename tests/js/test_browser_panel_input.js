/* Browser page input and layout helpers (dashboard/browser-panel.js), and its wiring into the dashboard.

       node tests/js/test_browser_panel_input.js

   The page types through a hidden text box: every change of that box is turned into "erase n, insert text", so
   Vietnamese input methods and phone keyboards (which rewrite a word as you type) reach the page as typed. The
   picture is scaled to fit and pinch zoomed on a phone; a tap must land on the same spot of the page. */
const fs = require('fs');
const path = require('path');

const D = (f) => fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', f), 'utf8');
const R = (f) => fs.readFileSync(path.join(__dirname, '..', '..', f), 'utf8');
const VI = JSON.parse(D('i18n/vi.json'));
const EN = JSON.parse(D('i18n/en.json'));
const B = require('../../dashboard/browser-panel.js');

const fails = [];
function check(name, cond) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
}
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const S = B.SENT;

// ---- typing
check('plain typing inserts', eq(B.diffInput(S, S + 'a'), { back: 0, text: 'a' }));
check('backspace erases one', eq(B.diffInput(S + 'ab', S + 'a'), { back: 1, text: '' }));
check(
  "Telex rewrite: 'ow' becomes 'ơ'",
  eq(B.diffInput(S + 'Quý o', S + 'Quý ơ'), { back: 1, text: 'ơ' }),
);
check(
  'tone mark on an earlier letter',
  eq(B.diffInput(S + 'Quy', S + 'Quý'), { back: 1, text: 'ý' }),
);
check(
  'a phone keyboard replacing a whole word',
  eq(B.diffInput(S + 'xin chao', S + 'xin chào '), { back: 2, text: 'ào ' }),
);
check(
  'an emoji is erased with one backspace',
  eq(B.diffInput(S + 'a😀', S + 'a'), { back: 1, text: '' }),
);
check(
  'a half-typed emoji is never split',
  eq(B.diffInput(S + '😀', S + '😁'), { back: 1, text: '😁' }),
);
check('the sentinel never reaches the page', B.diffInput('', S + 'x' + S).text === 'x');
check(
  'erasing into the sentinel sends a real backspace',
  eq(B.diffInput(S, ''), { back: 1, text: '' }),
);

// ---- keys
const k = (o) =>
  Object.assign(
    { key: '', code: '', altKey: false, ctrlKey: false, metaKey: false, shiftKey: false },
    o,
  );
check('Enter goes as a key', B.keyFor(k({ key: 'Enter', code: 'Enter' })).key_code === 13);
check('a letter is text, not a key', B.keyFor(k({ key: 'a' })) === null);
check('Ctrl+A selects all', eq(B.keyFor(k({ key: 'a', ctrlKey: true })).commands, ['selectAll']));
check(
  'Cmd+Shift+Z redoes',
  eq(B.keyFor(k({ key: 'z', metaKey: true, shiftKey: true })).commands, ['redo']),
);
check(
  'Ctrl+C carries no command (copy goes through the menu)',
  eq(B.keyFor(k({ key: 'c', ctrlKey: true })).commands, []),
);
check('AltGr letters stay text', B.keyFor(k({ key: '@', ctrlKey: true, altKey: true })) === null);
check(
  'modifier bits match CDP',
  B.modsOf(k({ altKey: true, ctrlKey: true, metaKey: true, shiftKey: true })) === 15,
);

// ---- picture placement
const f = B.fitRect(400, 800, 1280, 2000);
check(
  'a desktop page on a phone is scaled down to the width',
  Math.abs(f.s - 400 / 1280) < 1e-9 && f.x === 0 && f.y === 0,
);
const g = B.fitRect(1600, 900, 412, 800);
check(
  'a phone page on a computer is centred, never enlarged',
  g.s === 1 && g.x === (1600 - 412) / 2,
);
const base = { w: 400, h: 625, y: 0 };
const c = B.clampView(400, 700, base, 2, 100, -5000);
check(
  'zoomed picture keeps covering the frame',
  c.left === 0 && c.top === 700 - 1250 && c.w === 800,
);
const c1 = B.clampView(400, 700, base, 1, -50, -50);
check('at zoom 1 nothing pans', c1.left === 0 && c1.top === 0);
const rect = { left: 10, top: 64, width: 412, height: 775 };
check(
  'a tap maps to the page',
  eq(B.toPage(10 + 206, 64 + 387.5, rect, 1280, 2408), { x: 640, y: 1204 }),
);
check('a tap outside the picture is ignored', B.toPage(5, 70, rect, 1280, 2408) === null);

// ---- frames
const head = Buffer.from(JSON.stringify({ seq: 4, tab: 't1', w: 800 }));
const buf = Buffer.concat([
  Buffer.from([0, 0, 0, head.length]),
  head,
  Buffer.from([0xff, 0xd8, 1, 2]),
]);
const ab = buf.buffer.slice(buf.byteOffset, buf.byteOffset + buf.length);
const fr = B.parseFrame(ab);
check(
  'frame header and JPEG come apart',
  fr && fr.head.seq === 4 && fr.jpeg.length === 4 && fr.jpeg[0] === 0xff,
);
check(
  'a broken frame is dropped',
  B.parseFrame(new ArrayBuffer(3)) === null &&
    B.parseFrame(new Uint8Array([0, 0, 1, 0, 1]).buffer) === null,
);

// ---- address display
check('https and a bare slash are hidden', B.displayUrl('https://shopee.vn/') === 'shopee.vn');
check('http stays visible', B.displayUrl('http://127.0.0.1:8791/') === 'http://127.0.0.1:8791/');
check(
  'blank shows nothing',
  B.displayUrl('about:blank') === '' && B.hostOf('https://a.vn:8080/x') === 'a.vn',
);

// ---- start page: an address box in the middle of a blank tab
const nv = (o) => Object.assign({ tab: 't1', url: 'about:blank', own: true }, o);
const H = (o) =>
  B.showsHome(Object.assign({ state: 'live', active: 't1', nav: nv(), going: false }, o));
check('a blank tab shows the start page', H({}) && H({ nav: nv({ url: '' }) }));
check('it stays up while the blank page itself loads', H({ nav: nv({ loading: true }) }));
check('a page with an address hides it', !H({ nav: nv({ url: 'https://shopee.vn/' }) }));
check('an address sent from this tab hides it until an answer', !H({ going: true }));
check(
  'not before the browser is up, nor over a crashed tab',
  !H({ state: 'connecting' }) &&
    !H({ state: 'off' }) &&
    !H({ active: '' }) &&
    !H({ nav: nv({ crashed: true }) }),
);
check(
  'a blank window a page opened is never covered (it may hold a receipt the page wrote)',
  !H({ nav: nv({ own: false }) }),
);
const A = B.homeAnswer;
check(
  'a page answering spends the typed text',
  A(false, { url: 'https://a.vn/' }, false) === 'page' &&
    A(true, { url: 'https://a.vn/', loading: true }, true) === 'page',
);
check(
  'a blank load is on its way, and one that ends blank (a download) brings the start page back',
  A(false, { url: 'about:blank', loading: true }, false) === 'loading' &&
    A(true, { url: 'about:blank' }, false) === 'back',
);
check(
  'before the load begins, the start page stays hidden',
  A(false, { url: 'about:blank' }, false) === 'wait',
);
check(
  'a tab shown again blank and idle gets its start page back',
  A(false, { url: 'about:blank' }, true) === 'back',
);
const bp = D('browser-panel.js');
check(
  'its box is a real input that submits on Go',
  /class="bw-home"[\s\S]*?<form[\s\S]*?enterkeyhint="go"[\s\S]*?type="submit"/.test(bp) &&
    /listen\(ui\.startPage, 'submit'/.test(bp),
);
check(
  'a finger or wheel on it never reaches the page',
  /TOUCH_IGNORED =\s*'[^']*\.bw-scrim, \.bw-home';/.test(bp) &&
    /e\.target\.closest\(TOUCH_IGNORED\)\) return;/.test(bp) &&
    /e\.target\.closest\('\.bw-home'\)\) return;/.test(bp),
);
check(
  'both boxes send through go(), which hides the start page for that tab only',
  (bp.match(/!navigateTo\(typed\)/g) || []).length === 2 &&
    /ui\.pendingNav\[ui\.activeTab\] = \{ saw: false \};/.test(bp),
);
check(
  "each tab keeps its own typed text: another tab's address never carries over",
  /ui\.startInput\.value = ui\.startText\[ui\.activeTab\] \|\| '';/.test(bp) &&
    /if \(owner && owner !== PENDING_NEW_TAB\) ui\.startText\[owner\] = ui\.startInput\.value/.test(
      bp,
    ) &&
    /function forgetClosedTabs\(\)/.test(bp),
);
check(
  'taking the box selects its text, so typing replaces it',
  /ui\.startInput\.select\(\);/.test(bp),
);
check(
  'a refused address brings it back, an error after the load began does not',
  /if \(pending && !pending\.saw\) \{\s*delete ui\.pendingNav\[ui\.activeTab\];\s*renderOverlay\(\);\s*\}/.test(
    bp,
  ),
);
check(
  "the key button types into the start page's box while it shows",
  /if \(!ui\.startPage\.hidden\) \{\s*focusStartBox\(\);\s*return;\s*\}/.test(bp),
);
check(
  "until the active tab's nav comes, the start page stays as it is",
  /\(ui\.nav \|\| \{\}\)\.tab !== ui\.activeTab\) return;/.test(bp),
);
const NT = B.isNewTab;
check(
  'a nav is a New tab arriving only while one is awaited, for an own tab that was not there before',
  NT(1, { a: 1 }, { tab: 'b', own: true }) &&
    !NT(0, { a: 1 }, { tab: 'b', own: true }) &&
    !NT(1, { a: 1 }, { tab: 'a', own: true }) &&
    !NT(1, { a: 1 }, { tab: 'p', own: false }),
);
check(
  'New tab empties the box and keeps the keys there; they go to the last new tab, never one in between',
  /ui\.newTabsAwaited\+\+;\s*ui\.startOwner = PENDING_NEW_TAB;\s*ui\.startInput\.value = '';\s*ui\.startGoQueued = false;\s*focusStartBox\(\);/.test(
    bp,
  ) &&
    /ui\.newTabsAwaited -= 1;\s*if \(ui\.newTabsAwaited === 0\) adoptNewTab\(nav\.tab\);/.test(
      bp,
    ) &&
    /ui\.startOwner = tabId;\s*ui\.startText\[tabId\] = ui\.startInput\.value;/.test(bp) &&
    /ui\.startOwner !== ui\.activeTab && ui\.startOwner !== PENDING_NEW_TAB\)/.test(bp),
);
check(
  'a refused New tab gives the text to a new tab that did come, or back to the shown tab',
  /if \(ui\.lastNewTab && ui\.lastNewTab === ui\.activeTab\) adoptNewTab\(ui\.lastNewTab\);\s*else abandonNewTab\(\);/.test(
    bp,
  ),
);
check(
  'a new connection while New tab was on its way: the new tab, if it came, keeps the typing and the Go',
  /const arrived = active && active\.own && !ui\.tabsBeforeNew\[ui\.activeTab\];\s*if \(ui\.newTabsAwaited && arrived\) \{\s*ui\.newTabsAwaited = 0;\s*adoptNewTab\(ui\.activeTab\);\s*\} else \{\s*abandonNewTab\(\);\s*\}/.test(
    bp,
  ),
);
check(
  'the server does not re-show its own new tab when it attaches late',
  /opened_by_page = not self\._waking_now and not tab\.own\n\s+if target_id == self\._active:\n\s+await self\._begin_stream\(tab\)\n\s+elif opened_by_page:/.test(
    R('server/browser_panel.py'),
  ),
);
check(
  'Go before the new tab is here waits for it, never opens in the old tab',
  /if \(ui\.startOwner === PENDING_NEW_TAB\) \{\s*ui\.startGoQueued = !!typed;\s*return;\s*\}/.test(
    bp,
  ) && /setTimeout\(submitStartBox, 0\)/.test(bp),
);
check(
  'a box already being typed in keeps its caret and text',
  /if \(document\.activeElement === ui\.startInput\) return true;/.test(bp),
);
const sv = R('server/browser_panel.py');
check(
  'the server marks the tabs Naota opened, in the tab list and in every nav',
  /names = \('id', 'title', 'url', 'loading', 'crashed', 'sleeping', 'own'\)/.test(sv) &&
    /message\['own'\] = tab\.own/.test(sv) &&
    /tab\.own = True/.test(sv) &&
    /live\.own = True/.test(sv) &&
    /ours = bool\(self\._opening_now or self\._waking_now\) and not info\.get\('openerId'\)/.test(
      sv,
    ) &&
    /own=ours,/.test(sv),
);
check(
  'a blank tab is called New tab, not about:blank',
  /if \(tab\.title && tab\.title !== 'about:blank'\) return tab\.title;\s*return hostOf\(tab\.url\) \|\| tr\('brw\.new_tab'\);/.test(
    bp,
  ),
);
check(
  'a hidden part stays hidden whatever display it sets (the key on a blank tab)',
  /\.brw \[hidden\] \{ display: none !important; \}/.test(D('browser-panel.css')),
);
check(
  'its text is 17px, so a phone does not zoom in',
  /\.bw-home-box input \{[^}]*font-size: 17px/.test(D('browser-panel.css')),
);

// ---- wiring
const cs = D('console.js');
check(
  'the page has no page header: its height goes to the web page',
  /\bview\.classList\.toggle\(['"]cview-brw['"], key === ['"]browser['"]\)/.test(cs) &&
    /\.cview\.cview-brw \.cview-head \{ display: none; \}/.test(D('console.css')),
);
check(
  'the page sits under Capabilities, after Coding',
  /['"]terminal['"],\s*['"]coding['"],\s*['"]browser['"]/.test(cs),
);
check(
  'every page list knows it',
  /'coding',\s*'browser'/.test(D('ui-actions.js')) &&
    /"coding", "browser"/.test(R('server/ui_targets.py')),
);
check(
  'index.html lazy-loads the script and its CSS',
  /"browser": \[\s*"\/static\/browser-panel\.css\?v=\d+",\s*"\/static\/browser-panel\.js\?v=\d+"\s*\]/.test(
    D('index.html'),
  ),
);
check('leaving the page closes the connection', /NaotaBrowser\.leave\(\)/.test(cs));
check(
  'classes do not collide with the brain picker',
  !/class="bp-|\.bp-/.test(D('browser-panel.js') + D('browser-panel.css')),
);
const lvs = D('login-vault.js');
check(
  'Cookies page hands a sign-in over',
  /OPEN_KEY = 'naota\.browser\.open'/.test(lvs) &&
    /HANDOFF_KEY = 'naota\.browser\.open'/.test(D('browser-panel.js')) &&
    /openInBrowser\(reloginUrl\(login\), login\.id, true\)/.test(lvs),
);
global.window = { t: (k) => VI[k] || k, ic: () => '' };
const LV = require('../../dashboard/login-vault.js');
check(
  'relogin opens the test page, else the first site',
  LV.reloginUrl({ test_url: 'https://a.vn/x', domains: ['b.vn'] }) === 'https://a.vn/x' &&
    LV.reloginUrl({ domains: ['.shopee.vn'] }) === 'https://shopee.vn/' &&
    LV.reloginUrl({}) === '',
);
check(
  'the add form offers the Browser first',
  LV.pasteFormHtml(true).indexOf('data-f="browser"') <
    LV.pasteFormHtml(true).indexOf('data-f="text"') &&
    !LV.pasteFormHtml(false).includes('data-f="browser"'),
);

// ---- page state
const freshBody =
  (D('browser-panel.js').match(/function newPageState\(host\) \{\s*return \{([\s\S]*?)\n\t\t\};/) ||
    [])[1] || '';
const stateKeys =
  freshBody
    .replace(/\/\/.*$/gm, '')
    .replace(/\{[^{}]*\}/g, '{}')
    .match(/\b\w+(?=:)/g) || [];
check(
  'the page state names every field once (the picture offset is not the page-was-left flag)',
  stateKeys.length > 30 &&
    new Set(stateKeys).size === stateKeys.length &&
    stateKeys.includes('disposed') &&
    stateKeys.includes('panX'),
);

// ---- strings
const keys = Object.keys(VI).filter((x) => x.startsWith('brw.') || x.startsWith('page.browser.'));
check('every brw key exists in English', keys.length > 80 && keys.every((x) => EN[x]));
check(
  'and every English one in Vietnamese',
  Object.keys(EN)
    .filter((x) => x.startsWith('brw.'))
    .every((x) => VI[x]),
);
check(
  'no long dashes',
  keys.every((x) => !/[–—]/.test(VI[x] + EN[x])),
);
check(
  'the Vietnamese text says bạn, not anh',
  keys.every((x) => !/\banh\b/i.test(VI[x])),
);
check(
  'no Vietnamese in the running code',
  !/[ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệịỉĩọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ]/i.test(
    D('browser-panel.js')
      .split('\n')
      .filter((l) => !/^\s*(\/\/|\*|\/\*)/.test(l))
      .map((l) => l.replace(/\/\/.*$/, ''))
      .join('\n'),
  ),
);

if (fails.length) {
  console.log('\nFAIL - test_browser_panel_input: ' + fails.length);
  process.exit(1);
}
console.log('\nOK - test_browser_panel_input');
