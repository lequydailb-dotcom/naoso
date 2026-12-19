// The Claude Code card chains two sign-ins: Connect Claude runs the full sign-in first, then asks
// for the long-lived token as a backup, and keeps both.
//
//     node tests/js/test_claude_login_then_token.js
//
// Why two steps: a setup-token only carries `user:inference`, while the claude.ai connectors need
// the full login, so no single sign-in covers both. Step 1 is `claude auth login`, step 2 is
// `claude setup-token` straight after it, with a Later button. Someone already signed in without
// a token sees an amber row with one button that fetches the token.
//
// How: the real card functions are cut out of console.js, run in a vm against a small fake DOM,
// and driven by pressing their buttons.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const REPO = path.resolve(__dirname, '..', '..');
const readRepoFile = (...parts) => fs.readFileSync(path.join(REPO, ...parts), 'utf8');
const CONSOLE_JS = readRepoFile('dashboard', 'console.js');
const DICTIONARIES = {
  vi: JSON.parse(readRepoFile('dashboard', 'i18n', 'vi.json')),
  en: JSON.parse(readRepoFile('dashboard', 'i18n', 'en.json')),
};

const failed = [];
function check(label, passed, detail) {
  const status = passed ? 'ok   ' : 'FAIL ';
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log(status + label + suffix);
  if (!passed) failed.push(label);
}

// A card function in console.js is indented one tab, so its body ends at the first "\n\t}\n".
const FUNCTION_END = '\n\t}\n';
function sliceUntilClose(start, searchFrom = start) {
  return CONSOLE_JS.slice(start, CONSOLE_JS.indexOf(FUNCTION_END, searchFrom) + 3);
}
function cutFunction(signature) {
  const start = CONSOLE_JS.indexOf(signature);
  return start === -1 ? '' : sliceUntilClose(start);
}
// The flow table and the helpers after it run up to the end of startClaudeToken.
function cutFlowBlock() {
  const start = CONSOLE_JS.indexOf('\tconst CLAUDE_FLOWS');
  if (start < 0) return '';
  return sliceUntilClose(start, CONSOLE_JS.indexOf('async function startClaudeToken', start));
}

const cardSources = {
  updateLine: cutFunction('function veCapNhatClaude('),
  tokenBox: cutFunction('function claudeTokenBox('),
  tokenBind: cutFunction('function bindClaudeToken('),
  flows: cutFlowBlock(),
  refresh: cutFunction('async function refreshClaudeCard('),
};
check("the card's functions are in console.js", Object.values(cardSources).every(Boolean));

/* ---------- fake DOM ----------
 * Every id="..." and every data-... attribute in rendered markup becomes a node that
 * querySelector can find. As in a browser, setting innerHTML again throws away what the old
 * markup created inside the node: nodes from the node's previous render, and nodes that a render
 * placed after the node's own id (the card nests its markup that way). */
function createPage() {
  const byId = {};
  const byAttr = {};
  const birthplace = new Map(); // node -> { html, offset } of the render that created it

  function forgetDescendants(parent) {
    for (const registry of [byId, byAttr]) {
      for (const [key, child] of Object.entries(registry)) {
        const origin = birthplace.get(child);
        if (!origin) continue; // nodes the page had before the card drew anything
        const parentMark = origin.html.indexOf('id="' + parent.id + '"');
        const fromLastRender = origin.html === parent._html;
        const placedInside = parentMark >= 0 && origin.offset > parentMark;
        if (fromLastRender || placedInside) delete registry[key];
      }
    }
  }

  function adopt(registry, key, html, offset) {
    const child = createNode(key);
    registry[key] = child;
    birthplace.set(child, { html, offset });
  }

  function createNode(id) {
    return {
      id,
      _html: '',
      className: '',
      textContent: '',
      value: '',
      style: {},
      disabled: false,
      hidden: false,
      isConnected: true,
      onclick: null,
      get innerHTML() {
        return this._html;
      },
      set innerHTML(markup) {
        forgetDescendants(this);
        const html = String(markup);
        this._html = html;
        for (const found of html.matchAll(/id="([^"]+)"/g))
          adopt(byId, found[1], html, found.index);
        for (const found of html.matchAll(/(data-[a-z-]+)="/g)) {
          adopt(byAttr, found[1], html, found.index);
        }
      },
      insertAdjacentHTML(_where, markup) {
        this.innerHTML = this._html + markup;
      },
      querySelector(selector) {
        if (selector.startsWith('#')) return byId[selector.slice(1)] || null;
        const attrMatch = /^\[(data-[a-z-]+)\]$/.exec(selector);
        if (!attrMatch) return null;
        return byAttr[attrMatch[1]] || null;
      },
      closest() {
        return null;
      },
      addEventListener() {},
      focus() {},
    };
  }

  // The models tab already holds these three slots when the card first draws.
  for (const id of ['cliStatus', 'cliAction', 'cliUpd']) byId[id] = createNode(id);
  return { root: createNode('page'), byId, byAttr };
}

/* ---------- running the card ----------
 * `routes` maps a path (query string ignored) to a JSON answer or a function giving one; any
 * other path answers { ok: true }. Every fetched URL and every full card redraw is recorded. */
function bootCard(routes) {
  const seen = { urls: [], redraws: 0 };
  const listeners = { addEventListener() {}, removeEventListener() {} };
  const globals = {
    // t() echoes the key, so assertions can look for dictionary keys in the markup.
    t: (key, vars) => key + (vars ? JSON.stringify(vars) : ''),
    esc: (value) => String(value == null ? '' : value),
    // Key boxes are masked text inputs; reuse the real attribute string.
    SECRET_ATTRS: (CONSOLE_JS.match(/const SECRET_ATTRS =\s*'([^']+)'/) || [])[1],
    safeHref: (url) => url,
    Icons: { warn: (text) => 'WARN:' + text },
    CHECK_ICON: '',
    LOC: () => 'en-US',
    ic: (name) => '<svg data-ic="' + name + '"></svg>',
    infoBtn: () => '<button class="info-i"></button>',
    infoBody: (html) => '<div class="info-body">' + html + '</div>',
    renderModelsCloudTab: () => {
      seen.redraws++;
    },
    acctNameTag: () => '',
    acctLine: () => '',
    acctNameField: () => '',
    takeAcctName: () => '',
    savePlanName: async () => {},
    saveSetting: async () => ({ ok: true }),
    setTimeout: () => 0,
    clearTimeout: () => {},
    window: { ...listeners },
    document: { hidden: false, ...listeners },
    FormData: class {
      append(name, value) {
        this[name] = value;
      }
    },
    fetch: async (url, _init) => {
      seen.urls.push(url);
      const answer = routes[url.split('?')[0]];
      // A function answer is called only when the card reads the body, as with a real response.
      const readBody = () => (typeof answer === 'function' ? answer() : answer || { ok: true });
      return { json: async () => readBody() };
    },
  };
  vm.createContext(globals);
  const program = [
    cardSources.updateLine,
    cardSources.tokenBox,
    cardSources.tokenBind,
    cardSources.flows,
    cardSources.refresh,
    'this.refreshClaudeCard = refreshClaudeCard;',
    'this.CLAUDE_FLOWS = CLAUDE_FLOWS;',
  ].join('\n');
  vm.runInContext(program, globals);
  return { card: globals, seen };
}

// Draw the card into a fresh page and hand back everything a scenario needs.
async function openCard(routes) {
  const { card, seen } = bootCard(routes);
  const page = createPage();
  await card.refreshClaudeCard(page.root);
  return { seen, ...page };
}

const AUTH_LINK = { ok: true, url: 'https://claude.ai/oauth/authorize?x=1' };
const nextTurn = () => new Promise((resolve) => setImmediate(resolve));
async function press(button) {
  await button.onclick();
  for (let turn = 0; turn < 5; turn++) await nextTurn();
}
async function submitCode(byId, code) {
  byId.cliTokCode.value = code;
  await press(byId.cliTokCodeBtn);
}

// What /claude/status reports. Every case here is a subscription sign-in with nothing to update.
function claudeStatus({ connected, tokenAuto = true, loginFirst }) {
  return {
    connected,
    auth_mode: 'subscription',
    auth_token_auto: tokenAuto,
    auth_login_first: loginFirst,
    cap_nhat: {},
  };
}
// Not connected yet: the gate that shows the Connect Claude button.
const notConnected = (loginFirst) => claudeStatus({ connected: false, loginFirst });

(async () => {
  /* 1. A machine that can do both: sign-in is step 1, the token is step 2 right after. */
  {
    const { seen, byId, byAttr } = await openCard({
      '/claude/status': notConnected(true),
      '/claude/login-start': AUTH_LINK,
      '/claude/token/start': AUTH_LINK,
      '/claude/login-code': { ok: true },
      '/claude/token/code': { ok: true },
    });
    check(
      "the gate's (i) explains the two steps",
      byId.cliAction.innerHTML.includes('models.tok_first_info'),
    );

    await press(byAttr['data-tok-get']);
    check(
      'CANARY: Connect Claude opens the FULL sign-in first, not the token',
      seen.urls.includes('/claude/login-start') && !seen.urls.includes('/claude/token/start'),
      seen.urls.join(','),
    );
    const stepOne = byId.cliTok.innerHTML;
    check(
      'step 1 is labelled 1 of 2 and mentions the connectors',
      stepOne.includes('models.tok_step1') && stepOne.includes('models.conn_s1_first'),
    );
    check(
      'step 1 offers no Later (turns run on this sign-in)',
      !stepOne.includes('id="cliTokLater"'),
    );

    await submitCode(byId, 'code-1');
    check(
      'the step 1 code is sent to the sign-in, not to the token',
      seen.urls.includes('/claude/login-code') && !seen.urls.includes('/claude/token/code'),
    );
    check(
      'CANARY: once step 1 is done, step 2 (the token) starts by itself before any redraw',
      seen.urls.includes('/claude/token/start') && seen.redraws === 0,
      seen.urls.join(','),
    );
    const stepTwo = byId.cliTok.innerHTML;
    check(
      'step 2 is labelled 2 of 2 and says claude.ai is already signed in',
      stepTwo.includes('models.tok_step2') && stepTwo.includes('models.tok_s1_backup'),
    );
    check('step 2 offers Later', stepTwo.includes('id="cliTokLater"'));

    await submitCode(byId, 'code-2');
    check(
      'the step 2 code creates the token, then the card redraws',
      seen.urls.includes('/claude/token/code') && seen.redraws === 1,
    );
  }

  /* 2. Later on step 2 redraws the card and never asks for the token. */
  {
    const { seen, byId, byAttr } = await openCard({
      '/claude/status': notConnected(true),
      '/claude/login-start': AUTH_LINK,
      '/claude/token/start': AUTH_LINK,
      '/claude/login-code': { ok: true },
    });
    await press(byAttr['data-tok-get']);
    await submitCode(byId, 'code-1');
    await press(byId.cliTokLater);
    check(
      'Later redraws the card without sending a token code',
      seen.redraws === 1 && !seen.urls.includes('/claude/token/code'),
    );
  }

  /* 3. Step 2 fails to start: step 1's message line explains, and offers retry and Later. */
  {
    const { byId, byAttr } = await openCard({
      '/claude/status': notConnected(true),
      '/claude/login-start': AUTH_LINK,
      '/claude/token/start': { ok: false, error: 'no-pty' },
      '/claude/login-code': { ok: true },
    });
    await press(byAttr['data-tok-get']);
    await submitCode(byId, 'code-1');
    // "Later" here is data-tok-done, which draws the card.
    const notice = byId.cliTokMsg2.innerHTML || '';
    check(
      'when step 2 cannot start the card says why, and that step 1 succeeded',
      /WARN:models\.tok_backup_fail.*no-pty/.test(notice) &&
        /data-tok-retry/.test(notice) &&
        /data-tok-done/.test(notice),
    );
  }

  /* 4. Mac or Windows (auth_login_first false): the token alone is still the way in. */
  {
    const { seen, byId, byAttr } = await openCard({
      '/claude/status': notConnected(false),
      '/claude/token/start': AUTH_LINK,
    });
    const gate = byId.cliAction.innerHTML;
    check(
      "the gate's (i) is the token one",
      gate.includes('models.tok_info') && !gate.includes('models.tok_first_info'),
    );
    await press(byAttr['data-tok-get']);
    check(
      'Connect Claude goes straight to the token there',
      seen.urls.includes('/claude/token/start') && !seen.urls.includes('/claude/login-start'),
    );
    check('and shows no step header', !byId.cliTok.innerHTML.includes('models.tok_step1'));
  }

  /* 5. Signed in with no token behind it: amber row, one button for the token only. */
  {
    const { seen, byId, byAttr } = await openCard({
      '/claude/status': claudeStatus({ connected: true, loginFirst: true }),
      '/claude/token/start': AUTH_LINK,
    });
    const action = byId.cliAction.innerHTML;
    check(
      'CANARY: a sign-in without a backup token shows the amber row',
      /prov-tok-row warn[\s\S]*models\.tok_backup_off/.test(action),
    );
    check(
      'the button reads Get the backup token and its (i) explains why',
      action.includes('models.tok_backup_btn') &&
        action.includes('models.tok_backup_info') &&
        !action.includes('models.tok_switch"'),
    );
    check('Disconnect is still on the card', action.includes('id="cliLogout"'));
    await press(byAttr['data-tok-get']);
    check(
      'the button fetches the token and nothing else',
      seen.urls.includes('/claude/token/start') && !seen.urls.includes('/claude/login-start'),
    );
    check(
      'shown as a lone step 2 (no step header, no chain)',
      !byId.cliTok.innerHTML.includes('models.tok_step'),
    );
  }
  {
    // Where the token is the only way in, the older switch button is kept.
    const { byId } = await openCard({
      '/claude/status': claudeStatus({ connected: true, loginFirst: false }),
    });
    const action = byId.cliAction.innerHTML;
    check(
      'token-only machines keep Switch to a long-lived token',
      action.includes('models.tok_switch') && !action.includes('models.tok_backup_off'),
    );
  }
  {
    // Windows has no pseudo-terminal, so the token is pasted. Signed in without one, the amber
    // row must say the one-year backup is missing beside Paste token (it once showed the button
    // alone).
    const { byId } = await openCard({
      '/claude/status': claudeStatus({ connected: true, tokenAuto: false, loginFirst: false }),
    });
    const action = byId.cliAction.innerHTML;
    check(
      'Windows, signed in, no token: the amber no-backup row is there',
      /prov-tok-row warn[\s\S]*models\.tok_backup_off/.test(action),
    );
    const infoButtons = (action.match(/class="info-i/g) || []).length;
    check(
      'next to Paste token and the manual (i), with a single (i)',
      action.includes('data-tok-paste') &&
        action.includes('models.tok_info_manual_on') &&
        infoButtons <= 1,
    );
  }

  /* 6. The new dictionary lines. */
  const NEW_KEYS = [
    'models.tok_step1',
    'models.conn_s1_first',
    'models.tok_step2',
    'models.tok_s1_backup',
    'models.tok_later',
    'models.tok_backup_off',
    'models.tok_backup_btn',
    'models.tok_backup_info',
    'models.tok_first_info',
  ];
  // Lines shown on the card itself, outside an (i) panel, must fit in 110 characters.
  const ON_CARD_KEYS = ['models.tok_backup_off', 'models.conn_s1_first', 'models.tok_s1_backup'];
  for (const [lang, dict] of Object.entries(DICTIONARIES)) {
    check(
      `${lang}: every new line is translated`,
      NEW_KEYS.every((key) => dict[key]),
    );
    check(
      `${lang}: none of them uses an en or em dash`,
      NEW_KEYS.every((key) => !/[\u2013\u2014]/.test(dict[key] || '')),
    );
    check(
      `${lang}: the on-card lines stay short`,
      ON_CARD_KEYS.every((key) => (dict[key] || '').length <= 110),
    );
  }

  console.log();
  if (failed.length > 0) {
    console.log('FAILED ' + failed.length + ': ' + failed.join(' | '));
    process.exit(1);
  }
  console.log('All passed');
})();
