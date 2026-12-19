/*
 * A chat link like `file:///brains/Brain%20Default/wiki/x.md` must open the right file.
 *
 *   node tests/js/test_link_file_uri.js
 *
 * Seen in practice: clicking a wiki link that Antigravity had just ingested popped up "File not
 * found - the link points to file:///brains/Brain Default/wiki/... but nothing is there. Maybe
 * this file: wiki/...". The Antigravity harness tells the model to "use markdown links with the
 * file:// scheme", so links in this shape arrive all the time.
 *
 * The cause in the dashboard: appFileRef() only took http(s), /files/raw, /brains/<brain>/ and
 * /brain/, and isVaultRel() only ruled out http/mailto/data/blob and "/". A string starting with
 * "file:" matched neither, so it was read as a PATH RELATIVE TO THE VAULT, gave
 * data-vault-path="file:///brains/...", and console.js glued the bare prefix on to make
 * "brains/Brain Default/file:///brains/...", a 404.
 *
 * Now the scheme is stripped and %xx decoded, the name of the brain being chatted with is found in
 * the server path and the part after it is kept (Docker /brains/<brain>/..., a manual install
 * /home/x/brains/<brain>/..., Windows C:/.../<brain>/...). No brain name means the whole string is
 * relative (models often write file:///wiki/x.md). A path into ANOTHER brain stays a vault link,
 * so the click shows the "file not found" box with a hint rather than a new tab with a 404.
 * console.js strips it once more in openVaultPath/NaotaOpenNote for deep links and the open file
 * chip.
 */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..', '..');
const CHAT_RENDER = path.join(ROOT, 'dashboard', 'chat-render.js');
// The default brain, whose folder name is "Brain Default".
global.currentBrainPath = () => 'brain';
const { mdToHtml, appFileRef, fileUriPath, splitLineSuffix } = require(CHAT_RENDER);
const CR = fs.readFileSync(CHAT_RENDER, 'utf8');
const CONSOLE = fs.readFileSync(path.join(ROOT, 'dashboard', 'console.js'), 'utf8');

const failedNames = [];
function check(name, passed, detail) {
  const extra = !passed && detail != null ? `  [${String(detail).slice(0, 200)}]` : '';
  console.log(`${passed ? 'ok   ' : 'FAIL '}${name}${extra}`);
  if (!passed) failedNames.push(name);
}

// data-vault-path is what a real click hands to the file opener, so that is what gets inspected.
function vaultPath(markdown, brain) {
  const found = /data-vault-path="([^"]*)"/.exec(mdToHtml(markdown, brain));
  return found ? found[1] : null;
}

const PLAIN_NAME = 'wiki/30 Ngày Học Antigravity (Khoá Mẫu).md';
const ENCODED_NAME =
  'wiki/30%20Ng%C3%A0y%20H%E1%BB%8Dc%20Antigravity%20(Kho%C3%A1%20M%E1%BA%ABu).md';

// 1. The exact link from the report, and its relatives.
function checkFileUriLinks() {
  const reported = vaultPath('[x](file:///brains/Brain%20Default/' + ENCODED_NAME + ')');
  check(
    'CANARY: file:///brains/Brain%20Default/... gives the decoded path from the brain root',
    reported === PLAIN_NAME,
    reported,
  );
  const sameFileCases = [
    [
      'a bare space inside file:// also works',
      '[x](file:///brains/Brain Default/wiki/a b.md)',
      'wiki/a b.md',
    ],
    [
      'file://localhost/... is stripped too',
      '[x](file://localhost/brains/Brain%20Default/wiki/a.md)',
      'wiki/a.md',
    ],
    [
      'manual install: /home/x/brains/<brain>/... keeps the part after the brain name',
      '[x](file:///home/u/naota/brains/Brain%20Default/wiki/a.md)',
      'wiki/a.md',
    ],
    [
      'Windows: file:///C:/.../<brain>/... keeps the part after the brain name',
      '[x](file:///C:/Users/q/brains/Brain%20Default/wiki/a.md)',
      'wiki/a.md',
    ],
    [
      'file:///wiki/x.md (no brain name) is read as relative',
      '[x](file:///wiki/a.md)',
      'wiki/a.md',
    ],
  ];
  for (const [label, markdown, expected] of sameFileCases) {
    check(label, vaultPath(markdown) === expected);
  }
  check(
    'chatting with another brain: the brain name comes from the conversation (mdToHtml brain argument)',
    vaultPath('[x](file:///brains/My%20Brain/wiki/a.md)', 'brains/My Brain') === 'wiki/a.md',
  );
  check(
    'pointing at ANOTHER brain: still a vault link (the click shows not-found with a hint), never a same-named file',
    appFileRef('file:///brains/Khac/wiki/a.md') === null &&
      /class="nt-floc/.test(mdToHtml('[x](file:///brains/Khac/wiki/a.md)')),
  );
  check(
    'a file:// link NO longer carries a data-vault-path starting with file:',
    !/data-vault-path="file:/i.test(
      mdToHtml('[x](file:///brains/Brain%20Default/wiki/a.md) [y](file:///brains/Khac/b.md)'),
    ),
  );
}

// 2. Images and backticks.
function checkImagesAndCode() {
  const image = mdToHtml('![s](file:///brains/Brain%20Default/attachments/so%20do.png)');
  check(
    'a file:// image: src goes through /files/raw for the right brain, data-vault-path is relative',
    /src="\/files\/raw\?brain=brain&amp;path=attachments%2Fso%20do\.png"/.test(image) &&
      /data-vault-path="attachments\/so do\.png"/.test(image),
    image,
  );
  check(
    'backticks holding file:// become a file link (text unchanged)',
    vaultPath('`file:///brains/Brain%20Default/wiki/a.md`') === 'wiki/a.md',
  );
}

// 3. Nothing that already worked is broken.
function checkExistingLinks() {
  check(
    'an %20 encoded vault link still works',
    vaultPath('[x](07%20-%20Wiki/LLM%20Wiki.md)') === '07 - Wiki/LLM Wiki.md',
  );
  check(
    'an http URL is not taken for a file',
    vaultPath('[x](https://a.vn/b.md)') === null && fileUriPath('https://a.vn/b.md') === null,
  );
  check(
    'fileUriPath: file: without a following slash is not a URI',
    fileUriPath('file:a.md') === null && fileUriPath('file:') === null,
  );
  check('fileUriPath: /C:/x becomes C:/x', fileUriPath('file:///C:/x/y.md') === 'C:/x/y.md');
  check('isBrainRelative rules out file:', /isBrainRelative[\s\S]{0,200}file:\|/.test(CR));
}

// 4. console.js strips file:// for deep links and the open file chip too.
function checkConsoleStripping() {
  check(
    'chat-render exports NaotaFileRef for console.js to call',
    /window\.NaotaFileRef = fileRefFromHref/.test(CR),
  );
  check(
    'openVaultPath strips file:// before adding the bare prefix',
    /function openVaultPath\((\w+)\) \{\s*\1 = _goFileUri\(\1\);/.test(CONSOLE),
  );
  check(
    'NaotaOpenNote strips file:// before adding the bare prefix',
    /window\.NaotaOpenNote = function \((\w+)\) \{\s*\1 = _goFileUri\(\1\);/.test(CONSOLE),
  );
  check(
    '_goFileUri calls NaotaFileRef, with a fallback while chat-render is not loaded',
    /function _goFileUri\(\w+\)[\s\S]{0,400}window\.NaotaFileRef[\s\S]{0,300}replace\(\/\^file:/.test(
      CONSOLE,
    ),
  );
}

// 5. An IDE line suffix on a file link: `agents/x.md#L66-L75` opens agents/x.md.
const SUFFIX_CASES = [
  ['a.md#L66', 'a.md'],
  ['a.md#l66-l75', 'a.md'],
  ['a.md#L66-75', 'a.md'],
  ['a.md#L66C3', 'a.md'],
  ['a.md#L66C3-L70C1', 'a.md'],
  ['a.md#lien-he', 'a.md#lien-he'],
  ['a.md#L5-intro', 'a.md#L5-intro'],
  ['a.md#Lab', 'a.md#Lab'],
  ['a#L5/b.md', 'a#L5/b.md'],
];

function checkLineSuffix() {
  const suffixed = '[x.md](agents/x.md#L66-L75)';
  check(
    'CANARY: [x](agents/x.md#L66-L75) opens agents/x.md, not a file named with the suffix',
    vaultPath(suffixed) === 'agents/x.md',
    vaultPath(suffixed),
  );
  check(
    'the #open= deep link of that link carries the bare path too',
    /href="#open=agents%2Fx\.md"/.test(mdToHtml(suffixed)),
  );
  check(
    "the cut suffix stays on the link for the editor's save",
    /data-vault-line="#L66-L75"/.test(mdToHtml(suffixed)),
  );
  for (const [input, expected] of SUFFIX_CASES) {
    const result = splitLineSuffix(input).path;
    check(`splitLineSuffix(${input}) -> ${expected}`, result === expected, result);
  }
  check(
    'a heading anchor keeps the old link exactly (no data-vault-line)',
    vaultPath('[x](wiki/a.md#lien-he)') === 'wiki/a.md#lien-he' &&
      !/data-vault-line/.test(mdToHtml('[x](wiki/a.md#lien-he)')),
  );
  check(
    'a line suffix on a download file (pdf) does not end up in the download URL',
    !/%23L/i.test(mdToHtml('[x](exports/a.pdf#L3)')) &&
      vaultPath('[x](exports/a.pdf#L3)') === 'exports/a.pdf',
  );
}

// The text of a tab-indented console.js function starting at `signature`.
function consoleFunction(signature) {
  const start = CONSOLE.indexOf(signature);
  return start < 0 ? '' : CONSOLE.slice(start, CONSOLE.indexOf('\n\t}\n', start) + 3);
}

// console.js openVaultPath serves both the deep link and the click, so it is run for real.
function checkOpenVaultPath() {
  const suffixRegexLine = (/\n\tconst LINE_SUFFIX_RE = [^\n]+/.exec(CONSOLE) || [''])[0];
  const extensionLists = ['VT_IMG_EXTS', 'VT_TEXT_EXTS'].map(
    (name) => (new RegExp('\\n\\tconst ' + name + ' = \\[[^\\]]*\\];').exec(CONSOLE) || [''])[0],
  );
  const openerSource = consoleFunction('\tfunction openVaultPath(');
  check(
    'console.js has LINE_SUFFIX_RE, the editor extension lists and openVaultPath',
    !!(suffixRegexLine && extensionLists[0] && extensionLists[1] && openerSource),
  );
  const opened = [];
  const sandbox = vm.createContext({
    window: {
      NaotaOpenNote: (p) => opened.push('note:' + p),
      NaotaEditFile: (p) => opened.push('edit:' + p),
    },
    _goFileUri: (p) => p,
    isNarrow: () => false,
    _vtRaw: (p) => p,
    // _neCanDock (2026-11-15): true means the page shows the docked editor; the false side is
    // covered by test_team_file_link.js.
    _neCanDock: () => true,
    openFilesAt: (p) => opened.push('files:' + p),
  });
  vm.runInContext(
    suffixRegexLine +
      extensionLists.join('') +
      '\n' +
      openerSource +
      '\nthis.openVaultPath = openVaultPath;',
    sandbox,
  );
  const openFresh = (target) => {
    opened.length = 0;
    sandbox.openVaultPath(target);
    return opened;
  };
  check(
    'CANARY: openVaultPath opens agents/x.md#L66-L75 in the editor as agents/x.md',
    openFresh('agents/x.md#L66-L75')[0] === 'note:agents/x.md',
    opened,
  );
  check(
    'a folder with a stray suffix opens the folder on the Files page',
    openFresh('Naota/loops#L5')[0] === 'files:Naota/loops',
    opened,
  );
  check(
    'openVaultPath leaves a heading anchor alone',
    /#lien-he$/.test(openFresh('wiki/a.md#lien-he')[0] || ''),
    opened,
  );
}

// Saving a note from the editor's rendered view (turndown) writes the link back with its suffix.
function checkTurndownRoundTrip() {
  const ruleSource = (/_td\.addRule\('wikilink', (\{[\s\S]*?\n\t{4}\},\n\t{3}\})\);/.exec(CONSOLE) ||
    [])[1];
  check('found the turndown rule for vault links', !!ruleSource);
  const rule = ruleSource ? vm.runInNewContext('(' + ruleSource + ')') : null;
  const anchor = (attrs) => ({
    nodeName: 'A',
    getAttribute: (name) => (name in attrs ? attrs[name] : null),
    querySelector: () => null,
  });
  check(
    'CANARY: round trip keeps [x.md](agents/x.md#L66-L75)',
    rule &&
      rule.replacement(
        'x.md',
        anchor({
          'data-vault-path': 'agents/x.md',
          'class': 'nt-floc',
          'data-vault-line': '#L66-L75',
        }),
      ) === '[x.md](agents/x.md#L66-L75)',
  );
  check(
    'a link without a suffix saves as before',
    rule &&
      rule.replacement('x', anchor({ 'data-vault-path': 'wiki/a.md', 'class': 'nt-floc' })) ===
        '[x](wiki/a.md)',
  );
}

// The default brain is a choice: "brain" is whichever folder the picker's default entry names, not
// always "Brain Default". brains-ui.js stores that folder on the entry (data-brain-name).
function checkChosenDefaultBrain() {
  global.document = {
    querySelector: (query) =>
      query === '#graphSource option[value="brain"]' ? { dataset: { brainName: 'Shop' } } : null,
  };
  check(
    'default brain chosen by the owner: its own folder is cut from the link',
    vaultPath('[x](file:///brains/Shop/wiki/a.md)') === 'wiki/a.md',
  );
  delete global.document;
}

checkFileUriLinks();
checkImagesAndCode();
checkExistingLinks();
checkConsoleStripping();
checkLineSuffix();
checkOpenVaultPath();
checkTurndownRoundTrip();
console.log('');
checkChosenDefaultBrain();

if (failedNames.length) {
  console.log(`${failedNames.length} test HỎNG: ${failedNames.join(', ')}`);
  process.exit(1);
}
console.log('Tất cả test link_file_uri đã qua.');
