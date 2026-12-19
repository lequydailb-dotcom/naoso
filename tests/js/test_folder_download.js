/* Downloading a folder shows a "zipping" note from the tap until the file actually arrives.

   Run: node tests/js/test_folder_download.js

   Why: the server packs the entire .zip before sending anything, and the browser stays silent
   meanwhile, so a large folder felt like the tap had been ignored for a long time. The old hint
   lived on the toolbar button, covered only the measuring step, and is hidden in a closed menu on
   a phone. The note checked here is shared by every entry point and is removed once the server
   sets its marker cookie.

   While waiting, the note also shows a true percentage: the page polls the server for the bytes
   packed so far and compares them with the measured folder size (part 7 below). */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '../..');
const readRepoFile = (relPath) => fs.readFileSync(path.join(REPO, relPath), 'utf8');
const FD = require(path.join(REPO, 'dashboard', 'folder-download.js'));

const MB = 1048576;
const ZIP_URL = '/files/zip?brain=b&path=x';

let failures = 0;
function check(label, passed, detail) {
  let line = (passed ? 'ok   ' : 'FAIL ') + label;
  if (!passed && detail !== undefined) line += '  [' + String(detail).slice(0, 300) + ']';
  console.log(line);
  if (!passed) failures++;
}

// i18n stand-in: the key, then the filled-in values as (name=value,...).
function fakeTranslate(key, values) {
  if (!values) return key;
  const filled = Object.keys(values).map((name) => name + '=' + values[name]);
  return key + '(' + filled.join(',') + ')';
}

function fakeElement(tag) {
  return {
    tag,
    attrs: {},
    style: {},
    kids: [],
    textContent: '',
    parentNode: null,
    setAttribute(name, value) {
      this.attrs[name] = value;
    },
    appendChild(child) {
      child.parentNode = this;
      this.kids.push(child);
    },
  };
}

const DESKTOP = {
  userAgent: 'Mozilla/5.0 (X11; Linux x86_64)',
  platform: 'Linux',
  maxTouchPoints: 0,
};

/* A pretend page for FD.start(). `server` drives the fake network and may be changed between
   ticks (server.done is read on every progress question):
     probe          JSON answer of the measuring request
     badJson        the measuring answer is not JSON
     fetchThrows    the measuring request fails
     hold           promise the measuring request waits on
     progressHold   promise each progress question waits on
     progressThrows each progress question fails
     confirm        false = the user answers No to the size question
     navigator      replaces the desktop browser identity */
function makePage(server = {}) {
  const nodes = {};
  const timers = [];
  const navigations = [];
  const cookieWrites = [];
  let cookieJar = '';

  const body = {
    appendChild(node) {
      node.parentNode = body;
      nodes[node.id] = node;
    },
    removeChild(node) {
      node.parentNode = null;
      delete nodes[node.id];
    },
  };
  const doc = {
    body,
    getElementById: (id) => nodes[id] || null,
    createElement: fakeElement,
  };
  Object.defineProperty(doc, 'cookie', {
    get: () => cookieJar,
    set(written) {
      cookieWrites.push(written);
      if (/Max-Age=0/.test(written)) cookieJar = '';
    },
  });

  const win = {
    navigator: server.navigator || DESKTOP,
    t: fakeTranslate,
    alerts: [],
    confirms: [],
    fetched: [],
    asked: [],
    alert(message) {
      win.alerts.push(message);
    },
    confirm(message) {
      win.confirms.push(message);
      return server.confirm !== false;
    },
    async fetch(url, init) {
      if (/[?&]progress=1/.test(url)) {
        win.asked.push({ url, init });
        if (server.progressHold) await server.progressHold;
        if (server.progressThrows) throw new Error('offline');
        return { json: async () => ({ done: server.done }) };
      }
      win.fetched.push(url);
      if (server.fetchThrows) throw new Error('offline');
      if (server.hold) await server.hold;
      return {
        json: async () => (server.badJson ? Promise.reject(new Error('x')) : server.probe),
      };
    },
    setInterval(fn, ms) {
      timers.push({ fn, ms, on: true });
      return timers.length;
    },
    clearInterval(handle) {
      const timer = timers[handle - 1];
      if (timer) timer.on = false;
    },
  };

  return {
    doc,
    win,
    nodes,
    timers,
    navigations,
    cookieWrites,
    server,
    setCookies(text) {
      cookieJar = text;
    },
    // Fire every interval that is still running, once.
    tick() {
      for (const timer of timers.filter((t) => t.on)) timer.fn();
    },
    settle: () => new Promise((resolve) => setImmediate(resolve)),
    args(name) {
      return {
        url: ZIP_URL,
        name: name || 'Tai lieu',
        go: (url) => navigations.push(url),
        win,
        doc,
      };
    },
  };
}

const tokenOf = (url) => (/&t=([a-z0-9]+)$/.exec(url || '') || [])[1] || '';

// Pieces of the progress line inside the note, or null while the note is only text.
function progressParts(note) {
  const row = (note.kids || [])[0];
  if (!row) return null;
  const bar = row.kids[0];
  return { line: row, bar, num: row.kids[1], fill: bar.kids[0] };
}

async function partNormalRun() {
  const pg = makePage({ probe: { ok: true, files: 12, bytes: 5 * MB } });
  const outcome = await FD.start(pg.args());
  const note = pg.nodes.dlNote;
  check(
    'the folder size is asked for before anything else',
    pg.win.fetched.join() === ZIP_URL + '&probe=1',
    pg.win.fetched.join(),
  );
  check('start() answers "started"', outcome === 'started', outcome);
  check(
    'a status note appears that a screen reader announces',
    !!note && note.className === 'mp-toast dl-note' && note.attrs.role === 'status',
  );
  check(
    'the note gives folder name, file count and size',
    note.textContent === 'cs.dl_zipping(ten=Tai lieu,so=12,mb=5.0)',
    note.textContent,
  );
  const token = tokenOf(pg.navigations[0]);
  check(
    'the browser is sent to the download exactly once, carrying a token',
    pg.navigations.length === 1 &&
      pg.navigations[0].startsWith(ZIP_URL + '&t=') &&
      token.length === 8,
    pg.navigations.join(),
  );
  check(
    'the token fits the pattern the server checks',
    /^[a-z0-9]{4,16}$/.test(token) &&
      /_ZIP_TOKEN_RE = re\.compile\(r"\[a-z0-9\]\{4,16\}"\)/.test(readRepoFile('server/main.py')),
    token,
  );
  check(
    'one watcher looks for the marker every half second',
    pg.timers.length === 1 && pg.timers[0].ms === 500,
  );
  pg.tick();
  check('no marker yet, so the note is still up', !!pg.nodes.dlNote);
  pg.setCookies('other=1; ' + FD.cookieName(token) + '=1');
  pg.tick();
  check('the marker cookie arriving removes the note', !pg.nodes.dlNote);
  check('the watcher is switched off', pg.timers[0].on === false);
  check(
    'the marker cookie is expired again',
    pg.cookieWrites.length === 1 && pg.cookieWrites[0] === 'jvdl_' + token + '=; Max-Age=0; path=/',
    pg.cookieWrites.join('|'),
  );
}

function partCookieAndHelpers() {
  check(
    'a marker for a different token is ignored',
    !FD.hasCookie('jvdl_abc123456=1', 'abc12345') && !FD.hasCookie('xjvdl_abc12345=1', 'abc12345'),
  );
  check(
    'the marker is found wherever it sits among the cookies',
    FD.hasCookie('a=1; jvdl_abc12345=1; b=2', 'abc12345') &&
      FD.hasCookie('jvdl_abc12345=1', 'abc12345'),
  );
  check(
    'an empty or missing cookie string means no marker',
    !FD.hasCookie('', 'abc12345') && !FD.hasCookie(undefined, 'abc12345'),
  );
  const samples = [];
  for (let i = 0; i < 200; i++) samples.push(FD.newToken());
  const misshapen = samples.find((t) => !/^[a-z0-9]{8}$/.test(t));
  check(
    'newToken() always gives eight lowercase letters or digits',
    samples.every((t) => /^[a-z0-9]{8}$/.test(t)),
    misshapen,
  );
  check(
    'megabytes() prints sizes the way people read them',
    FD.megabytes(0) === '0.0' &&
      FD.megabytes(5 * MB) === '5.0' &&
      FD.megabytes(150000000) === '143' &&
      FD.megabytes('x') === '0.0',
  );
}

async function partEarlyEndings() {
  let pg = makePage({ probe: { ok: true, files: 0, bytes: 0 } });
  let outcome = await FD.start(pg.args('Rong'));
  check(
    'empty folder: told in words, no note, no download',
    outcome === 'empty' &&
      pg.win.alerts.join() === 'cs.dl_empty(ten=Rong)' &&
      !pg.nodes.dlNote &&
      pg.navigations.length === 0,
    outcome + ' ' + pg.win.alerts.join(),
  );

  pg = makePage({ probe: { error: 'Too big' } });
  outcome = await FD.start(pg.args());
  check(
    'a refusal from the server is shown word for word',
    outcome === 'error' &&
      pg.win.alerts.join() === 'Too big' &&
      !pg.nodes.dlNote &&
      pg.navigations.length === 0,
  );

  pg = makePage({ fetchThrows: true });
  outcome = await FD.start(pg.args());
  check(
    'a dropped connection is reported and leaves no note',
    outcome === 'error' && pg.win.alerts.join() === 'cs.dl_read_erroffline' && !pg.nodes.dlNote,
    pg.win.alerts.join(),
  );

  pg = makePage({ badJson: true });
  outcome = await FD.start(pg.args('X'));
  check(
    'an answer that cannot be parsed is treated as an empty folder, unchanged behaviour',
    outcome === 'empty' && pg.win.alerts.join() === 'cs.dl_empty(ten=X)',
  );

  const bigFolder = { ok: true, files: 900, bytes: 300 * MB };
  pg = makePage({ probe: bigFolder, confirm: false });
  outcome = await FD.start(pg.args('Nang'));
  check(
    'past 200 MB the user is asked, and answering No stops it',
    outcome === 'declined' &&
      pg.win.confirms.join() === 'cs.dl_confirm(ten=Nang,so=900,mb=300)' &&
      pg.navigations.length === 0 &&
      !pg.nodes.dlNote,
    outcome + ' ' + pg.win.confirms.join(),
  );

  pg = makePage({ probe: bigFolder });
  outcome = await FD.start(pg.args('Nang'));
  check(
    'answering Yes goes ahead',
    outcome === 'started' && pg.navigations.length === 1 && !!pg.nodes.dlNote,
  );
  pg.nodes.dlNote.onclick();
  check('tapping the note dismisses it', !pg.nodes.dlNote && pg.timers[0].on === false);
}

async function partDoubleTap() {
  let releaseProbe;
  const probeGate = new Promise((resolve) => {
    releaseProbe = resolve;
  });
  const pg = makePage({ probe: { ok: true, files: 3, bytes: MB }, hold: probeGate });
  const firstTap = FD.start(pg.args());
  await Promise.resolve();
  check(
    'the note is already showing during the size check',
    !!pg.nodes.dlNote && pg.nodes.dlNote.textContent === 'cs.fm_zipping',
  );
  const secondTap = await FD.start(pg.args());
  check(
    'tapping again during the size check is ignored',
    secondTap === 'busy' && pg.win.fetched.length === 1,
  );
  releaseProbe();
  check(
    'the first tap still finishes',
    (await firstTap) === 'started' && pg.navigations.length === 1,
  );
  const laterTap = await FD.start(pg.args('Khac'));
  check(
    'a later download replaces the note and its watcher',
    laterTap === 'started' &&
      pg.navigations.length === 2 &&
      pg.timers[0].on === false &&
      pg.timers[1].on === true &&
      pg.nodes.dlNote.textContent === 'cs.dl_zipping(ten=Khac,so=3,mb=1.0)',
    pg.nodes.dlNote && pg.nodes.dlNote.textContent,
  );
  pg.nodes.dlNote.onclick();
}

// Run body() with Date.now frozen at a clock the caller moves forward with clock.advance(ms).
async function withFakeClock(body) {
  const realNow = Date.now;
  const clock = { at: realNow() };
  clock.advance = (ms) => {
    clock.at += ms;
  };
  Date.now = () => clock.at;
  try {
    await body(clock);
  } finally {
    Date.now = realNow;
  }
}

async function partTimeouts() {
  const smallFolder = { ok: true, files: 3, bytes: MB };
  let pg = makePage({ probe: smallFolder });
  await FD.start(pg.args());
  await withFakeClock((clock) => {
    clock.advance(9 * 60 * 1000);
    pg.tick();
    check('after nine minutes with no marker the note still waits', !!pg.nodes.dlNote);
    clock.advance(2 * 60 * 1000);
    pg.tick();
    check('past ten minutes the note gives up by itself', !pg.nodes.dlNote);
  });

  pg = makePage({
    probe: smallFolder,
    navigator: {
      userAgent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)',
      platform: 'iPhone',
      maxTouchPoints: 5,
    },
  });
  await FD.start(pg.args());
  await withFakeClock((clock) => {
    clock.advance(3000);
    pg.tick();
    const upAfterThreeSeconds = !!pg.nodes.dlNote;
    clock.advance(2000);
    pg.tick();
    check(
      'on iPhone the .zip opens over the app, so the note lasts only a few seconds',
      upAfterThreeSeconds && !pg.nodes.dlNote,
    );
  });
  check(
    'an iPad posing as a Mac is still recognised, a real Mac is not',
    FD.isIOS({ userAgent: 'Macintosh', platform: 'MacIntel', maxTouchPoints: 5 }) &&
      !FD.isIOS({ userAgent: 'Macintosh', platform: 'MacIntel', maxTouchPoints: 0 }) &&
      !FD.isIOS(undefined),
  );
}

function partWiring() {
  const consoleJs = readRepoFile('dashboard/console.js');
  check(
    'console.js routes every folder download through the lazy-loaded file',
    /const _dlFolder = \((\w+), (\w+)\) =>\s*_goiNhom\(['"]folderdl['"], \(\) =>\s*window\.NaotaFolderDownload\.start\(\{ url: _dlZipUrl\(\1\), name: \2, go: _dlGo \}\),?\s*\);/.test(
      consoleJs,
    ),
  );
  const toolbarUsesEntry =
    /el\.querySelector\(['"]#fmZipCur['"]\)\.onclick = \(\) => _dlFolder\(cur, cur\.split\(['"]\/['"]\)\.pop\(\) \|\| ['"]brain['"]\);/.test(
      consoleJs,
    );
  const toolbarSwapsText = /textContent = window\.t\(['"]cs\.fm_zipping['"]\)/.test(consoleJs);
  check(
    'the toolbar button stopped rewriting its own label',
    toolbarUsesEntry && !toolbarSwapsText,
  );
  const entryCalls = consoleJs.match(/_dlFolder\((\w+), (\w+)\.name\)/g) || [];
  check('the folder row and the Vault tree call the same entry', entryCalls.length >= 2);

  const indexHtml = readRepoFile('dashboard/index.html');
  const lazyBlock = indexHtml.match(
    /<script id="naota-lazy" type="application\/json">([\s\S]*?)<\/script>/,
  );
  const lazyGroups = JSON.parse((lazyBlock || [])[1] || '{}');
  check(
    'folder-download.js loads on demand, not at start-up',
    (lazyGroups.folderdl || []).join() === '/static/folder-download.js?v=1' &&
      !/<script[^>]*folder-download\.js/.test(indexHtml),
  );
  const consoleCss = readRepoFile('dashboard/console.css');
  check(
    'the note takes taps and has a spinning ring',
    /\.mp-toast\.dl-note \{[^}]*pointer-events: auto;/.test(consoleCss) &&
      /\.mp-toast\.dl-note::before \{[^}]*animation: dlSpin/.test(consoleCss),
  );
  for (const lang of ['vi', 'en']) {
    const dictionary = JSON.parse(readRepoFile('dashboard/i18n/' + lang + '.json'));
    const text = dictionary['cs.dl_zipping'] || '';
    check(
      lang + ' dictionary has the note text with all three placeholders',
      ['{ten}', '{so}', '{mb}'].every((slot) => text.includes(slot)) &&
        text.length <= 100 &&
        !!dictionary['cs.fm_zipping'],
      text,
    );
  }
  return consoleCss;
}

// One watcher tick, then let the pretend network answer.
async function tickAndSettle(pg) {
  pg.tick();
  await pg.settle();
}

async function partProgress(consoleCss) {
  const folder = { ok: true, files: 4, bytes: 200 * 1000 };
  let pg = makePage({ probe: folder });
  await FD.start(pg.args());
  const token = tokenOf(pg.navigations[0]);
  const note = pg.nodes.dlNote;
  check(
    'until a count arrives the note holds just its text',
    progressParts(note) === null && pg.win.asked.length === 0,
  );

  pg.server.done = null;
  await tickAndSettle(pg);
  check(
    'every marker check also asks for progress, with the same token',
    pg.win.asked.length === 1 && pg.win.asked[0].url === ZIP_URL + '&progress=1&t=' + token,
    (pg.win.asked[0] || {}).url,
  );
  check(
    'progress is always fetched fresh, never from cache',
    pg.win.asked[0].init && pg.win.asked[0].init.cache === 'no-store',
  );
  check('server has no count yet: no bar drawn', progressParts(note) === null);

  pg.server.done = 50 * 1000;
  await tickAndSettle(pg);
  const first = progressParts(note);
  check(
    'the first count adds a bar plus a number',
    !!first &&
      first.line.className === 'dl-prog' &&
      first.bar.className === 'dl-bar' &&
      first.num.className === 'dl-pct' &&
      first.num.textContent === '25%' &&
      first.fill.style.width === '25%',
    first && first.num.textContent,
  );
  check(
    'screen readers get the bar value once, the visible number is hidden from them',
    !!first &&
      first.bar.attrs.role === 'progressbar' &&
      first.bar.attrs['aria-valuenow'] === '25' &&
      first.bar.attrs['aria-valuemin'] === '0' &&
      first.bar.attrs['aria-valuemax'] === '100' &&
      first.num.attrs['aria-hidden'] === 'true',
  );
  check(
    'the note text is kept above the bar',
    note.textContent === 'cs.dl_zipping(ten=Tai lieu,so=4,mb=0.2)',
    note.textContent,
  );

  pg.server.done = 133333;
  await tickAndSettle(pg);
  check(
    'the bar tracks the count, rounding down',
    progressParts(note).num.textContent === '66%' &&
      progressParts(note).fill.style.width === '66%' &&
      note.kids.length === 1,
    progressParts(note).num.textContent,
  );
  pg.server.done = 90 * 1000;
  await tickAndSettle(pg);
  check('a lower count never moves the number back', progressParts(note).num.textContent === '66%');
  pg.server.done = null;
  await tickAndSettle(pg);
  check(
    'once the count disappears (zip finished) the last number is kept',
    progressParts(note).num.textContent === '66%',
  );
  pg.server.done = 999 * 1000;
  await tickAndSettle(pg);
  check(
    'a folder that grew after measuring is capped at 100%',
    progressParts(note).num.textContent === '100%' &&
      progressParts(note).bar.attrs['aria-valuenow'] === '100',
  );
  const questionsSoFar = pg.win.asked.length;
  pg.setCookies(FD.cookieName(token) + '=1');
  await tickAndSettle(pg);
  check(
    'the download starting removes the note and ends the polling',
    !pg.nodes.dlNote && pg.win.asked.length === questionsSoFar,
  );
  await tickAndSettle(pg);
  check('no more questions afterwards', pg.win.asked.length === questionsSoFar);

  pg = makePage({ probe: folder, progressThrows: true });
  await FD.start(pg.args());
  await tickAndSettle(pg);
  await tickAndSettle(pg);
  check(
    'a failed progress question stays quiet and is retried on the next tick',
    pg.win.asked.length === 2 &&
      !!pg.nodes.dlNote &&
      progressParts(pg.nodes.dlNote) === null &&
      pg.win.alerts.length === 0,
  );
  pg.nodes.dlNote.onclick();

  let answerSlowQuestion;
  const slowGate = new Promise((resolve) => {
    answerSlowQuestion = resolve;
  });
  pg = makePage({ probe: folder, progressHold: slowGate });
  await FD.start(pg.args());
  pg.server.done = 100 * 1000;
  pg.tick();
  pg.tick();
  pg.tick();
  check('while one question is pending no second one is sent', pg.win.asked.length === 1);
  const dismissed = pg.nodes.dlNote;
  dismissed.onclick();
  answerSlowQuestion();
  await pg.settle();
  check('a late answer for a dismissed note draws nothing', progressParts(dismissed) === null);

  pg = makePage({ probe: { ok: true, files: 3, bytes: 0 } });
  await FD.start(pg.args());
  await tickAndSettle(pg);
  check(
    'zero total bytes gives no baseline, so progress is never asked',
    pg.win.asked.length === 0 && !!pg.nodes.dlNote,
  );
  pg.nodes.dlNote.onclick();

  check(
    'the CSS puts the bar under the text, number at its right end',
    /\.mp-toast\.dl-note \{[^}]*display: grid;/.test(consoleCss) &&
      /\.dl-note \.dl-prog \{[^}]*grid-column: 1 \/ -1;[^}]*display: flex;/.test(consoleCss) &&
      /\.dl-note \.dl-bar \{[^}]*flex: 1;/.test(consoleCss) &&
      /\.dl-note \.dl-bar i \{[^}]*transition: width/.test(consoleCss),
  );
  const mainPy = readRepoFile('server/main.py');
  check(
    'the same server route answers the progress question',
    /progress: int = Query\(0\)/.test(mainPy) &&
      /done = _ZIP_DONE\.get\(t\)[^\n]*\n\s*return \{"done": done\}/.test(mainPy),
  );
}

(async () => {
  await partNormalRun();
  partCookieAndHelpers();
  await partEarlyEndings();
  await partDoubleTap();
  await partTimeouts();
  const consoleCss = partWiring();
  await partProgress(consoleCss);

  console.log(failures ? '\n' + failures + ' FAILED' : '\nALL PASS');
  process.exit(failures ? 1 : 0);
})();
