/* The "Folders" tab in the chat page's left column must BORROW the existing Vault tree, not
   build a second tree of its own.

       node tests/js/test_tab_thu_muc.js

   History: the first version of this feature shipped its own tree module (dashboard/file-tree.js).
   Feedback came right away: why not reuse the tree Naota already has instead of rebuilding a more
   complicated one that also had bugs?

   Fair point. The main screen already has a Vault tree in its left column, with search by name
   and by content, new file, new folder, refresh and highlight of the open file. A second copy
   means redoing all of that and watching the two drift apart, and since nobody really used the
   copy its bugs just sat there.

   So the Folders tab now borrows THAT node, the same way the chat page borrows #chatArea. There
   is only ONE node, which makes two rules critical:
     - switching back to the Conversations tab must return it, or the main screen loses its
       Vault panel for good;
     - leaving the chat page must return it as well.
   Forget either one and the panel vanishes and the app looks broken. This file guards both. */
const fs = require('fs');
const path = require('path');
const vm = require('node:vm');

const REPO = path.join(__dirname, '..', '..');
const DASHBOARD = path.join(REPO, 'dashboard');

const sourceCache = {};
function source(fileName) {
  if (!(fileName in sourceCache)) {
    sourceCache[fileName] = fs.readFileSync(path.join(DASHBOARD, fileName), 'utf8');
  }
  return sourceCache[fileName];
}

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// A rule is a small predicate over one dashboard file. Strings are plain substring lookups,
// regexes are tested as written. A table row passes only when every rule in it holds.
function has(fileName, pattern) {
  return () =>
    typeof pattern === 'string'
      ? source(fileName).indexOf(pattern) !== -1
      : pattern.test(source(fileName));
}
function lacks(fileName, pattern) {
  const found = has(fileName, pattern);
  return () => !found();
}
function runTable(rows) {
  for (const [label, ...rules] of rows)
    check(
      label,
      rules.every((rule) => rule()),
    );
}

// ---- 1. The home-made tree is gone from the source -----------------------------------------

check('module cây tự dựng đã bị gỡ', !fs.existsSync(path.join(DASHBOARD, 'file-tree.js')));
runTable([
  ['trang không còn nạp module đó', lacks('index.html', 'file-tree.js')],
  ['cột trái không còn gọi module đó', lacks('sessions-ui.js', 'NaotaFileTree')],
  ['CSS của module đó cũng dọn theo', lacks('style.css', 'ftree')],
]);

// ---- 2. The Vault tree is lent out and goes back to its exact old spot ----------------------

runTable([
  [
    'có đường cho mượn panel Vault',
    has('console.js', /window\.NaotaVaultPanel\s*=\s*\{[^}]*borrow/),
  ],
  // parentNode + nextSibling pins the old position. Appending at the end instead would drop
  // the Vault panel to the bottom of the left column, not where it used to sit.
  [
    'mượn thì nhớ đúng chỗ cũ để trả',
    has(
      'console.js',
      /_vaultSlot = \{ node: (\w+), parent: \1\.parentNode, next: \1\.nextSibling \}/,
    ),
  ],
  [
    'CANARY: rời trang Trò chuyện thì trả panel Vault về',
    has('console.js', /function _returnChatNodes\(\)[\s\S]{0,700}_returnVaultPanel\(\)/),
  ],
]);

// ---- 2b. Opening a file from the Folders tab: the editor TAKES OVER the chat area ----------
// On the main screen the editor floats over the brain visual, which is empty space, so an
// overlay is fine. On the chat page the space below is a live conversation, and an overlay
// there is cramped and confusing. The ask: opening a file hides the chat, only the editor shows.

runTable([
  [
    'có chỗ đứng riêng cho trình sửa trong trang Trò chuyện',
    has('console.js', /id="chatPageEdit"/),
  ],
  [
    'mở file khi đang ở trang Trò chuyện thì trình sửa dọn sang đó',
    has('console.js', /document\.body\.classList\.contains\(['"]on-chat['"]\)\) _borrowNoteEditor\(\)/),
  ],
  [
    'CANARY: đóng trình sửa thì trả chỗ lại cho khung chat',
    has('console.js', /function closeNote\(\)[\s\S]{0,400}_returnNoteEditor\(\)/),
  ],
  // If leaving the page skips the return, the editor node is thrown away with the page, and
  // the next file opened on the main screen shows up blank. The failure surfaces far from its
  // cause, which is the hardest kind to trace.
  [
    'CANARY: rời trang Trò chuyện cũng trả trình sửa về',
    has('console.js', /function _returnChatNodes\(\)[\s\S]{0,700}_returnNoteEditor\(\)/),
  ],
  [
    'trình sửa mượn chính #noteEditor, không dựng bản thứ hai',
    has('console.js', /_borrowNoteEditor[\s\S]{0,300}getElementById\(['"]noteEditor['"]\)/),
  ],
  [
    'nhớ đúng chỗ cũ của trình sửa để trả',
    has('console.js', /_neSlot = \{ node: (\w+), parent: \1\.parentNode, next: \1\.nextSibling \}/),
  ],
  [
    'khung chat bị ẩn khi trình sửa đang chiếm chỗ',
    has('console.js', /\.chatpage-main\.edit-on > \.chatpage-slot\{ display:none/),
  ],
  // Hidden with display:none, never wiped: closing the editor must bring back the chat as it was.
  [
    'CANARY: khung chat chỉ bị ẩn chứ không bị dựng lại',
    lacks('console.js', /edit-on[\s\S]{0,200}innerHTML\s*=\s*(""|'')/),
  ],
  // The editor's maximise button (.ne-full) has to keep working. Both selectors weigh the same,
  // and the chat page CSS loads later, so without :not() it would win and kill that button.
  [
    'CANARY: không vô hiệu hoá nút phóng to trình sửa',
    has('console.js', /\.chatpage-edit > \.note-editor:not\(\.ne-full\)/),
  ],
]);

// ---- 2c. The Workspace page can borrow the editor too --------------------------------------
// Workspace shares body.on-chat with the chat page but names its editor slot #wsEdit. An older
// _borrowNoteEditor() looked up #chatPageEdit only, so on Workspace the target was null and
// clicking a .md file in the assistant chat did NOTHING: no error, no toast, just silence. The
// worst kind of bug, since it leaves no trace. The same thing came back on the Coding page
// because a hard-coded id list missed one name. The fix: drop the list and let every slot that
// accepts the editor declare `data-ne-host`. The canaries below keep the old intent (the
// default slot must serve every page that borrows the chat area) on the new mechanism, and
// make sure the hard-coded list does not return.

runTable([
  ['trang Cộng sự có chỗ đứng riêng cho trình sửa', has('workspace.js', /id="wsEdit"/)],
  [
    'CANARY: _borrowNoteEditor dò khung bằng dấu khai, không bằng danh sách id',
    has(
      'console.js',
      /function _borrowNoteEditor\((\w+)\) \{[^}]*\1 = \1 \|\| document\.querySelector\(['"]\[data-ne-host\]['"]\)/,
    ),
    lacks(
      'console.js',
      /getElementById\(['"]chatPageEdit['"]\) \|\| document\.getElementById\(['"]wsEdit['"]\)/,
    ),
  ],
  [
    'CANARY: mọi trang mượn khung chat đều khai khung trình sửa của mình',
    has('console.js', /id="chatPageEdit" data-ne-host/),
    has('workspace.js', /id="wsEdit" data-ne-host/),
    has('coding.js', /id="cdEdit" data-ne-host/),
  ],
  // On Workspace, opening a file hides the chat entirely and the editor fills the middle (the
  // owner decided this). Unlike the chat page, where both stand side by side: the Workspace
  // middle has already lost about 570px to the list column and the right column, so splitting
  // it would leave both halves too narrow.
  [
    'khung sửa của trang Cộng sự chỉ hiện khi có file mở',
    has('console.css', /\.ws-main\.edit-on > \.ws-edit \{ display: flex; \}/),
  ],
  [
    'CANARY: không vô hiệu hoá nút phóng to trình sửa ở trang Cộng sự',
    has('console.css', /\.ws-edit > \.note-editor:not\(\.ne-full\)/),
  ],
  [
    'mở file là trình sửa chiếm chỗ khung chat, ở MỌI khổ màn',
    has('console.css', /\.ws-main\.edit-on > \.ws-slot \{ display: none; \}/),
  ],
  // display:none keeps the chat node alive: the conversation, a half-typed message and the open
  // session all survive, and closing the file shows everything exactly as it was left.
  [
    'CANARY: ẩn bằng display:none chứ không gỡ node chat khỏi khung',
    has('console.css', /\.ws-main\.edit-on > \.ws-slot \{ display: none; \}/),
    has('workspace.js', /id="wsSlot"/),
  ],
  [
    'trang Trò chuyện vẫn giữ chốt tương ứng',
    has('console.js', /\.chatpage-slot \.transcript\{ flex:1 1 auto; min-height:0;/),
  ],
  // Workspace's Folders tab gave way to a Tasks tab. The tree now lives only on the main screen
  // and the chat page; Workspace no longer borrows it, but still returns it in case an older
  // session is holding on to it.
  [
    'cột phải trang Cộng sự có tab Công việc thay Thư mục',
    has('workspace.js', /data-rtab="\$\{name\}"/),
    has('workspace.js', /tab\('cai', /),
    has('workspace.js', /tab\('viec', /),
    lacks('workspace.js', /tab\('files', /),
    lacks('workspace.js', /data-rtab="files"/),
  ],
  ['trang Cộng sự không còn mượn panel Vault', lacks('workspace.js', /NaotaVaultPanel\.borrow\(/)],
  [
    'CANARY: rời tab / rời trang Cộng sự đều trả cây Vault về',
    has('workspace.js', /function returnVaultTree\(\) \{[\s\S]{0,160}NaotaVaultPanel\.giveBack\(\)/),
    has('workspace.js', /function leavePage\(\)[\s\S]{0,200}returnVaultTree\(\)/),
  ],
  [
    'CANARY: vẽ lại cột phải cũng trả cây về trước khi ghi đè',
    has('workspace.js', /function drawRight\(entry\)[\s\S]{0,600}returnVaultTree\(\)/),
  ],
]);

// ---- 3. The "Location" button on search results -------------------------------------------

runTable([
  ['kết quả tìm kiếm có nút Vị trí', has('console.js', /class="vr-loc"/)],
  // stopPropagation is required: without it the click also fires the whole row's onclick and
  // opens the note, the opposite of what someone asking "where is this file" wants.
  [
    'CANARY: bấm Vị trí không mở luôn note',
    has(
      'console.js',
      /vr-loc['"]\)\.onclick = \((\w+)\) => \{\s*\1\.stopPropagation\(\);\s*_vtRevealInTree/,
    ),
  ],
  [
    'Vị trí xổ cây bằng cơ chế sẵn có, không đẻ cơ chế thứ hai',
    has(
      'console.js',
      /_vtRevealInTree\(\w+, \w+ = false\) \{\s*const \w+ = [^;]+;\s*const (\w+) =[\s\S]{0,900}await _vtRebuildReExpand\(\1\)/,
    ),
  ],
  [
    'và tô sáng đúng file đó',
    has(
      'console.js',
      /_vtRevealInTree\(\w+, \w+ = false\) \{\s*const (\w+) =[\s\S]{0,1000}_vtMarkActive\(\1\)/,
    ),
  ],
  [
    'xổ xong thì tắt khung kết quả để thấy cây',
    has(
      'console.js',
      /_vtRevealInTree[\s\S]{0,600}(\w+) = document\.getElementById\(['"]vaultResults['"]\);\s*if \(\1\) \1\.hidden = true/,
    ),
  ],
  ['có style cho nút Vị trí', has('style.css', /\.vr-loc \{/)],
  [
    'panel Vault được gỡ bề rộng cột khi nằm trong cột chat',
    has('style.css', /\.cside-pane > \.hud-left \{[^}]*width: auto/),
  ],
]);

// ---- 4. Run the real tab switcher: borrow on Folders, give back on Conversations -----------
// The module writes innerHTML as a STRING and then querySelector()s its children out of it, so
// a tiny HTML reader is unavoidable. A mock that only stores the string makes querySelector
// return null, mount() dies straight away and nothing gets measured.

const VOID_TAGS = /^(input|img|br|hr)$/i;
const TAG_OR_TEXT = /<(\/?)([a-zA-Z][\w-]*)((?:\s+[\w-]+(?:="[^"]*")?)*)\s*(\/?)>|([^<]+)/g;

// Turn an HTML string into a list of fake elements. Text is appended to the element that is
// currently open; stray closing tags at the top level are ignored.
function readHtml(html, makeElement) {
  const topLevel = [];
  const openLists = [topLevel];
  const pattern = new RegExp(TAG_OR_TEXT.source, 'g');
  let token;
  while ((token = pattern.exec(html))) {
    const [, closing, tagName, attributes = '', selfClosing, text] = token;
    const currentList = openLists[openLists.length - 1];
    if (text != null) {
      if (currentList.owner) currentList.owner.text += text;
      continue;
    }
    if (closing) {
      if (openLists.length > 1) openLists.pop();
      continue;
    }
    const element = makeElement(tagName);
    const classAttr = /class="([^"]*)"/.exec(attributes);
    if (classAttr) element.className = classAttr[1];
    for (const [, key, value] of attributes.matchAll(/data-([\w-]+)="([^"]*)"/g)) {
      element.dataset[key] = value;
    }
    currentList.push(element);
    if (selfClosing !== '/' && !VOID_TAGS.test(tagName)) {
      const childList = [];
      childList.owner = element;
      element.kids = childList;
      openLists.push(childList);
    }
  }
  return topLevel;
}

class FakeElement {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.kids = [];
    this.text = '';
    this.classes = [];
    this.style = {};
    this.dataset = {};
    this.value = '';
    const self = this;
    this.classList = {
      add(name) {
        if (!self.classes.includes(name)) self.classes.push(name);
      },
      remove(name) {
        self.classes = self.classes.filter((existing) => existing !== name);
      },
      toggle(name, on) {
        if (on) self.classList.add(name);
        else self.classList.remove(name);
      },
      contains: (name) => self.classes.includes(name),
    };
  }
  get className() {
    return this.classes.join(' ');
  }
  set className(value) {
    this.classes = String(value || '')
      .split(/\s+/)
      .filter(Boolean);
  }
  get innerHTML() {
    return this.kids.map((kid) => kid.outerHTML).join('');
  }
  set innerHTML(html) {
    this.text = '';
    this.kids = readHtml(String(html || ''), makeElement);
  }
  get outerHTML() {
    return '<' + this.tagName + '>' + this.innerHTML + '</' + this.tagName + '>';
  }
  get firstChild() {
    return this.kids[0] || null;
  }
  appendChild(child) {
    this.kids.push(child);
    return child;
  }
  // Every descendant, depth first, parent before its children.
  descendants() {
    const found = [];
    for (const kid of this.kids) {
      found.push(kid);
      if (kid.descendants) found.push(...kid.descendants());
    }
    return found;
  }
  querySelector(selector) {
    return this.querySelectorAll(selector)[0] || null;
  }
  // Two selector shapes are enough here: [data-x="y"] and one or more class names.
  querySelectorAll(selector) {
    const byData = /^\[([\w-]+)="([^"]*)"\]$/.exec(selector.trim());
    if (byData) {
      const key = byData[1].replace(/^data-/, '');
      return this.descendants().filter((node) => node.dataset[key] === byData[2]);
    }
    const wanted = selector.replace(/^\./, '').split('.');
    return this.descendants().filter((node) => wanted.every((name) => node.classes.includes(name)));
  }
  addEventListener() {}
  focus() {}
}

function makeElement(tag) {
  return new FakeElement(tag);
}

// sessions-ui.js keeps its Vietnamese text in the i18n dictionary and calls window.t() while it
// loads (drawLabelBtn). In the real app i18n/index.js is loaded before it (see index.html), so
// the sandbox needs a t() that behaves the same: look the key up in vi.json, fill {name}
// placeholders, handle the .one/.other plural forms, and echo the key when it is missing.
const VI_DICTIONARY = JSON.parse(fs.readFileSync(path.join(DASHBOARD, 'i18n', 'vi.json'), 'utf8'));
function translate(key, params) {
  const base = String(key || '');
  const hasCount = params && typeof params.count === 'number';
  const candidates = [];
  if (hasCount) candidates.push(base + (params.count === 1 ? '.one' : '.other'));
  candidates.push(base, base + '.other');
  const template = candidates.map((candidate) => VI_DICTIONARY[candidate]).find((v) => v != null);
  if (template == null) return base;
  return String(template).replace(/\{(\w+)\}/g, (placeholder, name) =>
    params && params[name] != null ? String(params[name]) : placeholder,
  );
}

// What the module did with the Vault panel, in call order, plus where it last borrowed it into.
const vaultCalls = [];
let lastBorrowTarget = null;
const storedValues = {};

const sandboxWindow = {
  innerWidth: 1400,
  ic: () => '<svg></svg>',
  t: translate,
  addEventListener() {},
  NaotaSessions: { brain: () => 'My Second Brain', current: () => null },
  NaotaVaultPanel: {
    borrow(into) {
      vaultCalls.push('borrow');
      lastBorrowTarget = into;
      return true;
    },
    giveBack() {
      vaultCalls.push('giveBack');
    },
  },
};
const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  ic: () => '<svg></svg>',
  localStorage: {
    getItem: (key) => (key in storedValues ? storedValues[key] : null),
    setItem(key, value) {
      storedValues[key] = String(value);
    },
  },
  document: {
    readyState: 'complete',
    createElement: makeElement,
    getElementById: () => null,
    querySelector: () => null,
    // The project chip (renderProjChip in sessions-ui.js) uses this to find its spot. Without
    // it the module throws in a microtask AFTER the test has already printed its result, and
    // node dies in a way that looks random and points at nothing.
    querySelectorAll: () => [],
    addEventListener() {},
    body: makeElement('body'),
  },
  fetch: async () => ({ json: async () => ({ sessions: [] }) }),
  window: sandboxWindow,
};
sandboxWindow.window = sandboxWindow;
sandboxWindow.document = sandbox.document;
sandboxWindow.localStorage = sandbox.localStorage;
vm.createContext(sandbox);
vm.runInContext(source('sessions-ui.js'), sandbox);

const chatSide = () => sandboxWindow.NaotaChatSide;
const pane = (column, name) => column.querySelectorAll('[data-pane="' + name + '"]')[0];
const isOn = (node) => node.classes.includes('on');
const lastVaultCall = () => vaultCalls[vaultCalls.length - 1];

check('module phơi được hàm đổi tab', typeof chatSide().tab === 'function');

const column = makeElement('aside');
chatSide().mount(column);

check('cột trái có đủ hai tab', column.querySelectorAll('cside-tab').length === 2);
check('mặc định đứng ở tab Hội thoại', isOn(pane(column, 'chat')));
// No borrowing before the user switches: borrowing early strips the main screen of its panel
// while nobody even asked for it.
check('CANARY: chưa bấm sang thì chưa mượn panel', !vaultCalls.includes('borrow'));

chatSide().tab('files');
check('bấm sang Thư mục thì mượn panel Vault', lastVaultCall() === 'borrow');
check('mượn vào đúng khung của tab đó', lastBorrowTarget === pane(column, 'files'));
check(
  'khung Thư mục được bật, khung Hội thoại tắt',
  isOn(pane(column, 'files')) && !isOn(pane(column, 'chat')),
);

chatSide().tab('chat');
check('CANARY: quay về Hội thoại thì TRẢ panel Vault', lastVaultCall() === 'giveBack');

// The choice is remembered: rebuilding the column (leave the page, come back) lands on the
// same tab as before.
chatSide().tab('files');
const rebuiltColumn = makeElement('aside');
chatSide().mount(rebuiltColumn);
check('dựng lại cột thì về đúng tab đang dùng', isOn(pane(rebuiltColumn, 'files')));

console.log('');
if (failed.length) {
  console.log('THẤT BẠI ' + failed.length + ': ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_tab_thu_muc: tất cả pass');
