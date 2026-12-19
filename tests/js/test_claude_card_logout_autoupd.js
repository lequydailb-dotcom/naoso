// Models page, Claude Code card: "Disconnect" must ask before signing out, and the daily
// self-update gets a switch the owner can flip.
//
//     node tests/js/test_claude_card_logout_autoupd.js
//
// Two reports behind this. Code 19: the "Ngắt" button fired POST /claude/logout straight away, so a
// single accidental tap logged the machine out of the Claude plan. Code 18: the only way to stop
// the daily `claude update` was the env var NAOTA_CLAUDE_AUTO_UPDATE=0.
//
// Approach: cut the real refreshClaudeCard / veCapNhatClaude (plus the token box helpers) out of
// console.js, run them in a vm against a tiny fake DOM, and actually click things. String scans
// alone would not prove the buttons behave.
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const repoRoot = path.resolve(__dirname, '..', '..');
const consoleSource = fs.readFileSync(path.join(repoRoot, 'dashboard', 'console.js'), 'utf8');
const readLocale = (lang) =>
  JSON.parse(fs.readFileSync(path.join(repoRoot, 'dashboard', 'i18n', lang + '.json'), 'utf8'));
const viStrings = readLocale('vi');
const enStrings = readLocale('en');

const failures = [];
function check(label, passed, detail) {
  const note = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// A console.js function ends at the first closing brace back at its own indentation.
function extractFunction(signature) {
  const start = consoleSource.indexOf(signature);
  if (start < 0) return '';
  const indent = consoleSource.slice(consoleSource.lastIndexOf('\n', start) + 1, start);
  const end = '\n' + indent + '}\n';
  const close = consoleSource.indexOf(end, start);
  return consoleSource.slice(start, close + end.length);
}
const cardFn = extractFunction('async function refreshClaudeCard(');
const updateFn = extractFunction('function veCapNhatClaude(');
// The connect gate and its Disconnect button are drawn by these two helpers.
const tokenBoxFn = extractFunction('function claudeTokenBox(');
const tokenBindFn = extractFunction('function bindClaudeToken(');
check('console.js still has claudeTokenBox and bindClaudeToken', !!tokenBoxFn && !!tokenBindFn);
check('console.js still has refreshClaudeCard', !!cardFn);
check('console.js still has veCapNhatClaude', !!updateFn);

// Fake DOM: every id lives in one registry. Writing innerHTML replaces the children it names with
// brand-new nodes, the same way a real re-render throws the old elements away.
function fakeDom() {
  const registry = {};
  const makeNode = (nodeId) => ({
    id: nodeId,
    className: '',
    textContent: '',
    disabled: false,
    checked: false,
    onclick: null,
    onchange: null,
    style: {},
    isConnected: true,
    _html: '',
    get innerHTML() {
      return this._html;
    },
    set innerHTML(markup) {
      this._html = markup;
      for (const found of String(markup).matchAll(/id="([^"]+)"/g)) {
        const childId = found[1];
        registry[childId] = makeNode(childId);
        if (childId === 'cliAutoUpd') {
          registry[childId].checked = / id="cliAutoUpd"[^>]* checked/.test(markup);
        }
      }
    },
    querySelector(selector) {
      if (!selector.startsWith('#')) return null;
      return registry[selector.slice(1)] || null;
    },
    addEventListener() {},
    insertAdjacentHTML(_where, markup) {
      this.innerHTML = this._html + markup;
    },
  });
  const page = makeNode('page');
  ['cliStatus', 'cliAction', 'cliUpd'].forEach((slot) => {
    registry[slot] = makeNode(slot);
  });
  return { page, registry };
}

// Build a vm holding the four functions plus just enough globals for them to run. `scenario`
// decides what confirm() answers, what saveSetting returns and what /claude/status reports.
function loadCard(scenario) {
  const log = { fetch: [], confirm: [], save: [] };
  const secretAttrs = (consoleSource.match(/const SECRET_ATTRS =\s*'([^']+)'/) || [])[1];
  const sandbox = {
    t: (key, vars) => key + (vars ? JSON.stringify(vars) : ''),
    esc: (value) => String(value == null ? '' : value),
    SECRET_ATTRS: secretAttrs, // key inputs render as masked text
    Icons: { warn: (text) => 'WARN:' + text },
    CHECK_ICON: '',
    LOC: () => 'en-US',
    infoBtn: () => '<button class="info-i"></button>',
    infoBody: (inner) => '<div class="info-body">' + inner + '</div>',
    renderModelsCloudTab: () => {},
    startClaudeToken: () => {},
    takeAcctName: () => '',
    savePlanName: async () => {},
    ic: (iconName) => '<svg data-ic="' + iconName + '"></svg>',
    acctNameTag: () => '',
    acctLine: (_pid, extras) =>
      (extras || [])
        .filter(Boolean)
        .map((part) => ' · ' + part)
        .join(''),
    acctNameField: () => '',
    confirm: (question) => {
      log.confirm.push(question);
      return scenario.confirm;
    },
    saveSetting: async (section, payload) => {
      log.save.push([section, payload]);
      return scenario.save || { ok: true };
    },
    fetch: async (url, init) => {
      log.fetch.push([url, (init && init.method) || 'GET']);
      const body = url.startsWith('/claude/status') ? scenario.status : { ok: true };
      return { json: async () => body };
    },
  };
  vm.createContext(sandbox);
  const exportLine =
    'this.refreshClaudeCard = refreshClaudeCard; this.veCapNhatClaude = veCapNhatClaude;';
  vm.runInContext([updateFn, tokenBoxFn, tokenBindFn, cardFn, exportLine].join('\n'), sandbox);
  return { sandbox, log };
}

const signedIn = { connected: true, email: 'a@b.c', cap_nhat: {}, auto_update: true };

// Code 19: run the Disconnect click twice, once cancelling the prompt, once accepting it.
async function disconnectAsksFirst() {
  for (const accept of [false, true]) {
    const { sandbox, log } = loadCard({ confirm: accept, status: signedIn });
    const { page, registry } = fakeDom();
    await sandbox.refreshClaudeCard(page);
    const button = registry.cliLogout;
    check('a connected card shows the Disconnect button', !!button);
    if (!button) continue;
    await button.onclick();
    const sentLogout = log.fetch.some(
      ([url, method]) => url === '/claude/logout' && method === 'POST',
    );
    check(
      'Disconnect prompts with the logout confirm string',
      log.confirm.length === 1 && log.confirm[0] === 'models.cc_logout_confirm',
    );
    if (accept) {
      check('accepting the prompt sends POST /claude/logout', sentLogout);
    } else {
      check(
        'cancelling sends no POST /claude/logout and leaves the button enabled',
        !sentLogout && !button.disabled,
      );
    }
  }
  const viConfirm = viStrings['models.cc_logout_confirm'] || '';
  const enConfirm = enStrings['models.cc_logout_confirm'] || '';
  check(
    'the vi prompt warns about signing out and signing back in',
    /đăng xuất/i.test(viConfirm) && /đăng nhập lại/i.test(viConfirm),
  );
  check(
    'the en prompt warns about signing out and signing back in',
    /sign claude code out/i.test(enConfirm) && /sign in again/i.test(enConfirm),
  );
}

// Code 18: the switch draws, saves, rolls back on failure, and steps aside for env and Docker.
async function switchTurnsOffAndSaves() {
  const { sandbox, log } = loadCard({ status: signedIn });
  const { page, registry } = fakeDom();
  sandbox.veCapNhatClaude(page, { cap_nhat: { sau: '2.1.300', ts: 1 }, auto_update: true });
  const toggle = registry.cliAutoUpd;
  check(
    'the auto-update switch is drawn and starts on',
    !!toggle && toggle.checked && !toggle.disabled,
  );
  const updateHtml = registry.cliUpd.innerHTML;
  check(
    'switch label is 16px and the long text lives in the (i) panel',
    /cc-auto-row[^>]*font-size:16px/.test(updateHtml) &&
      /class="info-body">models\.cc_auto_info/.test(updateHtml),
  );
  toggle.checked = false;
  await toggle.onchange();
  const [firstSave] = log.save;
  check(
    'switching off stores model.claude_auto_update=false',
    log.save.length === 1 &&
      firstSave[0] === 'model' &&
      JSON.stringify(firstSave[1]) === '{"claude_auto_update":false}',
  );
  check(
    'once saved, the card reports it is off',
    registry.cliUpdMsg.textContent === 'models.cc_auto_off_done',
  );
}

async function failedSaveRollsBack() {
  const { sandbox } = loadCard({ status: signedIn, save: { ok: false } });
  const { page, registry } = fakeDom();
  sandbox.veCapNhatClaude(page, { cap_nhat: {}, auto_update: false });
  const toggle = registry.cliAutoUpd;
  check('a stored "off" draws the switch off', !!toggle && !toggle.checked);
  toggle.checked = true;
  await toggle.onchange();
  check(
    'when saving fails the switch flips back and an error shows',
    !toggle.checked && /models\.cc_auto_save_fail/.test(registry.cliUpdMsg.innerHTML),
  );
}

function envVarLocksSwitch() {
  const { sandbox } = loadCard({ status: signedIn });
  const { page, registry } = fakeDom();
  sandbox.veCapNhatClaude(page, { cap_nhat: {}, auto_update: false, auto_update_env_off: true });
  const toggle = registry.cliAutoUpd;
  const updateHtml = registry.cliUpd.innerHTML;
  check(
    'NAOTA_CLAUDE_AUTO_UPDATE=0 draws the switch off, disabled, with the reason',
    !!toggle &&
      !toggle.checked &&
      / id="cliAutoUpd"[^>]* disabled/.test(updateHtml) &&
      updateHtml.includes('models.cc_auto_env_off'),
  );
}

function dockerHasNoSwitch() {
  const { sandbox } = loadCard({ status: signedIn });
  const { page, registry } = fakeDom();
  sandbox.veCapNhatClaude(page, { cap_nhat_docker: true });
  check('Docker install shows no switch, the image ships Claude Code', !registry.cliAutoUpd);
}

const requiredKeys = [
  'models.cc_logout_confirm',
  'models.cc_auto_label',
  'models.cc_auto_info',
  'models.cc_auto_env_off',
  'models.cc_auto_on_done',
  'models.cc_auto_off_done',
  'models.cc_auto_save_fail',
];

async function main() {
  await disconnectAsksFirst();
  await switchTurnsOffAndSaves();
  await failedSaveRollsBack();
  envVarLocksSwitch();
  dockerHasNoSwitch();
  for (const key of requiredKeys) {
    check('both vi and en define ' + key, !!viStrings[key] && !!enStrings[key]);
  }
  if (failures.length) {
    console.log('\nFAIL - test_claude_card_logout_autoupd: ' + failures.length);
    process.exit(1);
  }
  console.log('\nOK - test_claude_card_logout_autoupd: all pass');
}

main().catch((err) => {
  console.log('FAIL crashed: ' + ((err && err.stack) || err));
  process.exit(1);
});
