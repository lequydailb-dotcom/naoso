// The Claude Code card: Connect Claude has to work on every kind of machine.
//
//     node tests/js/test_claude_signin_windows.js
//
// Where this came from: the owner's screenshot showed "Not signed in" and, under Connect Claude,
// "This machine cannot get the token automatically". The card decided on Connect Claude from
// `auth_token_auto`, a field /claude/status never sends, so Windows (which has no pseudo-terminal)
// got a `setup-token` button that could only fail. These checks press the real buttons:
//   1. on Windows, Connect Claude is the full `claude auth login`, and Paste a token is one more
//      button away;
//   2. a Claude Code too old to sign in shows an amber row, and the wait says it is updating;
//   3. when step 1 of Connect Claude fails on Linux, "Use a token instead" is offered.
//
// Same harness idea as test_claude_login_then_token.js: the REAL card functions from console.js
// run inside a vm against a small fake DOM.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.resolve(__dirname, '..', '..');
const readDashboard = (...parts) => fs.readFileSync(path.join(ROOT, 'dashboard', ...parts), 'utf8');
const SRC = readDashboard('console.js');
const VI = JSON.parse(readDashboard('i18n', 'vi.json'));
const EN = JSON.parse(readDashboard('i18n', 'en.json'));

const failures = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failures.push(label);
}

// Cut one tab-indented function out of console.js, from its header to its closing brace.
function functionSource(header) {
  const start = SRC.indexOf(header);
  if (start === -1) return '';
  return SRC.slice(start, SRC.indexOf('\n\t}\n', start) + 4);
}

// CLAUDE_FLOWS and the helpers after it, up to the end of startClaudeToken.
function flowsSource() {
  const start = SRC.indexOf('\tconst CLAUDE_FLOWS');
  if (start < 0) return '';
  const lastFunction = SRC.indexOf('async function startClaudeToken', start);
  return SRC.slice(start, SRC.indexOf('\n\t}\n', lastFunction) + 4);
}

const cardParts = {
  refresh: functionSource('async function refreshClaudeCard('),
  update: functionSource('function veCapNhatClaude('),
  tokenBox: functionSource('function claudeTokenBox('),
  bindToken: functionSource('function bindClaudeToken('),
  flows: flowsSource(),
};
check(
  "the card's functions are in console.js",
  !!(
    cardParts.refresh &&
    cardParts.update &&
    cardParts.tokenBox &&
    cardParts.bindToken &&
    cardParts.flows
  ),
);

// A fake DOM with one node per id and per data- attribute, recreated on every render.
// Like a browser, setting innerHTML discards what the node held before: whatever its own earlier
// render created, and whatever a render created after the node's own id (the card nests its
// markup that way).
function buildFakeDom() {
  const byId = {};
  const byAttr = {};
  const origin = new Map(); // node -> [html of the render that made it, offset in that html]

  function forgetChildrenOf(parent) {
    for (const registry of [byId, byAttr]) {
      for (const [key, candidate] of Object.entries(registry)) {
        if (!origin.has(candidate)) continue; // the page's own nodes, there before the card
        const [html, offset] = origin.get(candidate);
        const parentAt = html.indexOf('id="' + parent.id + '"');
        if (html === parent._html || (parentAt >= 0 && offset > parentAt)) delete registry[key];
      }
    }
  }

  function register(registry, key, html, offset) {
    registry[key] = createNode(key);
    origin.set(registry[key], [html, offset]);
  }

  function createNode(id) {
    return {
      id,
      className: '',
      textContent: '',
      value: '',
      disabled: false,
      hidden: false,
      onclick: null,
      style: {},
      isConnected: true,
      _html: '',
      get innerHTML() {
        return this._html;
      },
      set innerHTML(markup) {
        forgetChildrenOf(this);
        const html = String(markup);
        this._html = html;
        for (const hit of html.matchAll(/id="([^"]+)"/g)) register(byId, hit[1], html, hit.index);
        for (const hit of html.matchAll(/(data-[a-z-]+)="/g)) {
          register(byAttr, hit[1], html, hit.index);
        }
      },
      querySelector(selector) {
        if (selector.startsWith('#')) return byId[selector.slice(1)] || null;
        const attr = /^\[(data-[a-z-]+)\]$/.exec(selector);
        return attr ? byAttr[attr[1]] || null : null;
      },
      closest() {
        return null;
      },
      addEventListener() {},
      focus() {},
      insertAdjacentHTML(where, markup) {
        this.innerHTML = this._html + markup;
      },
    };
  }

  const el = createNode('page');
  for (const id of ['cliStatus', 'cliAction', 'cliUpd']) byId[id] = createNode(id);
  return { el, byId, byAttr };
}

// Run the card code in a sandbox whose fetch answers from `answers` (keyed by path, no query).
function bootCard(answers) {
  const calls = { fetch: [], render: 0 };
  const sandbox = {
    t: (key, vars) => key + (vars ? JSON.stringify(vars) : ''),
    esc: (text) => String(text == null ? '' : text),
    // Key boxes are masked text inputs; take the real attribute string from console.js.
    SECRET_ATTRS: (SRC.match(/const SECRET_ATTRS = '([^']+)'/) || [])[1],
    safeHref: (url) => url,
    Icons: { warn: (text) => 'WARN:' + text },
    CHECK_ICON: '',
    LOC: () => 'en-US',
    infoBtn: () => '<button class="info-i"></button>',
    infoBody: (html) => '<div class="info-body">' + html + '</div>',
    renderModelsCloudTab: () => {
      calls.render++;
    },
    takeAcctName: () => '',
    savePlanName: async () => {},
    ic: (name) => '<svg data-ic="' + name + '"></svg>',
    acctNameTag: () => '',
    acctLine: () => '',
    acctNameField: () => '',
    saveSetting: async () => ({ ok: true }),
    setTimeout: () => 0,
    clearTimeout: () => {},
    window: { addEventListener() {}, removeEventListener() {} },
    document: { hidden: false, addEventListener() {}, removeEventListener() {} },
    FormData: class {
      append(key, value) {
        this[key] = value;
      }
    },
    fetch: async (url) => {
      calls.fetch.push(url);
      const answer = answers[url.split('?')[0]];
      const body = () => (typeof answer === 'function' ? answer() : answer || { ok: true });
      return { json: async () => body() };
    },
  };
  vm.createContext(sandbox);
  const program = [
    cardParts.update,
    cardParts.tokenBox,
    cardParts.bindToken,
    cardParts.flows,
    cardParts.refresh,
  ].join('\n');
  vm.runInContext(
    program + '\nthis.refreshClaudeCard = refreshClaudeCard; this.CLAUDE_FLOWS = CLAUDE_FLOWS;',
    sandbox,
  );
  return { ctx: sandbox, calls };
}

// Boot the card, draw it once into a fresh fake DOM, and return both.
async function renderCard(answers) {
  const card = bootCard(answers);
  const dom = buildFakeDom();
  await card.ctx.refreshClaudeCard(dom.el);
  return { ...card, ...dom };
}

const SIGN_IN_LINK = { ok: true, url: 'https://claude.ai/oauth/authorize?x=1' };
const nextTurn = () => new Promise((resolve) => setImmediate(resolve));
async function settle() {
  for (let round = 0; round < 5; round++) await nextTurn();
}
async function press(button) {
  await button.onclick();
  await settle();
}

const WINDOWS_STATUS = {
  connected: false,
  auth_mode: 'subscription',
  auth_token_auto: false,
  auth_login_first: false,
  cap_nhat: {},
};
const LINUX_STATUS = { ...WINDOWS_STATUS, auth_token_auto: true, auth_login_first: true };

async function windowsCases() {
  {
    const { calls, byId, byAttr } = await renderCard({
      '/claude/status': WINDOWS_STATUS,
      '/claude/login-start': SIGN_IN_LINK,
      '/claude/login-code': { ok: true },
    });
    const actionHtml = byId.cliAction.innerHTML;
    check(
      'CANARY: Windows still has Connect Claude',
      !!byAttr['data-tok-get'] && actionHtml.includes('models.tok_connect'),
    );
    check('and Paste a token as its own button', !!byAttr['data-tok-paste']);
    check(
      'the paste box stays folded until that button is pressed',
      /id="cliTokPaste" hidden/.test(actionHtml),
    );
    check(
      'the (i) gives the steps for this machine',
      actionHtml.includes('models.tok_info_manual') &&
        !actionHtml.includes('models.tok_info_manual_on') &&
        !actionHtml.includes('models.tok_info"'),
    );

    await press(byAttr['data-tok-get']);
    check(
      'CANARY: Connect Claude on Windows starts `claude auth login`, not setup-token',
      calls.fetch.includes('/claude/login-start') && !calls.fetch.includes('/claude/token/start'),
      calls.fetch.join(','),
    );
    const stepHtml = byId.cliTok.innerHTML;
    check(
      'its step names the claude.ai connectors, with no step 1 of 2',
      stepHtml.includes('models.conn_s1_first') && !stepHtml.includes('models.tok_step1'),
    );

    byId.cliTokCode.value = 'code-1';
    await press(byId.cliTokCodeBtn);
    check(
      'the code finishes the sign-in, no token step after it',
      calls.fetch.includes('/claude/login-code') &&
        !calls.fetch.includes('/claude/token/start') &&
        calls.render === 1,
    );
  }
  {
    const { byId, byAttr } = await renderCard({
      '/claude/status': { ...WINDOWS_STATUS, connected: true },
    });
    check(
      'Windows, signed in, no token: Paste a token, no setup-token button',
      !!byAttr['data-tok-paste'] && !byAttr['data-tok-get'],
    );
    check(
      'its (i) does not say to click Connect Claude (there is no such button here)',
      byId.cliAction.innerHTML.includes('models.tok_info_manual_on'),
    );
  }
  {
    const { byAttr } = await renderCard({
      '/claude/status': {
        ...WINDOWS_STATUS,
        auth_mode: 'token',
        auth_token: { set: true, tail: 'Q9zK' },
        auth_connectors: false,
      },
    });
    check(
      'Windows, token saved: a new token is pasted (no Get a new token that cannot run)',
      !!byAttr['data-tok-paste'] && !byAttr['data-tok-get'],
    );
  }
}

// A Claude Code too old to sign in is updated in the background while the card polls.
async function outdatedCliCases() {
  {
    let startCalls = 0;
    let messageDuringWait = '';
    const live = {};
    const card = bootCard({
      '/claude/status': {
        ...WINDOWS_STATUS,
        auth_token_auto: true,
        auth_login_first: true,
        cli_outdated: true,
        cli_version: '2.1.40',
      },
      '/claude/login-start': () => {
        startCalls++;
        if (startCalls < 3)
          return { ok: false, updating: true, version: '2.1.40', error: 'updating' };
        messageDuringWait = live.message && live.message.textContent;
        return { ...SIGN_IN_LINK, cli_updated: { from: '2.1.40', to: '2.1.332' } };
      },
    });
    // Only the 4 s retry timer fires, and it fires straight away.
    const retryDelays = [];
    card.ctx.setTimeout = (callback, ms) => {
      if (ms === 4000) {
        retryDelays.push(ms);
        callback();
      }
      return 1;
    };
    const { el, byId, byAttr } = buildFakeDom();
    await card.ctx.refreshClaudeCard(el);
    check(
      'CANARY: the gate shows the old version in an amber row',
      /prov-tok-row warn[\s\S]*models\.cc_old\{"v":"2\.1\.40"\}/.test(byId.cliAction.innerHTML),
      byId.cliAction.innerHTML,
    );
    live.message = byId.cliTokMsg;
    await press(byAttr['data-tok-get']);
    check(
      'CANARY: while it updates, the card asks again every 4 s instead of holding one long request',
      startCalls === 3 && retryDelays.length === 2,
      JSON.stringify({ n: startCalls, waits: retryDelays }),
    );
    check(
      'and says Claude Code is being updated first',
      /models\.cc_upd_first/.test(messageDuringWait || ''),
      messageDuringWait,
    );
    const stepHtml = byId.cliTok.innerHTML;
    check(
      'the sign-in step then says the update is done',
      stepHtml.includes('models.cc_upd_signin') &&
        stepHtml.includes('2.1.332') &&
        card.calls.fetch.includes('/claude/login-start'),
    );
  }
  {
    const { byId } = await renderCard({
      '/claude/status': { ...WINDOWS_STATUS, auth_token_auto: true, auth_login_first: true },
    });
    check(
      'a recent Claude Code: no amber row',
      !byId.cliAction.innerHTML.includes('models.cc_old'),
    );
  }
}

// When step 1 fails on Linux, the token route is offered as the way out.
async function linuxFallbackCases() {
  {
    const { calls, byId, byAttr } = await renderCard({
      '/claude/status': LINUX_STATUS,
      '/claude/login-start': { ok: false, error: 'no link' },
      '/claude/token/start': SIGN_IN_LINK,
    });
    await press(byAttr['data-tok-get']);
    const messageHtml = byId.cliTokMsg.innerHTML || '';
    check('a step 1 that cannot start says why', /WARN:no link/.test(messageHtml));
    check(
      'CANARY: and offers Use a token instead',
      !!byAttr['data-tok-skip'] && byId.cliTokMsg.innerHTML.includes('models.tok_skip'),
    );
    await press(byAttr['data-tok-skip']);
    check(
      'which runs setup-token alone (no step header)',
      calls.fetch.includes('/claude/token/start') &&
        !byId.cliTok.innerHTML.includes('models.tok_step'),
    );
  }
  {
    const { byId, byAttr } = await renderCard({
      '/claude/status': LINUX_STATUS,
      '/claude/login-start': { ok: false, outdated: true, error: 'too old' },
    });
    await press(byAttr['data-tok-get']);
    check(
      'a CLI too old for `claude auth login` still gets the token detour (setup-token works on it)',
      /WARN:too old/.test(byId.cliTokMsg.innerHTML || '') && !!byAttr['data-tok-skip'],
    );
  }
  {
    const card = bootCard({
      '/claude/status': LINUX_STATUS,
      '/claude/login-start': SIGN_IN_LINK,
      '/claude/login-poll': { ended: true, error: 'ended' },
      '/claude/token/start': SIGN_IN_LINK,
    });
    // Keep the poll timer so the test can fire it by hand.
    card.ctx.setTimeout = (callback) => {
      card.ctx._next = callback;
      return 1;
    };
    const { el, byId, byAttr } = buildFakeDom();
    await card.ctx.refreshClaudeCard(el);
    await press(byAttr['data-tok-get']);
    await card.ctx._next();
    await settle();
    check(
      'a step 1 that ended says why and offers the token',
      /WARN:ended/.test(byId.cliTokMsg2.innerHTML || '') && !!byAttr['data-tok-skip'],
    );
    await press(byAttr['data-tok-skip']);
    check(
      'Use a token instead starts setup-token',
      card.calls.fetch.includes('/claude/token/start'),
    );
  }
  {
    const { byId, byAttr } = await renderCard({
      '/claude/status': LINUX_STATUS,
      '/claude/login-start': SIGN_IN_LINK,
      '/claude/login-code': { ok: false, error: 'bad' },
    });
    await press(byAttr['data-tok-get']);
    byId.cliTokCode.value = 'x';
    await press(byId.cliTokCodeBtn);
    check(
      'a refused step 1 code: a new link, and the token as the other way',
      !!byAttr['data-tok-again'] && !!byAttr['data-tok-skip'],
    );
  }
  {
    const { byAttr } = await renderCard({
      '/claude/status': { ...LINUX_STATUS, auth_login_first: false },
      '/claude/token/start': { ok: false, error: 'x' },
    });
    await press(byAttr['data-tok-get']);
    check("the token's own failure has no token detour", !byAttr['data-tok-skip']);
  }
}

// Signing in an extra account must poll through the update too, not sit on one 60 s request.
function extraAccountCase() {
  const start = SRC.indexOf('async function planLogin(');
  const planLoginBody = start < 0 ? '' : SRC.slice(start, SRC.indexOf('\n\t\t}\n', start));
  check(
    'the extra-account sheet asks again while Claude Code updates',
    /for \(;;\) \{[\s\S]*\/plan-accounts\/login-start[\s\S]*r\.updating[\s\S]*setTimeout\(\w+, 4000\)/.test(
      planLoginBody,
    ),
  );
}

function stringCases() {
  const newKeys = [
    'models.tok_info_manual',
    'models.tok_info_manual_on',
    'models.cc_old',
    'models.cc_upd_first',
    'models.cc_upd_signin',
    'models.tok_skip',
  ];
  const shortKeys = [
    'models.cc_old',
    'models.cc_upd_first',
    'models.cc_upd_signin',
    'models.tok_skip',
  ];
  const catalogs = { vi: VI, en: EN };
  for (const [lang, strings] of Object.entries(catalogs)) {
    check(
      lang + ': the new lines are translated',
      newKeys.every((key) => strings[key]),
    );
    check(
      lang + ': no em or en dash in them',
      newKeys.every((key) => !/[\u2013\u2014]/.test(strings[key] || '')),
    );
    check(
      lang + ': the lines outside (i) stay short',
      shortKeys.every((key) => (strings[key] || '').length <= 100),
    );
  }
}

(async () => {
  await windowsCases();
  await outdatedCliCases();
  await linuxFallbackCases();
  extraAccountCase();
  stringCases();

  console.log();
  if (failures.length) {
    console.log('FAILED ' + failures.length + ': ' + failures.join(' | '));
    process.exit(1);
  }
  console.log('All passed');
})();
