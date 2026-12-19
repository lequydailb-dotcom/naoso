/* The VAULT panel's search by NAME must ask the server once instead of walking the whole vault
   from the browser.

       node tests/js/test_vault_tim_ten_qua_server.js

   The bug: even after the md scanning fix, searching in this panel stayed slow, while the search on
   the Files page came back almost at once.

   The two search boxes took completely different roads:
     - Files page: a single `/files/search` call, the server walks the tree once. Fast.
     - VAULT panel (left column): `_vtBuildIndex`, i.e. the browser crawls every folder with its own
       `/files/list` request, one after another inside a while loop. On a dev machine the round trip
       is close to zero so nobody noticed; on a VPS each request costs a hundred milliseconds or so,
       and a vault with a hundred folders means tens of seconds of blank screen.

   This test does not grep the code (the first version did, and it stayed green even with the fetch
   branch disabled). It cuts `_vtNameSearch` verbatim out of console.js and RUNS it against a fake
   fetch, counting which road was taken:
     1. Server answers         -> exactly ONE /files/search request, never a crawl.
     2. Old server without it  -> (404) falls back to crawling instead of failing silently. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');
const consoleJs = readRepo('dashboard/console.js');
const indexHtml = readRepo('dashboard/index.html');
// console.js no longer hard-codes its Vietnamese text; it calls `window.t("key")`. The harness below
// loads the real vi.json as its dictionary, so the "says nothing was found" check covers both halves:
// the code asks for the right key AND that key carries the right sentence.
const viDictionary = JSON.parse(readRepo('dashboard/i18n/vi.json'));

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- cut the function out of the source ----------
const nameSearchSource = (consoleJs.match(
  /\n\tasync function _vtNameSearch\(\w+\)[\s\S]*?\n\t\}\n/,
) || [''])[0];
check('_vtNameSearch extracted from console.js', nameSearchSource.length > 0);

// A trimmed copy of `t()` from dashboard/i18n/index.js: look the key up in vi.json and fill {name}
// slots. A missing key comes back as the key itself, like the real one, so a mistyped key in
// console.js shows up in the checks below instead of passing quietly.
function translate(key, vars) {
  const text = viDictionary[String(key || '')];
  if (text == null) return String(key || '');
  return String(text).replace(/\{(\w+)\}/g, (slot, name) =>
    vars && vars[name] != null ? String(vars[name]) : slot,
  );
}

// The smallest surroundings the function actually touches. A crawl is logged as "CRAWL" in the same
// list as the fetched URLs, so both roads can be compared from one record.
const HARNESS = `
  const window = { t: translate };
  const resultBox = { innerHTML: "" };
  const document = { getElementById: () => resultBox };
  const fbrain = () => "Brain Default";
  const esc = (value) => String(value == null ? "" : value);
  const _vtNoAccent = (value) => String(value || "").toLowerCase();
  let drawn = null;
  const _vtRenderResults = (_box, list) => { drawn = list; };
  const _vtBuildIndex = async () => {
    record.push("CRAWL");
    return [{ name: "KPI Funnel.md", ext: ".md", path: "00 - Dashboard/KPI Funnel.md", dir: "00 - Dashboard" }];
  };
`;
const EXPORTS = '\n return { search: _vtNameSearch, drawn: () => drawn, box: () => resultBox };';

function runWith(fakeFetch) {
  const record = [];
  const countingFetch = async (url, ...rest) => {
    record.push(String(url));
    return fakeFetch(url, ...rest);
  };
  const build = new Function('record', 'fetch', 'translate', HARNESS + nameSearchSource + EXPORTS);
  return { record, ...build(record, countingFetch, translate) };
}

const answerWith =
  (body, status = 200) =>
  async () => ({
    ok: status === 200,
    status,
    json: async () => body,
  });
const fetchedUrls = (record) => record.filter((entry) => entry !== 'CRAWL');

(async () => {
  // ---------- 1. the server answers ----------
  const found = runWith(
    answerWith({
      items: [
        {
          name: 'KPI Funnel Webinar.md',
          ext: '.md',
          path: '00 - Dashboard/KPI Funnel Webinar.md',
          snippet: '',
          line: 0,
          match: 'name',
        },
      ],
    }),
  );
  await found.search('KPI Funnel Webinar Tripwir');
  const urls = fetchedUrls(found.record);
  const searchUrl = urls[0] || '';
  check(
    'server answers: the vault is NOT crawled (this is the whole bug)',
    !found.record.includes('CRAWL'),
    found.record,
  );
  check('and exactly ONE request goes out', urls.length === 1, urls.length);
  check(
    'that request is /files/search',
    urls[0] && urls[0].indexOf('/files/search?') === 0,
    urls[0],
  );
  check('it asks for mode=name', /mode=name/.test(searchUrl));
  check('the folder tree asks for folders too', /include_dirs=true/.test(searchUrl));
  check(
    'brain and limit are attached',
    /brain=Brain%20Default/.test(searchUrl) && /limit=\d+/.test(searchUrl),
    urls[0],
  );
  const results = found.drawn() || [];

  const folderHit = runWith(
    answerWith({ items: [{ name: 'Tài liệu', path: 'brain/Tài liệu', type: 'dir', ext: '' }] }),
  );
  await folderHit.search('tai lieu');
  check(
    'folder type is kept so it opens the tree, not the editor',
    folderHit.drawn()[0].type === 'dir',
  );

  const first = results[0];
  check(
    'draws exactly what the server returned',
    results.length === 1 && first.name === 'KPI Funnel Webinar.md',
    results,
  );
  check(
    'server path kept as is (the convention openNote relies on)',
    first && first.path === '00 - Dashboard/KPI Funnel Webinar.md',
    first && first.path,
  );
  check(
    'parent folder worked out to show under the name',
    first && first.dir === '00 - Dashboard',
    first && first.dir,
  );

  // ---------- 2. an OLD server without the endpoint: fall back to crawling ----------
  const oldServer = runWith(answerWith({}, 404));
  await oldServer.search('KPI');
  check(
    'server 404: falls back to the old crawl instead of failing silently',
    oldServer.record.includes('CRAWL'),
    oldServer.record,
  );
  check('and still produces a result', (oldServer.drawn() || []).length === 1, oldServer.drawn());

  // ---------- 3. the network drops mid-way: still a way back ----------
  const offline = runWith(async () => {
    throw new Error('network down');
  });
  await offline.search('KPI');
  check(
    'fetch throws: still falls back to the crawl',
    offline.record.includes('CRAWL'),
    offline.record,
  );

  // ---------- 4. nothing found: say so, do not draw an empty list ----------
  const empty = runWith(answerWith({ items: [] }));
  await empty.search('khongcogi');
  check('nothing found: no extra crawl', !empty.record.includes('CRAWL'), empty.record);
  check(
    'and says plainly that nothing was found',
    /Không thấy note nào/.test(empty.box().innerHTML),
    empty.box().innerHTML,
  );

  // ---------- the "Content" box is untouched ----------
  check(
    'search by CONTENT still calls /files/search as before',
    /async function _vtSearchContent[\s\S]{0,600}\/files\/search\?brain=/.test(consoleJs),
  );
  check(
    '_vtBuildIndex is still in the file (needed when an old server 404s)',
    /async function _vtBuildIndex\(\)/.test(consoleJs),
  );

  // ---------- cache-bust ----------
  const assetVersion = (file) => {
    const pattern = new RegExp(file.replace(/\./g, '\\.') + '\\?v=(\\d+)');
    return Number((indexHtml.match(pattern) || [])[1] || 0);
  };
  check(
    'console.js ?v= was bumped (>= 121)',
    assetVersion('console.js') >= 121,
    assetVersion('console.js'),
  );

  console.log();
  if (failed.length) {
    console.log('THAT BAI ' + failed.length + ': ' + failed.join(', '));
    process.exit(1);
  }
  console.log('OK - test_vault_tim_ten_qua_server: tat ca pass');
})();
