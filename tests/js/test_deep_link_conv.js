/* `#ht=<id>` opens one conversation of the Inbox (Hộp thư).

       node tests/js/test_deep_link_conv.js

   A report listing customers who wait for an answer should carry a button that opens that
   customer's chat. Runs console.js's deepLinkConv, chat-render.js's link rule and conversations.js's openFrom. */
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '..', '..');
const D = (f) => fs.readFileSync(path.join(ROOT, 'dashboard', f), 'utf8');
const CONSOLE = D('console.js');
const RENDER = D('chat-render.js');
const CONV = D('conversations.js');

const fails = [];
const check = (name, cond, extra) => {
  console.log(
    (cond ? 'ok   ' : 'FAIL ') +
      name +
      (!cond && extra !== undefined ? '  ' + JSON.stringify(extra) : ''),
  );
  if (!cond) fails.push(name);
};
const cut = (src, head) => {
  const a = src.indexOf(head);
  if (a < 0) return '';
  // ends at the first closing brace back at the head's own indentation
  const ind = src.slice(src.lastIndexOf('\n', a) + 1, a).match(/^\s*/)[0] + head.match(/^\s*/)[0];
  const end = '\n' + ind + '}\n';
  return src.slice(a, src.indexOf(end, a) + end.length);
};

(async () => {
  const fnSrc = cut(CONSOLE, '\tfunction deepLinkConv(');
  check('console.js has deepLinkConv', !!fnSrc);
  const ctx = {};
  vm.createContext(ctx);
  vm.runInContext(fnSrc + '\nthis.f = deepLinkConv;', ctx);
  const f = ctx.f;
  check('CANARY: #ht=<number> names a conversation', f('#ht=1') === 1 && f('#ht=4821') === 4821);
  check(
    'zero, letters, markup and extras are ignored',
    f('#ht=0') === 0 &&
      f('#ht=abc') === 0 &&
      f('#ht=1<img>') === 0 &&
      f('#ht=1&x=2') === 0 &&
      f('#ht=') === 0,
  );
  check(
    'other hashes are not conversation links',
    f('#p=conversations') === 0 && f('#task=k:1') === 0 && f(null) === 0,
  );

  // runDeepLink hands a #ht= link to openConvLink
  const bootSrc = CONSOLE.slice(CONSOLE.indexOf('function boot()'));
  const rdStart = bootSrc.indexOf('\t\tlet deepHashDone = null;');
  const rdSrc = bootSrc.slice(rdStart, bootSrc.indexOf('\n\t\t};\n', rdStart) + 5);
  const calls = [];
  const rctx = {
    location: { hash: '#ht=77' },
    window: { addEventListener() {} },
    openVaultPath: () => calls.push('open'),
    moCongSu: () => calls.push('cs'),
    deepLinkPage: () => '',
    deepLinkTask: () => '',
    openTaskLink: () => calls.push('task'),
    deepLinkConv: f,
    openConvLink: (id) => calls.push('conv:' + id),
    Alpine: { store: () => ({ go: (id) => calls.push('go:' + id) }) },
  };
  vm.createContext(rctx);
  vm.runInContext(rdSrc + '\nrunDeepLink();', rctx);
  check('CANARY: runDeepLink opens the conversation', calls.join() === 'conv:77', calls);

  // chat-render.js turns [text](#ht=id) into an in-app link, and only for a plain number
  check(
    'chat-render renders #ht= as a nt-ht link',
    /class="nt-ht" href="#ht=\$\{inboxMatch\[1\]\}"/.test(RENDER),
  );
  check(
    'chat-render click opens it through NaotaOpenConv',
    /a\.nt-ht[\s\S]{0,400}NaotaOpenConv/.test(RENDER),
  );
  check('console.js exposes NaotaOpenConv', /window\.NaotaOpenConv = openConvLink/.test(CONSOLE));

  // conversations.js openFrom with conv: selects that chat and clears the filters
  const moSrc = cut(CONV, '\tfunction openFrom(options) {');
  const c2 = {
    _pendingOpen: null,
    _chon: 0,
    _msgs: [1],
    _conv: {},
    _threadSig: 'x',
    _headSig: 'x',
    _tab: '',
    TABS: ['inbox', 'bot'],
    normalizeTab: (x) => x,
    _host: null,
    document: { body: { contains: () => false } },
    went: '',
  };
  c2.Alpine = {
    store: () => ({
      go(id) {
        c2.went = id;
      },
    }),
  };
  c2.window = { Alpine: c2.Alpine };
  vm.createContext(c2);
  vm.runInContext(
    "var _pendingOpen=this._pendingOpen,_chon=0,_msgs=[1],_conv={},_threadSig='x',_headSig='x',_tab='',_host=null;" +
      moSrc +
      "\nopenFrom({tab:'inbox', conv: 42}); this.r = {chon:_chon, cho:_pendingOpen, msgs:_msgs.length, conv:_conv, tab:_tab};",
    c2,
  );
  check(
    'CANARY: openFrom opens that conversation with no filter left',
    c2.r.chon === 42 &&
      JSON.stringify(c2.r.cho) === '{}' &&
      c2.r.msgs === 0 &&
      c2.r.conv === null &&
      c2.r.tab === 'inbox' &&
      c2.went === 'conversations',
    c2.r,
  );

  if (fails.length) {
    console.log('\n' + fails.length + ' failed');
    process.exit(1);
  }
  console.log('\nall ok');
})();
