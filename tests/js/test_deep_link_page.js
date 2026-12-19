/* `#p=<page id>` opens a page of the dashboard.

       node tests/js/test_deep_link_page.js

   Previously only `#open=<vault path>` and `#cs=<spec>` were read, and only once at load. Five modules
   fell back to `location.hash = "#kanban"` (or "#mcp", "#" + id) when the Alpine nav store was not
   ready yet; that looked like a route but did nothing. Now `#p=<id>` is read at load beside the other
   two, a `hashchange` listener handles all three while the tab stays open, and those fallbacks write
   `#p=<id>`.

   console.js's deepLinkPage and runDeepLink run for real inside a vm; everything else is read from
   the source. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const readDashboard = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const consoleJs = readDashboard('console.js');

const failed = [];
function check(label, passed, detail) {
  const note = !passed && detail !== undefined ? '  ' + JSON.stringify(detail) : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- 1. deepLinkPage: which hash names which page ----------
const railItemsSource = (/const RAIL_ITEMS = \[([\s\S]*?)\]\.map\(/.exec(consoleJs) || [])[1];
const mergedPagesSource = (/const TRANG_GOP = (\{[^}]*\});/.exec(consoleJs) || [])[1];
const pageFnStart = consoleJs.search(/\tfunction deepLinkPage\(\w+\) \{/);
const pageFnSource =
  pageFnStart < 0
    ? ''
    : consoleJs.slice(pageFnStart, consoleJs.indexOf('\n\t}\n', pageFnStart) + 3);
check(
  'console.js has RAIL_ITEMS, TRANG_GOP and deepLinkPage',
  !!(railItemsSource && mergedPagesSource && pageFnSource),
);

const railIds = vm.runInNewContext('[' + railItemsSource + ']');
const pageSandbox = vm.createContext({
  RAIL_BY_ID: Object.fromEntries(railIds.map((id) => [id, { id }])),
});
vm.runInContext(
  'const TRANG_GOP = ' +
    mergedPagesSource +
    ';\n' +
    pageFnSource +
    '\nthis.deepLinkPage = deepLinkPage;',
  pageSandbox,
);
const pageFor = pageSandbox.deepLinkPage;
const allEmpty = (...hashes) => hashes.every((hash) => pageFor(hash) === '');

check(
  'CANARY: #p=tasks opens the Tasks page',
  pageFor('#p=tasks') === 'tasks',
  pageFor('#p=tasks'),
);
check(
  'every rail page id resolves',
  railIds.every((id) => pageFor('#p=' + id) === id),
);
check('a hidden page (coding) still resolves', pageFor('#p=coding') === 'coding');
check(
  'old ids that moved still resolve (navigateTo forwards them)',
  ['kanban', 'selfimprove', 'agents'].every((id) => pageFor('#p=' + id) === id),
);
check('ids match regardless of case', pageFor('#p=Tasks') === 'tasks');
check('an unknown id is quietly ignored', allEmpty('#p=nope', '#p='));
check(
  'CANARY: Object prototype keys are not pages',
  allEmpty('#p=constructor', '#p=__proto__', '#p=toString'),
);
check(
  'a hash that is not #p=: nothing',
  allEmpty('#tasks', '', null, '#open=wiki%2Fa.md', '#cs=agent:x'),
);
check(
  'trailing junk after the id is not a page',
  allEmpty('#p=tasks/x', '#p=tasks?x=1', '#p=tasks&b=1'),
);

// ---------- 2. runDeepLink: one handler for load and for hashchange ----------
const bootSource = consoleJs.slice(consoleJs.indexOf('function boot()'));
const handlerStart = bootSource.indexOf('\t\tlet deepHashDone = null;');
const handlerEnd = bootSource.indexOf('\n\t\t};\n', handlerStart);
const handlerSource =
  handlerStart < 0 || handlerEnd < 0 ? '' : bootSource.slice(handlerStart, handlerEnd + 5);
check('boot() defines runDeepLink', !!handlerSource);
check(
  'CANARY: a hashchange listener runs it while the tab is open',
  /window\.addEventListener\(['"]hashchange['"], runDeepLink\);/.test(bootSource),
);
check(
  'the load-time read uses the same handler, after settings',
  /freshSettings\(\)\.then\([\s\S]*?\n\t{3}runDeepLink\(\);\n\t{2}\}\);/.test(bootSource),
);
check(
  'the old one-off load read is gone (no second copy of the rules)',
  (bootSource.match(/\/\^#open=\(\.\+\)\$\//g) || []).length === 1,
);

const actions = [];
const handlerSandbox = vm.createContext({
  location: { hash: '' },
  deepLinkPage: pageFor,
  openVaultPath: (vaultPath) => actions.push('open:' + vaultPath),
  moCongSu: (spec) => actions.push('cs:' + spec),
  Alpine: {
    store: (name) => (name === 'nav' ? { go: (id) => actions.push('go:' + id) } : null),
  },
});
vm.runInContext(handlerSource + '\nthis.runDeepLink = runDeepLink;', handlerSandbox);

// Set the hash, run the handler once, and return what it did.
function follow(hash) {
  actions.length = 0;
  handlerSandbox.location.hash = hash;
  handlerSandbox.runDeepLink();
  return actions.slice();
}
const did = (hash, expected) => JSON.stringify(follow(hash)) === JSON.stringify(expected);

check("#p=tasks -> nav.go('tasks')", did('#p=tasks', ['go:tasks']), actions);
check(
  '#open= still goes through openVaultPath, decoded',
  did('#open=wiki%2Fa%20b.md', ['open:wiki/a b.md']),
  actions,
);
check(
  '#cs= still opens the partner chat, decoded',
  did('#cs=agent%3Aviet-bai', ['cs:agent:viet-bai']),
  actions,
);
check('an unknown page does nothing', follow('#p=nope').length === 0);
check('an ordinary heading anchor does nothing', follow('#muc-2').length === 0);
check('a broken %-escape does nothing and does not throw', follow('#open=%E0%A4%A').length === 0);

follow('#p=mcp');
actions.length = 0;
handlerSandbox.runDeepLink();
check(
  'CANARY: the same hash is handled only once (load read racing a hashchange)',
  actions.length === 0,
  actions,
);
check(
  'returning to an earlier hash handles it again',
  did('#p=tasks', ['go:tasks']) && did('#p=mcp', ['go:mcp']),
);
check(
  'the handler never writes the hash itself (no loop with the #p= fallbacks)',
  !/location\.hash\s*=/.test(handlerSource) && !/history\.(push|replace)State/.test(handlerSource),
);

// ---------- 3. the other modules' fallbacks now write a hash that works ----------
const fallbacks = {
  'background-strip.js': "location.hash = '#p=kanban'",
  'chat-viec.js': "location.hash = '#p=' + page",
  'composer-plus.js': "location.hash = '#p=' + id",
  'teams.js': "location.hash = '#p=mcp'",
  'github-connect.js': "location.hash = '#p=mcp'",
};
for (const [file, expectedLine] of Object.entries(fallbacks)) {
  const source = readDashboard(file);
  check(file + ': the nav-store fallback writes #p=', source.includes(expectedLine));
  check(
    file + ': no bare page hash remains (#kanban, #mcp, "#" + id)',
    !/location\.hash = ["']#(?!p=)/.test(source),
  );
}

console.log('');
if (failed.length) {
  console.log(failed.length + ' FAILED: ' + failed.join(', '));
  process.exit(1);
}
console.log('OK - test_deep_link_page: all pass');
