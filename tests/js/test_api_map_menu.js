// The API map block inside a custom API connection's account menu, from dashboard/api-map-menu.js.
//
//     node tests/js/test_api_map_menu.js
//
// A connection created from the "Custom API (API key)" card carries an API map
// (server/api_map.py). Its account menu shows the number of endpoints in the map, the host the
// key is sent to, the key format the docs suggest, and a refresh button. As in
// test_kho_cai_dat.js the real module runs inside a tiny stub DOM and the real button gets
// clicked, since reading the source would never notice a ReferenceError on the first click.
const fs = require('fs');
const path = require('path');

const REPO = path.resolve(__dirname, '..', '..');
const dashboardText = (...parts) => fs.readFileSync(path.join(REPO, 'dashboard', ...parts), 'utf8');

const failed = [];
function check(label, passed, detail) {
  let line = (passed ? 'ok   ' : 'FAIL ') + label;
  if (!passed && detail !== undefined) line += '  [' + detail + ']';
  console.log(line);
  if (!passed) failed.push(label);
}

const blankNode = () => ({ innerHTML: '', textContent: '', disabled: false, onclick: null });
const HTML_ENTITIES = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' };
const escapeHtml = (value) =>
  String(value == null ? '' : value).replace(/[&<>"']/g, (ch) => HTML_ENTITIES[ch]);
const fakeWindow = {
  t: (key, vars) => key + (vars ? JSON.stringify(vars) : ''),
  ic: (name) => '<i data-ic="' + name + '"></i>',
};

// The map status the stub server returns; tests mutate it between cases.
const mapStatus = {
  ok: true,
  exists: true,
  operations: 4,
  verified: 1,
  kind: 'openapi3',
  host: 'api.shop<b>.example',
  auth_style: 'X-API-Key: {key}',
  auth_applied: false,
  auth_owner: false,
};
const requestedUrls = [];
function stubFetch(url) {
  requestedUrls.push(url);
  return Promise.resolve({ json: () => Promise.resolve(mapStatus) });
}

let loadFailure = null;
try {
  new Function('window', 'document', 'fetch', dashboardText('api-map-menu.js'))(
    fakeWindow,
    {},
    stubFetch,
  );
} catch (error) {
  loadFailure = error;
}
check('api-map-menu.js loads without throwing', !loadFailure, loadFailure && loadFailure.message);
const apiMap = fakeWindow.NaotaApiMap;
check(
  'window.NaotaApiMap is exposed with html and wire',
  apiMap && typeof apiMap.html === 'function' && typeof apiMap.wire === 'function',
);

const settle = async () => {
  await new Promise((done) => setTimeout(done, 0));
  await new Promise((done) => setTimeout(done, 0));
};
// Wire the menu for one connection id; returns the status line node and the parts used.
async function openMenu(connectionId, deps, parts) {
  const nodes = Object.assign({ line: blankNode(), note: blankNode(), button: blankNode() }, parts);
  const modal = {
    querySelector: (selector) =>
      ({ '#cmMap': nodes.line, '#cmNote': nodes.note, '[data-m="apimap"]': nodes.button })[
        selector
      ] || null,
  };
  apiMap.wire(modal, { id: connectionId }, deps);
  await settle();
  return nodes;
}

async function main() {
  if (!apiMap) return;
  const customCard = apiMap.html({ id: 'http-api', api_gateway: true });
  check(
    'a custom API card gets a refresh button',
    customCard.includes('data-m="apimap"'),
    customCard,
  );
  check('and a status line', customCard.includes('id="cmMap"'), customCard);
  check('the explanation sits behind an (i)', customCard.includes('cs.api_map_info'), customCard);
  check(
    'every other card gets nothing',
    apiMap.html({ id: 'pancake-pos' }) === '' && apiMap.html(null) === '',
  );

  const refreshPosts = [];
  const deps = {
    esc: escapeHtml,
    ic: fakeWindow.ic,
    WARN_ICON: '!',
    postJson: (url, body) => {
      refreshPosts.push([url, body]);
      return Promise.resolve(Object.assign({}, mapStatus, { operations: 9 }));
    },
  };
  const first = await openMenu('gw 1', deps);
  const line = first.line;
  check(
    'opening the menu requests the map status of this connection',
    requestedUrls.some((url) => url === '/connect/api-map?id=gw%201'),
    requestedUrls.join(','),
  );
  check(
    'the status line shows the endpoint count',
    line.innerHTML.includes('cs.api_map_count'),
    line.innerHTML,
  );
  check(
    'and the host the key is sent to, escaped',
    line.innerHTML.includes('cs.api_map_key_to') && !line.innerHTML.includes('<b>'),
    line.innerHTML,
  );
  check(
    'a format the docs suggest but not applied shows as a hint',
    line.innerHTML.includes('cs.api_map_auth_hint'),
    line.innerHTML,
  );
  const refreshButton = first.button;
  check('the refresh button is wired', typeof refreshButton.onclick === 'function');
  if (typeof refreshButton.onclick === 'function') await refreshButton.onclick();
  check(
    'clicking it posts a refresh for this connection',
    refreshPosts.length === 1 &&
      refreshPosts[0][0] === '/connect/api-map/refresh' &&
      refreshPosts[0][1].id === 'gw 1',
    JSON.stringify(refreshPosts),
  );
  // The whole line passes through esc(), as console.js does for every t() result, which is why
  // the JSON quotes of this test's t() come out escaped as well.
  check('then the new count is shown', line.innerHTML.includes('&quot;n&quot;:9'), line.innerHTML);

  deps.postJson = () => Promise.resolve({ ok: false, error: 'No <OpenAPI> found' });
  await refreshButton.onclick();
  const note = first.note;
  check(
    'a failed refresh explains itself in the note, escaped',
    note.innerHTML.includes('!') && note.innerHTML.includes('&lt;OpenAPI&gt;'),
    note.innerHTML,
  );
  check('and the button is usable again', refreshButton.disabled === false);

  Object.assign(mapStatus, { exists: false, operations: 0 });
  const noMap = (await openMenu('gw2', deps)).line;
  check('with no map yet it says so', noMap.innerHTML.includes('cs.api_map_none'), noMap.innerHTML);

  Object.assign(mapStatus, { exists: true, auth_applied: true });
  const applied = (await openMenu('gw3', deps)).line;
  check(
    'an applied format is shown as the key format',
    applied.innerHTML.includes('cs.api_map_auth{') &&
      !applied.innerHTML.includes('cs.api_map_auth_hint'),
    applied.innerHTML,
  );

  mapStatus.auth_owner = true;
  const ownerSet = (await openMenu('gw4', deps)).line;
  check(
    'when the owner set the key format no suggestion is shown',
    !ownerSet.innerHTML.includes('X-API-Key') &&
      !ownerSet.innerHTML.includes('cs.api_map_auth{') &&
      !ownerSet.innerHTML.includes('cs.api_map_auth_hint'),
    ownerSet.innerHTML,
  );
  check(
    'the line says the owner set the key format, without its value',
    ownerSet.innerHTML.includes('cs.api_map_auth_owner'),
    ownerSet.innerHTML,
  );

  // No key format could be inferred: the server sends a reason code and the card explains it
  // in the owner's language, never by echoing the English note meant for the model.
  const reasonKeys = {
    pack: 'cs.api_map_auth_pack',
    several: 'cs.api_map_auth_several',
    unsupported: 'cs.api_map_auth_unsupported',
  };
  for (const [reason, key] of Object.entries(reasonKeys)) {
    Object.assign(mapStatus, {
      auth_owner: false,
      auth_style: '',
      auth_applied: false,
      auth_reason: reason,
      auth_note: 'english note for the model',
    });
    const explained = (await openMenu('gw5', deps)).line;
    check(
      'no inferred format: the card explains why (' + reason + ')',
      explained.innerHTML.includes(key) && !explained.innerHTML.includes('english note'),
      explained.innerHTML,
    );
  }

  const requiredKeys = ['none', 'count', 'key_to', 'auth', 'auth_hint', 'refresh']
    .concat(['refreshing', 'info', 'auth_pack', 'auth_several', 'auth_unsupported'])
    .map((suffix) => 'cs.api_map_' + suffix);
  for (const lang of ['vi', 'en']) {
    const dictionary = JSON.parse(dashboardText('i18n', lang + '.json'));
    for (const key of requiredKeys) {
      const value = dictionary[key];
      check(lang + '.json has ' + key, typeof value === 'string' && value.length > 0);
    }
  }

  const indexHtml = dashboardText('index.html');
  // Only the Connections page needs it, so it rides that page's lazy "packs" group (the page
  // waits for the group before drawing, see tests/js/test_startup_bundle_single_page.js)
  // rather than a start-up <script>.
  const lazyBlock = indexHtml.match(
    /<script id="naota-lazy" type="application\/json">([\s\S]*?)<\/script>/,
  );
  const lazyGroups = JSON.parse((lazyBlock || [])[1] || '{}');
  check(
    "the module loads with the Connections page's lazy group",
    (lazyGroups.packs || []).some((url) => url.split('?')[0] === '/static/api-map-menu.js'),
    JSON.stringify(lazyGroups.packs),
  );
  check(
    'and not at start-up',
    !/<script (?:defer )?src="\/static\/api-map-menu\.js/.test(indexHtml),
  );
  const consoleJs = dashboardText('console.js');
  check(
    'the account menu uses it',
    consoleJs.includes('NaotaApiMap.html(') && consoleJs.includes('NaotaApiMap.wire('),
  );
  check('the Connections page waits for that group', /mcp: \[['"]packs['"]\]/.test(consoleJs));
}

main().then(
  () => {
    if (failed.length) {
      console.log('\n' + failed.length + ' failed');
      process.exit(1);
    }
    console.log('\nall passed');
  },
  (error) => {
    console.log('FAIL threw: ' + ((error && error.stack) || error));
    process.exit(1);
  },
);
