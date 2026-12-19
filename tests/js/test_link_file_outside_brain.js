/* A full path to a file OUTSIDE the brain becomes a link that opens it on the owner's computer.

       node tests/js/test_link_file_outside_brain.js

   Owner request of 2026-11-09: Naota writes teaching decks into ~/Documents and names them in chat, but
   chat only linked paths inside the brain, so those names were dead text. A full path in inline code or
   in a markdown link now renders as a.nt-flocal, and clicking it POSTs to /files/open-local. Paths inside
   the brain still open in the app; relative, /files/raw and file:///wiki links keep their old rules.

   The link appears only where a click can succeed: a browser on a loopback address, unless the server
   answers no (GET /files/open-local on Docker, or a Linux box with no desktop). Everywhere else the path
   stays plain text. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const dashboardPath = (...parts) => path.join(repoRoot, 'dashboard', ...parts);
global.currentBrainPath = () => 'brain'; // the default brain, named "Brain Default"
const chatRender = require(dashboardPath('chat-render.js'));
const { mdToHtml, localTarget, codeLocalTarget, setLocalOpen } = chatRender;
const renderSource = fs.readFileSync(dashboardPath('chat-render.js'), 'utf8');
const viDictionary = require(dashboardPath('i18n', 'vi.json'));
const enDictionary = require(dashboardPath('i18n', 'en.json'));

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail == null ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

const DECK = '/Users/a/Documents/Documents - Minh Minh/Unit 4/06_Vocab_WordForms.html';
const localPathOf = (text) => {
  const target = localTarget(text);
  return target && target.local;
};

// ---------- which strings count as a local file ----------
check('a full macOS path is local', localPathOf(DECK) === DECK);
check('a ~/ path is local', localPathOf('~/Downloads/report.pdf') === '~/Downloads/report.pdf');
check(
  'file:// with %20 is local and gets decoded',
  localPathOf('file:///Users/a/b%20c/x.html') === '/Users/a/b c/x.html',
);
check('a Windows path is local', localPathOf('C:\\Users\\q\\a.docx') === 'C:/Users/q/a.docx');
check(
  'a path inside the brain stays a vault link',
  JSON.stringify(localTarget('/Users/a/Naota OS/brains/Brain Default/wiki/x.md')) ===
    JSON.stringify({ vault: 'wiki/x.md' }),
);

// [label, text] for strings localTarget must refuse
const notLocalCases = [
  ['a relative vault path is not local', 'wiki/x.md'],
  ['file:///wiki/x.md keeps the old vault rule', 'file:///wiki/x.md'],
  ['a /files/raw link is not local', '/files/raw?brain=brain&path=x.md'],
  ['a system path is not linked', '/etc/hosts'],
  ['.. is refused', '/Users/a/../../etc/passwd'],
];
for (const [label, text] of notLocalCases) check(label, localTarget(text) === null);

check(
  'inline code that is a command with flags is not linked',
  codeLocalTarget('/Users/a/bin/tool --x') === null,
);
check(
  'inline code naming a folder with a trailing / is linked',
  (codeLocalTarget('/Users/a/_build/bak/') || {}).local === '/Users/a/_build/bak/',
);

// ---------- rendering ----------
// Node has no `location`, i.e. the page is not on this machine, so no local link is drawn at all.
const remoteHtml = mdToHtml(
  'Xong: `' + DECK + '` va [Navigator](</Users/a/Documents/U4/00_Navigator.html>)',
);
check('not on the machine: no local link anywhere', !/nt-flocal/.test(remoteHtml), remoteHtml);
check(
  'not on the machine: the full path stays readable inside the code',
  remoteHtml.includes('<code>' + DECK + '</code>'),
  remoteHtml,
);

setLocalOpen(true); // from here on, a browser on the same machine as Naota
const codeHtml = mdToHtml('Xong: `' + DECK + '`');
check(
  'inline code renders an nt-flocal link',
  /class="nt-flocal nt-fcode"/.test(codeHtml) &&
    codeHtml.includes('data-local-path="' + DECK + '"'),
  codeHtml,
);
check(
  'inline code shows only the file name',
  codeHtml.includes('<code>06_Vocab_WordForms.html</code>'),
  codeHtml,
);
const angleLinkHtml = mdToHtml('[Navigator](</Users/a/Documents/U4/00_Navigator.html>)');
check(
  'a markdown link written with <...> renders an nt-flocal link',
  /class="nt-flocal"/.test(angleLinkHtml) && />Navigator<\/a>/.test(angleLinkHtml),
  angleLinkHtml,
);
const brainHtml = mdToHtml(
  '`wiki/log.md` and [x](file:///home/u/brains/Brain%20Default/wiki/a.md)',
);
check(
  'brain links are unchanged',
  !/nt-flocal/.test(brainHtml) && /data-vault-path="wiki\/a.md"/.test(brainHtml),
  brainHtml,
);

// ---------- click handler and dictionary ----------
check(
  'the click handler posts to /files/open-local',
  /closest\('a\.nt-flocal'\)/.test(renderSource) &&
    /fetch\('\/files\/open-local', \{ method: 'POST'/.test(renderSource),
);
const messageKeys = [
  'crender.open_local',
  'crender.opened_local',
  'crender.revealed_local',
  'crender.open_local_fail',
];
for (const key of messageKeys) {
  check('i18n key ' + key + ' in vi and en', !!viDictionary[key] && !!enDictionary[key]);
}

// ---------- where the link is offered ----------
// Pretend the page is served from `hostname`, with a server that answers GET /files/open-local with
// `answer` and a localStorage seeded from `saved`.
function servePageFrom(hostname, answer, saved) {
  const requests = [];
  const storage = { ...(saved || {}) };
  global.location = { hostname };
  global.localStorage = {
    getItem: (key) => (key in storage ? storage[key] : null),
    setItem: (key, value) => {
      storage[key] = String(value);
    },
    removeItem: (key) => {
      delete storage[key];
    },
  };
  global.fetch = (url) => {
    requests.push(url);
    return Promise.resolve({ ok: true, json: () => Promise.resolve(answer) });
  };
  setLocalOpen(null);
  return { asked: requests, store: storage };
}
const settle = () => new Promise((resolve) => setImmediate(() => setImmediate(resolve)));
const deckIsLinked = () => /nt-flocal/.test(mdToHtml('`' + DECK + '`'));

function finish() {
  if (failed.length) {
    console.log('\nFAIL - ' + failed.length + ' check(s)');
    process.exit(1);
  }
  console.log('\nOK - test_link_file_outside_brain: all pass');
}

(async () => {
  let page = servePageFrom('naota.example.com', { available: true });
  check(
    'on a domain: no link and no question to the server',
    !deckIsLinked() && page.asked.length === 0,
  );
  page = servePageFrom('192.168.1.20', { available: true });
  check('on a LAN address: no link', !deckIsLinked() && page.asked.length === 0);

  page = servePageFrom('localhost', { available: true });
  check('on localhost: the link is drawn right away', deckIsLinked());
  check(
    'on localhost: the server is asked once, however many paths get drawn',
    deckIsLinked() && page.asked.length === 1 && page.asked[0] === '/files/open-local',
    JSON.stringify(page.asked),
  );
  await settle();
  check('the server agrees: links stay', deckIsLinked() && !('nt_local_open_off' in page.store));

  page = servePageFrom('127.0.0.1', { available: false });
  check('on 127.0.0.1 before the answer arrives: link drawn', deckIsLinked());
  await settle();
  check('the server says no (Docker, no desktop): later paths are plain text', !deckIsLinked());
  check('the no is remembered for the next visit', page.store.nt_local_open_off === '1');

  page = servePageFrom('localhost', { available: false }, { nt_local_open_off: '1' });
  check('the visit after a no: plain text from the first paint', !deckIsLinked());
  page = servePageFrom('localhost', { available: true }, { nt_local_open_off: '1' });
  deckIsLinked();
  await settle();
  check(
    'a later yes (moved off Docker) brings the links back',
    deckIsLinked() && !('nt_local_open_off' in page.store),
  );

  page = servePageFrom('localhost', { nonsense: 1 });
  deckIsLinked();
  await settle();
  check('an answer with no verdict changes nothing', deckIsLinked());

  delete global.location;
  delete global.localStorage;
  delete global.fetch;
  finish();
})();
