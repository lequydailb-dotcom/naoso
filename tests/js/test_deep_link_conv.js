/* A `#ht=<id>` link jumps straight to one chat of the Inbox (Hộp thư).

       node tests/js/test_deep_link_conv.js

   Why: a report that lists customers still waiting for a reply needs a button per customer that
   lands on their conversation. The pieces exercised here are deepLinkConv in console.js, the link
   rule in chat-render.js and openFrom in conversations.js. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.join(__dirname, '..', '..');
const dashboardFile = (name) => fs.readFileSync(path.join(repoRoot, 'dashboard', name), 'utf8');
const consoleJs = dashboardFile('console.js');
const chatRenderJs = dashboardFile('chat-render.js');
const conversationsJs = dashboardFile('conversations.js');

const failed = [];
function check(label, passed, detail) {
  const suffix = !passed && detail !== undefined ? '  ' + JSON.stringify(detail) : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// Cut one function out of a source file, from its header to the first closing brace back at
// the header's own indentation.
function sliceFunction(source, header) {
  const start = source.indexOf(header);
  if (start < 0) return '';
  const lineIndent = source.slice(source.lastIndexOf('\n', start) + 1, start).match(/^\s*/)[0];
  const closing = '\n' + lineIndent + header.match(/^\s*/)[0] + '}\n';
  return source.slice(start, source.indexOf(closing, start) + closing.length);
}

// Run a snippet in a fresh sandbox built from `globals`, and return that sandbox.
function runIn(globals, code) {
  vm.createContext(globals);
  vm.runInContext(code, globals);
  return globals;
}

function loadDeepLinkConv() {
  const source = sliceFunction(consoleJs, '\tfunction deepLinkConv(');
  check('deepLinkConv exists in console.js', !!source);
  return runIn({}, source + '\nthis.f = deepLinkConv;').f;
}

function parserCases(parse) {
  check(
    'CANARY: a numeric #ht= value picks a conversation',
    parse('#ht=1') === 1 && parse('#ht=4821') === 4821,
  );
  const rejected = ['#ht=0', '#ht=abc', '#ht=1<img>', '#ht=1&x=2', '#ht='];
  check(
    'zero, words, tags and trailing params give no id',
    rejected.every((hash) => parse(hash) === 0),
  );
  check(
    'hashes for other things do not count',
    parse('#p=conversations') === 0 && parse('#task=k:1') === 0 && parse(null) === 0,
  );
}

// runDeepLink lives inside boot(); lift it out and feed it a #ht= hash.
function routerOpensConversation(parse) {
  const bootBody = consoleJs.slice(consoleJs.indexOf('function boot()'));
  const from = bootBody.indexOf('\t\tlet deepHashDone = null;');
  const routerSource = bootBody.slice(from, bootBody.indexOf('\n\t\t};\n', from) + 5);
  const seen = [];
  const note = (what) => () => seen.push(what);
  runIn(
    {
      location: { hash: '#ht=77' },
      window: { addEventListener() {} },
      openVaultPath: note('open'),
      moCongSu: note('cs'),
      deepLinkPage: () => '',
      deepLinkTask: () => '',
      openTaskLink: note('task'),
      deepLinkConv: parse,
      openConvLink: (id) => seen.push('conv:' + id),
      Alpine: { store: () => ({ go: (id) => seen.push('go:' + id) }) },
    },
    routerSource + '\nrunDeepLink();',
  );
  check('CANARY: runDeepLink routes to the conversation', seen.join() === 'conv:77', seen);
}

// chat-render.js makes [text](#ht=id) an in-app link, only for a plain number.
function chatRenderWiring() {
  check(
    'chat-render emits an nt-ht link for #ht=',
    /class="nt-ht" href="#ht=\$\{inboxMatch\[1\]\}"/.test(chatRenderJs),
  );
  check(
    'clicking it goes through NaotaOpenConv',
    /a\.nt-ht[\s\S]{0,400}NaotaOpenConv/.test(chatRenderJs),
  );
  check(
    'NaotaOpenConv is published by console.js',
    /window\.NaotaOpenConv = openConvLink/.test(consoleJs),
  );
}

// openFrom({conv}) should select that chat and drop every leftover filter.
function inboxSelectsConversation() {
  const openFromSource = sliceFunction(conversationsJs, '\tfunction openFrom(options) {');
  const sandbox = {
    TABS: ['inbox', 'bot'],
    normalizeTab: (tab) => tab,
    document: { body: { contains: () => false } },
    went: '',
  };
  const alpine = { store: () => ({ go: (page) => (sandbox.went = page) }) };
  sandbox.Alpine = alpine;
  sandbox.window = { Alpine: alpine };
  const moduleState = [
    'var _pendingOpen = null;',
    'var _chon = 0;',
    'var _msgs = [1];',
    'var _conv = {};',
    "var _threadSig = 'x';",
    "var _headSig = 'x';",
    "var _tab = '';",
    'var _host = null;',
  ].join('\n');
  const probe =
    "\nopenFrom({tab:'inbox', conv: 42});" +
    ' this.r = {chon:_chon, cho:_pendingOpen, msgs:_msgs.length, conv:_conv, tab:_tab};';
  const state = runIn(sandbox, moduleState + '\n' + openFromSource + probe).r;
  check(
    'CANARY: openFrom lands on that conversation with filters cleared',
    state.chon === 42 &&
      JSON.stringify(state.cho) === '{}' &&
      state.msgs === 0 &&
      state.conv === null &&
      state.tab === 'inbox' &&
      sandbox.went === 'conversations',
    state,
  );
}

async function main() {
  const parse = loadDeepLinkConv();
  parserCases(parse);
  routerOpensConversation(parse);
  chatRenderWiring();
  inboxSelectsConversation();

  if (failed.length) {
    console.log('\n' + failed.length + ' failed');
    process.exit(1);
  }
  console.log('\nall ok');
}

main();
