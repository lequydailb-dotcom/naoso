// Partners page: a single button turns on Auto for every waiting assistant of one Store pack.
//
//     python tests/run.py --js pack_confirm_ui -v
//
// Background (owner report 2026-11-11): a pack shipped 17 assistants that all sat on "Auto:
// needs confirmation", and each card had to be confirmed by hand. The pure helpers of
// resonance-agent.js are exercised directly under node: grouping per pack, the notice under the
// filter bar and the request it sends. workspace.js and console.css are then read for wiring.
'use strict';
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const dashboardFile = (name) => path.join(REPO, 'dashboard', name);
const readDashboard = (name) => fs.readFileSync(dashboardFile(name), 'utf8');
const agentApi = require(dashboardFile('resonance-agent.js'));
const strings = {
  vi: JSON.parse(readDashboard('i18n/vi.json')),
  en: JSON.parse(readDashboard('i18n/en.json')),
};

let failCount = 0;
function check(label, passed, detail) {
  const suffix = passed || !detail ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failCount++;
}

const ENGINEERING_PACK = 'naota.ecc-engineering-team';
const ENGINEERING_TITLE = 'ECC: <b>Đội</b> lập trình';

function assistant(slug, status, packId, packTitle) {
  return {
    slug,
    name: slug,
    agent_key: 'ag_' + slug,
    status,
    enabled: true,
    pack: packId || '',
    pack_name: packTitle || '',
  };
}

// ---- grouping and the notice ----
const roster = [
  assistant('ecc-planner', 'missing', ENGINEERING_PACK, ENGINEERING_TITLE),
  assistant('ecc-architect', 'missing', ENGINEERING_PACK, ENGINEERING_TITLE),
  // Already on Auto, so it does not add to the count.
  assistant('ecc-tdd-guide', 'active', ENGINEERING_PACK, ENGINEERING_TITLE),
  // A file the user wrote: it is confirmed on its own card.
  assistant('own', 'missing', ''),
  // The only waiting one in its pack: its card is enough.
  assistant('solo', 'missing', 'acme.solo', 'Solo'),
  assistant('gone', 'retired', ENGINEERING_PACK, 'ECC'),
];
const waitingGroups = agentApi.missingByPack(roster);
check(
  'a group appears only for a pack with at least two waiting assistants, and it is counted',
  waitingGroups.length === 1 &&
    waitingGroups[0].pack === ENGINEERING_PACK &&
    waitingGroups[0].n === 2,
  JSON.stringify(waitingGroups),
);
const allActive = [
  assistant('a', 'active', ENGINEERING_PACK, 'x'),
  assistant('b', 'active', ENGINEERING_PACK, 'x'),
];
check(
  'no waiting assistant means an empty notice',
  agentApi.missingByPack([]).length === 0 &&
    agentApi.packConfirmHtml([]) === '' &&
    agentApi.packConfirmHtml(agentApi.missingByPack(allActive)) === '',
);

const escapedTitle = 'ECC: &lt;b&gt;Đội&lt;/b&gt; lập trình';
const buttonLabel = '>' + strings.vi['resonance.pack_confirm_btn'] + '<';
let notice = agentApi.packConfirmHtml(waitingGroups, {});
const expectedText = strings.vi['resonance.pack_confirm_text']
  .replace('{n}', '2')
  .replace('{pack}', escapedTitle);
check('the notice names the count and the pack', notice.includes(expectedText), notice);
check('markup inside a pack title is escaped', !notice.includes('<b>'));
check(
  'exactly one button, tagged with the pack id',
  (notice.match(/data-pack-confirm=/g) || []).length === 1 &&
    notice.includes('data-pack-confirm="' + ENGINEERING_PACK + '"') &&
    notice.includes(buttonLabel),
  notice,
);
check(
  'the explanation lives in the (i) panel rather than on the page',
  notice.includes('class="info-body"') &&
    notice.includes(strings.vi['resonance.pack_confirm_info']),
);
notice = agentApi.packConfirmHtml(waitingGroups, { [ENGINEERING_PACK]: true });
check(
  'during the save the button is disabled and shows the saving label',
  / disabled>/.test(notice) &&
    notice.includes(strings.vi['resonance.t0_saving']) &&
    !notice.includes(buttonLabel),
  notice,
);

// ---- translations ----
const NOTICE_KEYS = [
  'resonance.pack_confirm_text',
  'resonance.pack_confirm_btn',
  'resonance.pack_confirm_info',
  'resonance.pack_confirm_failed',
];
const DASH_CODES = [0x2013, 0x2014];
check(
  'Vietnamese and English both translate every key',
  NOTICE_KEYS.every(
    (key) => strings.vi[key] && strings.en[key] && strings.vi[key] !== strings.en[key],
  ),
);
check(
  'the strings contain neither an en dash nor an em dash',
  NOTICE_KEYS.every((key) => {
    const both = strings.vi[key] + strings.en[key];
    return DASH_CODES.every((code) => both.indexOf(String.fromCharCode(code)) < 0);
  }),
);
check(
  'the notice and its button are short; the detail goes in the (i) panel',
  [strings.vi, strings.en].every(
    (table) =>
      table['resonance.pack_confirm_text'].length <= 100 &&
      table['resonance.pack_confirm_btn'].length <= 40,
  ),
);

// ---- the request ----
const firedEvents = [];
global.window = {
  dispatchEvent: (event) => {
    firedEvents.push(event.type);
  },
  NaotaSessions: { brain: () => 'brain' },
};
global.CustomEvent = function (type) {
  this.type = type;
};
let serverAnswer = { status: 200, body: { ok: true, confirmed: 2 } };
const requests = [];
global.fetch = (url, init) => {
  requests.push([url, JSON.parse(init.body)]);
  return Promise.resolve({
    status: serverAnswer.status,
    json: () => Promise.resolve(serverAnswer.body),
  });
};
const RELOAD_EVENT = 'naota:resonance-agents-changed';
const reloaded = () => firedEvents.indexOf(RELOAD_EVENT) >= 0;

async function requestChecks() {
  let result = await agentApi.confirmPack(ENGINEERING_PACK);
  // Read lazily: the request list is only inspected once the reply itself looks right.
  const first = (slot) => requests[0][slot];
  check(
    'success: posts the pack id with same=true to the existing confirm route, no key list',
    result.ok &&
      result.confirmed === 2 &&
      first(0).indexOf('/resonance/agents/confirm?brain=brain') === 0 &&
      first(1).pack === ENGINEERING_PACK &&
      first(1).same === true &&
      !('agent_key' in first(1)),
    JSON.stringify(requests),
  );
  check('success: the reload event is fired', reloaded());

  firedEvents.length = 0;
  serverAnswer = { status: 409, body: { ok: false, error: 'no' } };
  result = await agentApi.confirmPack(ENGINEERING_PACK);
  check(
    'server refusal: not ok, keeps the reason, and still reloads the real state',
    !result.ok && result.error === 'no' && reloaded(),
  );

  firedEvents.length = 0;
  global.fetch = () => Promise.reject(new Error('net'));
  result = await agentApi.confirmPack(ENGINEERING_PACK);
  check('offline: not ok, no exception, still reloads', !result.ok && !!result.error && reloaded());
}

// ---- wiring in the page ----
function wiringChecks() {
  const workspace = readDashboard('workspace.js');
  check(
    'workspace.js draws the notice under the filter bar and hooks up its button',
    workspace.includes(
      'autoApi.packConfirmHtml(autoApi.missingByPack(entries), view.packSaving)',
    ) &&
      workspace.includes("'[data-pack-confirm]'") &&
      workspace.includes('autoApi.confirmPack(packId)'),
  );
  // Since 2026-11-13 the cards wait a turn on page load so that Auto state, job counts and unread
  // marks paint together (drawListSoon); the notice is still repainted straight away.
  const repaintCalls = workspace.match(/repaintAuto\(\);\s*drawAuto\(selectedItem\(\)\)/g) || [];
  check(
    'the notice is repainted when the Auto state arrives, not just the cards',
    repaintCalls.length === 1 &&
      /fetchAutoState\(\)\.then\(function \(fresh\) \{\s*if \(!fresh \|\| !pageShown \|\| view\.loai !== 'agent'\) return;\s*if \(view\.el\) drawFilterBar\(view\.el\);\s*drawListSoon\(\);\s*drawAuto\(selectedItem\(\)\);\s*\}\);/.test(
        workspace,
      ) &&
      /function repaintAuto\(\) \{\s*if \(view\.el\) drawFilterBar\(view\.el\);\s*drawList\(\);/.test(
        workspace,
      ),
  );
  check(
    'a failed confirmation explains itself under the bar',
    workspace.includes("t('resonance.pack_confirm_failed'"),
  );
  const stylesheet = readDashboard('console.css');
  check(
    'on a phone the button spans the width with a 44px touch target',
    stylesheet.includes('.ws-pack-confirm-btn { min-height: 44px;'),
  );
}

(async () => {
  await requestChecks();
  wiringChecks();
  if (failCount) {
    console.log('FAIL test_pack_confirm_ui: ' + failCount);
    process.exit(1);
  }
  console.log('PASS test_pack_confirm_ui');
})();
