/* The account form a plugin declares (`TOKEN_FORM`, stored as `k.token_form`), as drawn by
   drawTokenForm in dashboard/conversations.js.

   Run: node tests/js/test_declared_token_form.js

   The real function is lifted out of conversations.js and pointed at a small fake DOM, so no
   browser is needed. What is checked, by the number that prefixes each line of output:
   1. A select with no inputs fetches its list (GET) as soon as the form opens, and on a new form
      `auto_single` chooses the item when the list has exactly one.
   2. While `hidden_when` hides a field its value is cleared and it is not required.
   3. A select that depends on other fields sends them in a POST form body, so a typed key never
      lands in a URL; `fill` copies parts of the chosen item into other fields.
   4. token() returns a single JSON object with the fields marked to send (`send: false` fields
      are dropped) and throws when a required field is empty.
   5. Editing: every field, the workspace select included, starts from the stored account. With
      nothing touched the token is "" (keep as is); after any change it is the full object, so a
      new secret alone does not lose the workspace.
   6. `generate`: the Generate button writes a random 64 character hex secret, reveals it and
      counts as a change.
   7. Duplicates: an item on a network that a core channel already answers is never chosen
      automatically, carries a marker in the list, and once chosen shows a warning whose checkbox
      must be ticked before token() succeeds. The stored choice of an edit is not questioned.
   8. `open_connections`: such a select gets an Open Connections button that closes the form and
      goes to the Connections page; other selects get no button.
   9. A list fetched by its own button after the owner typed its inputs (Pancake: Page ID and
      token, then Check page) still picks a lone item. A list that loads by itself never picks
      once the owner has typed: a key pasted while the connection list is still loading stays. */
const fs = require('fs');
const path = require('path');

const CONVERSATIONS_JS = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'conversations.js'),
  'utf8',
);

const failed = [];
function check(label, passed, detail) {
  const suffix = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

const fnStart = CONVERSATIONS_JS.indexOf('\tfunction drawTokenForm(');
const fnEnd = CONVERSATIONS_JS.indexOf('\t// {network: label of the core channel');
check('drawTokenForm found', fnStart > 0 && fnEnd > fnStart);
const FN_SOURCE = CONVERSATIONS_JS.slice(fnStart, fnEnd);

// ===== Fake DOM: just enough to read back the markup drawTokenForm produces =====

function parseAttributes(text) {
  const found = {};
  text.replace(/([a-z-]+)="([^"]*)"/g, (_, name, raw) => {
    found[name] = raw.replace(/&quot;/g, '"').replace(/&amp;/g, '&');
  });
  return found;
}

// A <select>: writing innerHTML rebuilds options and selects the first, as a browser would.
function makeSelectLive(el) {
  Object.defineProperty(el, 'innerHTML', {
    get: () => '',
    set(markup) {
      el.options = [];
      markup.replace(/<option([^>]*)>([^<]*)<\/option>/g, (_, attrText, text) => {
        const optAttrs = parseAttributes(attrText);
        const dataset = optAttrs['data-i'] != null ? { i: optAttrs['data-i'] } : {};
        el.options.push({ value: optAttrs.value || '', text, dataset });
      });
      el.selectedIndex = 0;
      el.value = el.options.length ? el.options[0].value : '';
    },
  });
  Object.defineProperty(el, '_v', { value: null, writable: true });
}

// The duplicate warning box: filled in later, and holds the acknowledge checkbox.
function makeWarningBoxLive(el) {
  el.kids = [];
  Object.defineProperty(el, 'innerHTML', {
    get: () => el.html || '',
    set(markup) {
      el.kids = [];
      el.html = markup;
      markup.replace(/<input([^>]*)>/g, (_, attrText) => {
        const ack = parseAttributes(attrText)['data-ack'];
        el.kids.push({ dataset: { ack }, checked: false });
      });
    },
  });
  el.querySelector = (selector) => {
    const match = /^\[data-ack="(.+)"\]$/.exec(selector);
    if (!match) return null;
    return el.kids.find((kid) => kid.dataset.ack === match[1]) || null;
  };
}

function fakeElement(tag, attributes, parent) {
  const el = {
    tag,
    parent,
    id: attributes.id || '',
    cls: attributes.class || '',
    value: attributes.value || '',
    type: attributes.type || '',
    dataset: {},
    hidden: false,
    disabled: false,
    options: [],
    selectedIndex: 0,
  };
  for (const name of Object.keys(attributes)) {
    if (name.startsWith('data-')) el.dataset[name.slice(5)] = attributes[name];
  }
  if (tag === 'select') makeSelectLive(el);
  if (tag === 'div' && el.dataset.dup != null) makeWarningBoxLive(el);
  return el;
}

// The element the form is mounted in. Assigning innerHTML flattens the markup into a list of
// elements; anything after a .ht-ftk wrapper records that wrapper as its parent.
function makeMount() {
  const mount = { nodes: [] };
  Object.defineProperty(mount, 'innerHTML', {
    get: () => '',
    set(markup) {
      mount.nodes = [];
      let wrapper = null;
      markup.replace(/<(div|select|input|button)([^>]*)>/g, (_, tag, attrText) => {
        const attributes = parseAttributes(attrText);
        const el = fakeElement(tag, attributes, wrapper);
        if (tag === 'div' && (attributes.class || '') === 'ht-ftk') wrapper = el;
        mount.nodes.push(el);
      });
    },
  });
  mount.querySelector = (selector) => {
    const find = (test) => mount.nodes.find(test) || null;
    let match = /^#(.+)$/.exec(selector);
    if (match) return find((el) => el.id === match[1]);
    match = /^\.ht-ftk\[data-k="(.+)"\]$/.exec(selector);
    if (match) return find((el) => el.cls === 'ht-ftk' && el.dataset.k === match[1]);
    match = /^\[data-(st|load|gen|copy|dup|conn)="(.+)"\]$/.exec(selector);
    if (match) return find((el) => el.dataset[match[1]] === match[2]);
    return null;
  };
  return mount;
}

// Choose an option the way a browser keeps value and selectedIndex in step.
function choose(select, value) {
  select.value = value;
  select.selectedIndex = select.options.findIndex((opt) => opt.value === value);
}

// ===== Fake network and page globals handed to drawTokenForm =====

const requests = [];
const RESPONSES = {
  '/ext/p/connections': { connections: [{ id: 'ws1', label: 'Shop' }] },
  '/ext/p/accounts': { accounts: [{ id: 'acc9', username: 'shop', platform: 'tiktok' }] },
  '/ext/p/mixed': { accounts: [{ id: 'ig1', username: 'shop.ig', platform: 'instagram' }] },
  '/ext/p/check': { pages: [{ id: 'spo_1', name: 'Shop · Shopee', network: 'shopee' }] },
};
const delayMs = {}; // url -> how long its answer is held back (the owner keeps typing)
async function fakeApi(url, opts) {
  requests.push({ url, opts });
  if (delayMs[url]) await new Promise((resolve) => setTimeout(resolve, delayMs[url]));
  return RESPONSES[url];
}
const navigatedTo = [];
const fakeWindow = {
  t: (key, vars) => key + (vars ? ':' + JSON.stringify(vars) : ''),
  crypto: require('crypto').webcrypto,
  NaotaNav: { go: (page) => navigatedTo.push(page) },
};
function escapeHtml(value) {
  return String(value == null ? '' : value)
    .replace(/&/g, '&amp;')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;');
}
// Secret inputs are masked text; the mask comes from the SECRET constant of the same file.
const SECRET_LINE = (CONVERSATIONS_JS.match(/var SECRET = '[^']+';/) || [''])[0];
const drawTokenForm = new Function(
  'api',
  'fd',
  'esc',
  'window',
  'infoBtn',
  'infoBody',
  'ic',
  SECRET_LINE + '\n' + FN_SOURCE + '\nreturn drawTokenForm;',
)(
  fakeApi,
  (fields) => ({ form: fields }),
  escapeHtml,
  fakeWindow,
  () => '',
  (inner) => '<div>' + inner + '</div>',
  () => '',
);

// ===== Form specs used below =====

const workspaceSelect = (required) => ({
  key: 'connection_id',
  type: 'select',
  label: 'WS',
  send: true,
  required,
  initial: 'meta.connection_id',
  options: {
    url: '/ext/p/connections',
    list: 'connections',
    value: 'id',
    label: '{label}',
    from: [],
    fill: {},
    auto_single: true,
  },
});

const MAIN_SPEC = {
  fields: [
    workspaceSelect(false),
    {
      key: 'api_key',
      type: 'password',
      label: 'API key',
      send: true,
      required: false,
      required_unless: 'connection_id',
      hidden_when: 'connection_id',
    },
    {
      key: 'account',
      type: 'select',
      label: 'Acc',
      send: false,
      required: false,
      options: {
        url: '/ext/p/accounts',
        list: 'accounts',
        value: 'id',
        label: '@{username} ({platform})',
        from: ['connection_id', 'api_key'],
        fill: { account_id: 'id', username: 'username' },
        auto_single: false,
      },
    },
    {
      key: 'account_id',
      type: 'text',
      label: 'Account ID',
      send: true,
      required: true,
      initial: 'meta.account_id',
    },
    {
      key: 'username',
      type: 'text',
      label: 'Username',
      send: true,
      required: true,
      initial: 'external_id',
    },
    {
      key: 'secret',
      type: 'password',
      label: 'Secret',
      send: true,
      required: false,
      generate: true,
    },
  ],
};

// A single workspace whose single account is on Instagram, which Messenger (a core channel)
// already answers.
const DUPLICATE_SPEC = {
  fields: [
    workspaceSelect(true),
    {
      key: 'account_id',
      type: 'select',
      label: 'Acc',
      send: true,
      required: true,
      initial: 'meta.account_id',
      options: {
        url: '/ext/p/mixed',
        list: 'accounts',
        value: 'id',
        label: '@{username}',
        from: ['connection_id'],
        fill: {},
        auto_single: true,
        network: 'platform',
      },
    },
  ],
};
const CORE_NETWORKS = { instagram: 'Messenger', facebook: 'Messenger' };

const CONNECTIONS_SPEC = {
  fields: [
    {
      key: 'connection',
      type: 'select',
      label: 'Number',
      send: true,
      required: true,
      options: {
        url: '/ext/p/connections',
        list: 'connections',
        value: 'id',
        label: '{label}',
        from: [],
        fill: {},
        auto_single: true,
        open_connections: true,
      },
    },
  ],
};

const CHECK_PAGE_SPEC = {
  fields: [
    { key: 'page_id', type: 'text', label: 'Page ID', send: true, required: true },
    { key: 'page_access_token', type: 'password', label: 'Token', send: true, required: true },
    {
      key: 'page',
      type: 'select',
      label: 'Page',
      send: false,
      required: true,
      options: {
        url: '/ext/p/check',
        list: 'pages',
        value: 'id',
        label: '{name}',
        from: ['page_id', 'page_access_token'],
        fill: {},
        auto_single: true,
        network: 'network',
      },
    },
  ],
};

const STORED_ACCOUNT = { external_id: 'shop', meta: { account_id: 'acc9', connection_id: 'ws1' } };

// ===== Helpers for the scenarios =====

async function flush(times) {
  for (let i = 0; i < times; i++) await new Promise((resolve) => setTimeout(resolve, 0));
}
const fieldIn = (mount) => (key) => mount.querySelector('#htF_' + key);
const isHidden = (mount, key) => mount.querySelector('.ht-ftk[data-k="' + key + '"]').hidden;

// The message token() throws, or '' when it succeeds.
function tokenError(form) {
  try {
    form.token();
  } catch (err) {
    return err.message;
  }
  return '';
}

async function scenarioAddForm() {
  const mount = makeMount();
  const form = drawTokenForm(mount, MAIN_SPEC, null);
  await flush(3);
  const field = fieldIn(mount);
  check(
    '1. the workspace list is requested with a plain GET',
    requests[0] && requests[0].url === '/ext/p/connections' && !requests[0].opts,
  );
  check(
    '1. auto_single chose the lone workspace',
    field('connection_id').value === 'ws1',
    field('connection_id').value,
  );
  check('2. the API key is hidden once a workspace is set', isHidden(mount, 'api_key') === true);
  const accountsCall = requests.find((req) => req.url === '/ext/p/accounts');
  check(
    '3. the dependent account list was POSTed with the workspace',
    accountsCall &&
      accountsCall.opts.method === 'POST' &&
      accountsCall.opts.body.form.connection_id === 'ws1',
    JSON.stringify(accountsCall),
  );
  check(
    '3. no URL ever carries the key',
    requests.every((req) => !/api_key|ws1/.test(req.url)),
  );
  let error = tokenError(form);
  check(
    '4. token() names the empty required fields',
    /Account ID/.test(error) && /Username/.test(error) && !/API key/.test(error),
    error,
  );
  choose(field('account'), 'acc9');
  field('account').onchange();
  check(
    '3. fill put the account id and username in place',
    field('account_id').value === 'acc9' && field('username').value === 'shop',
  );
  field('secret').value = 's3cret';
  field('secret').oninput();
  const token = JSON.parse(form.token());
  const expected = { connection_id: 'ws1', account_id: 'acc9', username: 'shop', secret: 's3cret' };
  check(
    '4. a single JSON token without the send:false field',
    JSON.stringify(token) === JSON.stringify(expected),
    JSON.stringify(token),
  );

  // Clearing the workspace brings the API key back, now as a required field.
  choose(field('connection_id'), '');
  field('connection_id').onchange();
  check('2. without a workspace the API key is visible', isHidden(mount, 'api_key') === false);
  error = tokenError(form);
  check('2. without a workspace the API key is required', /API key/.test(error), error);
  return mount;
}

async function scenarioEditForm() {
  requests.length = 0;
  const mount = makeMount();
  const form = drawTokenForm(mount, MAIN_SPEC, STORED_ACCOUNT);
  await flush(2);
  const field = fieldIn(mount);
  check(
    '5. editing starts from the stored values',
    field('account_id').value === 'acc9' && field('username').value === 'shop',
  );
  check(
    '5. the stored workspace is selected',
    field('connection_id').value === 'ws1',
    field('connection_id').value,
  );
  check('5. the stored workspace keeps the API key hidden', isHidden(mount, 'api_key') === true);
  check('5. nothing changed means an empty token', form.token() === '');
  field('secret').value = 'new';
  field('secret').oninput();
  const token = JSON.parse(form.token());
  check(
    '5. a new secret alone still carries the workspace',
    token.connection_id === 'ws1' && token.secret === 'new' && token.account_id === 'acc9',
    JSON.stringify(token),
  );
}

async function scenarioGeneratedSecret() {
  const mount = makeMount();
  const form = drawTokenForm(mount, MAIN_SPEC, null);
  await flush(2);
  const secretBox = mount.querySelector('#htF_secret');
  const generate = () => mount.querySelector('[data-gen="secret"]').onclick();
  check(
    '6. Generate and Copy buttons are drawn for the secret',
    !!mount.querySelector('[data-gen="secret"]') && !!mount.querySelector('[data-copy="secret"]'),
  );
  check(
    '6. ordinary fields have no Generate button',
    !mount.querySelector('[data-gen="account_id"]'),
  );
  check('6. the secret is masked until generated', secretBox.dataset.secret !== 'shown');
  generate();
  const firstValue = secretBox.value;
  check('6. the value is 64 hex characters', /^[0-9a-f]{64}$/.test(firstValue), firstValue);
  check('6. the value is revealed after generating', secretBox.dataset.secret === 'shown');
  generate();
  check(
    '6. pressing again gives a different value',
    secretBox.value !== firstValue && /^[0-9a-f]{64}$/.test(secretBox.value),
  );
  mount.querySelector('#htF_account_id').value = 'a';
  mount.querySelector('#htF_username').value = 'u';
  check(
    '6. the generated value goes into the token',
    JSON.parse(form.token()).secret === secretBox.value,
  );

  const editMount = makeMount();
  const editForm = drawTokenForm(editMount, MAIN_SPEC, {
    external_id: 'shop',
    meta: { account_id: 'acc9', connection_id: 'ws1' },
  });
  await flush(2);
  editMount.querySelector('[data-gen="secret"]').onclick();
  check(
    '6. generating on an edit sends the new secret',
    JSON.parse(editForm.token()).secret === editMount.querySelector('#htF_secret').value,
  );
}

async function scenarioDuplicateWarning() {
  const mount = makeMount();
  const form = drawTokenForm(mount, DUPLICATE_SPEC, null, null, CORE_NETWORKS);
  await flush(3);
  const accountSelect = mount.querySelector('#htF_account_id');
  const warning = mount.querySelector('[data-dup="account_id"]');
  const secondOption = accountSelect.options[1];
  check(
    '7. an account a core channel covers is not auto-chosen, even as the only one',
    accountSelect.value === '',
    accountSelect.value,
  );
  check(
    '7. the covered account is flagged in the list',
    /ht\.dup_option/.test(secondOption && secondOption.text),
    secondOption && secondOption.text,
  );
  check('7. the warning stays hidden before any choice', warning.hidden === true);
  choose(accountSelect, 'ig1');
  accountSelect.onchange();
  check(
    '7. choosing it reveals the warning',
    warning.hidden === false &&
      /ht\.dup_title/.test(warning.innerHTML) &&
      /Messenger/.test(warning.innerHTML),
  );
  const error = tokenError(form);
  check('7. token() refuses until the box is ticked', /ht\.dup_need_ack/.test(error), error);
  warning.querySelector('[data-ack="account_id"]').checked = true;
  check(
    '7. once ticked the token is given and the network recorded',
    JSON.parse(form.token()).account_id === 'ig1' && form.ackedNetwork() === 'instagram',
  );
  choose(accountSelect, '');
  accountSelect.onchange();
  check(
    '7. clearing the choice hides the warning again',
    warning.hidden === true && form.ackedNetwork() === '',
  );

  // No core channel covers Instagram here, so the lone account is chosen as usual.
  const plainMount = makeMount();
  drawTokenForm(plainMount, DUPLICATE_SPEC, null, null, {});
  await flush(3);
  check(
    '7. an uncovered network still gets auto_single',
    plainMount.querySelector('#htF_account_id').value === 'ig1',
  );

  // Editing an account already stored on Instagram: its stored choice is not questioned.
  const editMount = makeMount();
  const editForm = drawTokenForm(
    editMount,
    DUPLICATE_SPEC,
    { external_id: 'shop.ig', meta: { account_id: 'ig1', connection_id: 'ws1' } },
    null,
    CORE_NETWORKS,
  );
  await flush(4);
  check(
    '7. the edit brings back the stored covered account',
    editMount.querySelector('#htF_account_id').value === 'ig1',
  );
  check(
    '7. no warning for the stored choice of an edit',
    editMount.querySelector('[data-dup="account_id"]').hidden === true &&
      editForm.ackedNetwork() === '',
  );
}

async function scenarioOpenConnections(addFormMount) {
  const mount = makeMount();
  const modal = {
    parentNode: {
      removed: [],
      removeChild(child) {
        this.removed.push(child);
      },
    },
  };
  mount.closest = (selector) => (selector === '.ht-modal' ? modal : null);
  drawTokenForm(mount, CONNECTIONS_SPEC, null);
  await flush(2);
  const openButton = mount.querySelector('[data-conn="connection"]');
  check('8. an Open Connections button sits next to the select', !!openButton);
  check(
    '8. selects without the flag have no such button',
    !addFormMount.querySelector('[data-conn="connection_id"]') &&
      !addFormMount.querySelector('[data-conn="account"]'),
  );
  openButton.onclick();
  check(
    '8. pressing it closes the form and goes to Connections',
    modal.parentNode.removed[0] === modal && navigatedTo.join() === 'mcp',
    navigatedTo.join(),
  );
}

async function scenarioLoadAfterTyping() {
  const mount = makeMount();
  const form = drawTokenForm(mount, CHECK_PAGE_SPEC, null, null, CORE_NETWORKS);
  const type = (key, text) => {
    const box = mount.querySelector('#htF_' + key);
    box.value = text;
    box.oninput();
  };
  type('page_id', 'spo_1');
  type('page_access_token', 'tok');
  mount.querySelector('[data-load="page"]').onclick();
  await flush(2);
  check(
    '9. Check page after typing chooses the lone page',
    mount.querySelector('#htF_page').value === 'spo_1',
    mount.querySelector('#htF_page').value,
  );
  check('9. and the token is complete', JSON.parse(form.token()).page_id === 'spo_1');

  // The workspace list answers slowly and the owner pastes a key before it arrives.
  delayMs['/ext/p/connections'] = 30;
  const slowMount = makeMount();
  drawTokenForm(slowMount, MAIN_SPEC, null);
  const keyBox = slowMount.querySelector('#htF_api_key');
  keyBox.value = 'sk-owner-pasted';
  keyBox.oninput();
  await new Promise((resolve) => setTimeout(resolve, 60));
  await flush(1);
  delete delayMs['/ext/p/connections'];
  const workspaceValue = slowMount.querySelector('#htF_connection_id').value;
  check(
    '9. a key pasted during the slow load is kept',
    slowMount.querySelector('#htF_api_key').value === 'sk-owner-pasted' &&
      workspaceValue === '' &&
      isHidden(slowMount, 'api_key') === false,
    workspaceValue + '/' + slowMount.querySelector('#htF_api_key').value,
  );
}

(async () => {
  const addFormMount = await scenarioAddForm();
  await scenarioEditForm();
  await scenarioGeneratedSecret();
  await scenarioDuplicateWarning();
  await scenarioOpenConnections(addFormMount);
  await scenarioLoadAfterTyping();

  console.log('\n' + (failed.length ? failed.length + ' FAIL' : 'ALL OK'));
  process.exit(failed.length ? 1 : 0);
})();
