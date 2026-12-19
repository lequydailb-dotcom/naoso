// Naota Gate card on the Connections page.
// Checks the pure helpers in dashboard/gate-brain.js, then how the card is mounted, lazy-loaded,
// styled and translated.
//   node tests/js/test_gate_brain.js
const fs = require('fs');
const path = require('path');
const assert = require('assert');

const REPO = path.join(__dirname, '..', '..');
const GateBrain = require(path.join(REPO, 'dashboard', 'gate-brain.js'));
const readRepo = (rel) => fs.readFileSync(path.join(REPO, rel), 'utf8');
const DICT_VI = JSON.parse(readRepo('dashboard/i18n/vi.json'));
const DICT_EN = JSON.parse(readRepo('dashboard/i18n/en.json'));

let failures = 0;
// Each check runs a body of assertions; the first one that throws marks it FAIL.
function check(label, body) {
  try {
    body();
  } catch (err) {
    failures++;
    console.log('FAIL ' + label + '  [' + err.message + ']');
    return;
  }
  console.log('ok   ' + label);
}

// Translation stub: the key, plus ":name" when a name is passed in.
const translate = (key, vars) => key + (vars && vars.name ? ':' + vars.name : '');
const HELPERS = {
  tr: translate,
  ic: (icon) => '<i ' + icon + '>',
  infoBtn: () => '<button class="info-i"></button>',
  infoBody: (inner) => '<div class="info-body" hidden>' + inner + '</div>',
};
const BRAINS = [
  { folder: 'Brain Default', name: 'Brain Default' },
  { folder: 'ca-nhan', name: 'Cá Nhân' },
];
const optionsFor = (saved, extra) =>
  GateBrain.options({ brains: BRAINS, default: saved, ...extra }, translate);
const selectedOf = (options) => options.filter((opt) => opt.selected);

// ---- options() ----
check('"Brain used last" is listed first and selected when nothing was chosen', () => {
  const options = optionsFor('');
  assert.strictEqual(options[0].value, '');
  assert.strictEqual(options[0].label, 'gate.brain_last');
  assert.ok(options[0].selected);
  assert.strictEqual(selectedOf(options).length, 1);
});
check('every brain follows, shown by display name and valued by folder', () => {
  const rest = optionsFor('').slice(1);
  assert.deepStrictEqual(
    rest.map((opt) => [opt.value, opt.label]),
    [
      ['Brain Default', 'Brain Default'],
      ['ca-nhan', 'Cá Nhân'],
    ],
  );
});
check('the stored default is the one selected', () => {
  const values = selectedOf(optionsFor('ca-nhan')).map((opt) => opt.value);
  assert.deepStrictEqual(values, ['ca-nhan']);
});
check(
  'a stored default whose brain was deleted stays in the list, selected and labelled gone',
  () => {
    const chosen = selectedOf(optionsFor('Old', { default_missing: true }));
    assert.strictEqual(chosen.length, 1);
    assert.strictEqual(chosen[0].value, 'Old');
    assert.strictEqual(chosen[0].label, 'gate.brain_gone:Old');
  },
);

// ---- cardHtml() ----
const CARD = GateBrain.cardHtml(
  { ok: true, installed: true, page: '/ext/naota-gate/', brains: BRAINS, default: 'ca-nhan' },
  HELPERS,
);
check('it renders a Connections-page card titled Naota Gate', () => {
  assert.ok(CARD.includes('class="prov-card conn-card gate-card"'));
  assert.ok(CARD.includes('>Naota Gate<'));
});
check('a single-line label bound to the select, with the explanation behind (i)', () => {
  assert.ok(
    /<label for="gateBrainSel">gate\.brain_label<\/label><button class="info-i">/.test(CARD),
  );
  assert.ok(CARD.includes('<select id="gateBrainSel"'));
  assert.ok(/<div class="info-body" hidden>gate\.brain_info<\/div>/.test(CARD));
});
check('the selected option carries the selected attribute', () => {
  assert.ok(CARD.includes('<option value="ca-nhan" selected>Cá Nhân</option>'));
  assert.ok(CARD.includes('<option value="">gate.brain_last</option>'));
});
check('folder and display names are escaped', () => {
  const risky = GateBrain.cardHtml(
    { brains: [{ folder: 'x"y', name: '<b>bad</b>' }], default: '' },
    HELPERS,
  );
  assert.ok(
    !risky.includes('<b>bad</b>') &&
      risky.includes('&lt;b&gt;bad&lt;/b&gt;') &&
      risky.includes('value="x&quot;y"'),
  );
});
check('a link to the Gate page appears only when the server supplies one', () => {
  assert.ok(CARD.includes('href="/ext/naota-gate/"') && CARD.includes('target="_blank"'));
  const withoutPage = GateBrain.cardHtml({ brains: BRAINS, default: '' }, HELPERS);
  assert.ok(!withoutPage.includes('gate-open'));
});
check('there is a status line to report the outcome of a change', () => {
  assert.ok(CARD.includes('role="status"') && CARD.includes('data-gate-msg'));
});

// ---- wiring in other files ----
const CONSOLE_JS = readRepo('dashboard/console.js');
const INDEX_HTML = readRepo('dashboard/index.html');
const CONSOLE_CSS = readRepo('dashboard/console.css');
const GATE_SRC = readRepo('dashboard/gate-brain.js');

check('console.js reserves a slot for the card and mounts it there', () => {
  assert.ok(CONSOLE_JS.includes('id="mcpGate"'));
  assert.ok(
    /window\.NaotaGateBrain\.mount\(document\.getElementById\(['"]mcpGate['"]\)\)/.test(CONSOLE_JS),
  );
});
check('searching the Connected tab hides the card when it does not match', () => {
  assert.ok(
    /(\w+) = document\.getElementById\(['"]mcpGate['"]\)[\s\S]{0,200}\1\.textContent\.toLowerCase\(\)\.includes\((\w+)\)[\s\S]{0,60}\1\.style\.display/.test(
      CONSOLE_JS,
    ),
  );
});
check('gate-brain.js is part of the lazy group of the Connections page', () => {
  const lazyTag = /<script id="naota-lazy" type="application\/json">([\s\S]*?)<\/script>/.exec(
    INDEX_HTML,
  );
  const groups = JSON.parse(lazyTag[1]);
  assert.ok((groups.packs || []).some((url) => url.startsWith('/static/gate-brain.js?v=')));
});
check('the card loads and saves via the Gate endpoints', () => {
  assert.ok(/["']\/gate\/brains["']/.test(GATE_SRC) && /["']\/gate\/default-brain["']/.test(GATE_SRC));
  assert.ok(GATE_SRC.includes('installed'), 'no card without the Naota Gate package');
});
check('on a phone the select is 16px text, 44px high, full width at 390px', () => {
  assert.ok(/\.gate-brain-sel \{[^}]*font-size: 16px;[^}]*min-height: 44px;/.test(CONSOLE_CSS));
  assert.ok(
    /@media \(max-width: 600px\) \{\s*\.gate-brain-row \.gate-brain-sel \{ flex-basis: 100%; max-width: 100%; \}/.test(
      CONSOLE_CSS,
    ),
  );
});
check('vi and en both define every key the card uses', () => {
  const keys = [
    'gate.card_desc',
    'gate.brain_label',
    'gate.brain_last',
    'gate.brain_gone',
    'gate.brain_info',
    'gate.open_page',
    'gate.saved',
    'gate.err_save',
  ];
  for (const key of keys) assert.ok(DICT_VI[key] && DICT_EN[key], key);
  assert.strictEqual(DICT_EN['gate.brain_label'], 'Default brain for Naota Gate');
  assert.strictEqual(DICT_EN['gate.brain_last'], 'Brain used last');
});
check('the card code and its strings contain no em or en dash', () => {
  const longDash = /[\u2013\u2014]/;
  assert.ok(!longDash.test(GATE_SRC));
  const gateKeys = Object.keys(DICT_EN).filter((key) => key.startsWith('gate.'));
  for (const key of gateKeys) {
    assert.ok(!longDash.test(DICT_EN[key]) && !longDash.test(DICT_VI[key]), key);
  }
});

if (failures) {
  console.log(failures + ' failed');
  process.exit(1);
}
console.log('all ok');
