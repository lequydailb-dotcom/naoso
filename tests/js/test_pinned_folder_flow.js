/* The pinned-folder flow, driven through the REAL composer-folder.js on top of a small fake DOM.
   Source canaries cannot see these paths: a pin held before the chat exists, the claim on the
   first send, switching brains, the tooltip for a folder inside the brain, a claim the server
   refuses, extra folders, and the rows of the panel.

       node tests/js/test_pinned_folder_flow.js
*/
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const MODULE_SOURCE = fs.readFileSync(
  path.join(__dirname, '../../dashboard/composer-folder.js'),
  'utf8',
);

const failures = [];
function check(label, passed, detail) {
  const note = !passed && detail ? '  ' + detail : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failures.push(label);
}

// A node that knows its parent and children, enough for insertBefore / remove / sibling lookups.
// Every node with an id is indexed in `byId` while it is attached.
function makeNodeFactory(byId) {
  const siblingsOf = (node) => (node.parentElement ? node.parentElement.children : []);
  function createNode(id) {
    const classSet = new Set();
    const node = {
      id: id || '',
      children: [],
      attrs: {},
      innerHTML: '',
      title: '',
      parentElement: null,
      classList: {
        set: classSet,
        toggle(name, on) {
          if (on) classSet.add(name);
          else classSet.delete(name);
        },
        contains: (name) => classSet.has(name),
      },
      setAttribute(key, value) {
        this.attrs[key] = value;
      },
      getAttribute(key) {
        return this.attrs[key];
      },
      addEventListener() {},
      remove() {
        const parent = this.parentElement;
        if (parent) {
          parent.children.splice(parent.children.indexOf(this), 1);
          this.parentElement = null;
        }
        delete byId[this.id];
      },
      insertBefore(child, before) {
        if (child.parentElement) child.remove();
        const at = before ? this.children.indexOf(before) : -1;
        if (at >= 0) this.children.splice(at, 0, child);
        else this.children.push(child);
        child.parentElement = this;
        byId[child.id] = child;
      },
      get previousElementSibling() {
        const list = siblingsOf(this);
        return list[list.indexOf(this) - 1] || null;
      },
      get nextSibling() {
        const list = siblingsOf(this);
        return list[list.indexOf(this) + 1] || null;
      },
      get firstChild() {
        return this.children[0] || null;
      },
    };
    if (id) byId[id] = node;
    return node;
  }
  return createNode;
}

// Builds a page with the module loaded. `replies` maps a URL fragment to the JSON the fake
// server answers with; anything else gets an empty folder.
function loadModule() {
  const byId = {};
  const createNode = makeNodeFactory(byId);
  // The chip goes into the row under the composer card (#cpCtx), ahead of any GitHub repo chip.
  const tray = createNode('cpCtx');
  tray.hidden = true;
  tray.insertBefore(createNode('ghChip'), null);

  const page = {
    brain: 'D:/brains/A',
    sid: '',
    calls: [],
    replies: {},
    notes: [],
    events: [],
    registered: null,
    host: tray,
    chip: () => byId.pinChip || null,
  };
  const stubWindow = {
    t: (key, values) => key + (values ? JSON.stringify(values) : ''),
    NaotaSessions: { brain: () => page.brain, current: () => page.sid },
    NaotaComposerMenu: {
      register(item) {
        page.registered = item;
      },
      openItem() {},
      icon: { folder: '<svg></svg>' },
    },
    NaotaAttach: {
      note(text) {
        page.notes.push(text);
      },
    },
    matchMedia: () => ({ matches: false }),
    addEventListener() {},
    dispatchEvent(event) {
      page.events.push(event);
    },
  };
  function fakeFetch(url, options) {
    page.calls.push({ url, body: options && options.body && options.body.data });
    const fragment = Object.keys(page.replies).find((key) => url.indexOf(key) !== -1);
    const payload = fragment ? page.replies[fragment] : { ok: true, folder: null };
    return Promise.resolve({ json: () => Promise.resolve(payload) });
  }
  const sandbox = vm.createContext({
    window: stubWindow,
    document: {
      readyState: 'complete',
      getElementById: (id) => byId[id] || null,
      createElement: () => createNode(''),
    },
    CustomEvent: function (type, init) {
      this.type = type;
      this.detail = init && init.detail;
    },
    FormData: function () {
      this.data = {};
      this.append = (key, value) => {
        this.data[key] = value;
      };
    },
    fetch: fakeFetch,
    setTimeout,
    clearTimeout,
    console,
  });
  vm.runInContext(MODULE_SOURCE, sandbox);
  page.api = stubWindow.NaotaPinnedFolder;
  return page;
}

async function heldPinIsClaimedOnFirstSend() {
  // Pinning on an empty chat only holds the folder: the chip appears, nothing is sent.
  const page = loadModule();
  await page.api.pin('projects/shop');
  const chip = page.chip();
  check(
    'pin on an empty chat is held: chip shows, no request sent',
    chip && /shop/.test(chip.innerHTML) && page.calls.length === 0,
  );
  // The tray (#cpCtx, sitting on top of the composer card) lists the folder before the GitHub
  // repos, and with both present it carries .is-two.
  const [firstChip, secondChip] = page.host.children;
  check(
    'the folder chip lands first in the tray, before the repo chip',
    firstChip === chip && secondChip && secondChip.id === 'ghChip' && page.host.hidden === false,
  );
  check('folder and repos together mark the row .is-two', page.host.classList.contains('is-two'));
  check(
    'claimPending without a session id returns null and keeps the pin',
    page.api.claimPending(null) === null && page.calls.length === 0,
  );

  page.replies['/pin'] = {
    ok: true,
    folder: { id: '1', name: 'shop', path: 'D:/brains/A/projects/shop', exists: true },
    in_brain: true,
    extra_folders: [],
  };
  const claim = page.api.claimPending('s1');
  check(
    'claimPending with the new session id returns a promise the first send can wait for',
    claim && typeof claim.then === 'function',
  );
  await claim;
  const [firstCall] = page.calls;
  check(
    'the claim posts the held path to that session',
    page.calls.length === 1 &&
      /\/coding\/session\/s1\/pin/.test(firstCall.url) &&
      firstCall.body.path === 'projects/shop',
  );
  check(
    'nothing held any more: the next claim returns null (no delay)',
    page.api.claimPending('s2') === null,
  );
}

async function heldPinStaysInItsBrain() {
  const page = loadModule();
  await page.api.pin('projects/shop');
  page.brain = 'D:/brains/B';
  check(
    'after a brain switch the held pin is dropped instead of binding in the other brain',
    page.api.claimPending('s1') === null && page.calls.length === 0,
  );
  await page.api.refresh();
  check('and the chip is cleared on the next refresh', !page.chip());
  const tray = page.host;
  check(
    'with the folder gone the repo chip stands alone: no .is-two, the row still shows',
    !tray.classList.contains('is-two') && tray.hidden === false && tray.children.length === 1,
  );
}

async function tooltipKnowsInsideFromOutside() {
  const page = loadModule();
  await page.api.pin('D:/brains/A/projects/site');
  const insideTitle = page.chip() && page.chip().title;
  check(
    "an absolute folder inside the brain is not labelled 'outside the brain'",
    page.chip() && insideTitle.indexOf('cp.pin_outside') === -1,
    insideTitle,
  );
  await page.api.pin('E:/elsewhere/repo');
  check(
    'a folder outside the brain says only CLI brains can work there',
    page.chip().title.indexOf('cp.pin_outside') !== -1,
  );
}

async function refusedClaimExplainsWhy() {
  const page = loadModule();
  await page.api.pin('projects/gone');
  page.replies['/pin'] = { ok: false, error: 'Folder does not exist' };
  await page.api.claimPending('s1');
  check(
    "a failed claim clears the chip and shows the server's reason",
    !page.chip() && page.notes.indexOf('Folder does not exist') !== -1,
    JSON.stringify(page.notes),
  );
}

// Returns the page so the panel step can reuse the folder bound here.
async function extraFoldersShowAsCount() {
  const page = loadModule();
  page.sid = 's9';
  page.replies['/coding/session/s9'] = {
    folder: { id: '1', name: 'app', path: 'D:/x/app', exists: true },
    in_brain: false,
    extra_folders: ['lib', 'docs'],
  };
  await page.api.refresh();
  const chip = page.chip();
  check(
    'extra folders show as +N on the chip',
    chip && /\+2/.test(chip.innerHTML),
    chip && chip.innerHTML,
  );
  const title = page.chip().title;
  check(
    'the tooltip names the extra folders',
    title.indexOf('lib') !== -1 && title.indexOf('docs') !== -1,
    title,
  );
  return page;
}

// The current folder gets a row of its own, apart from Unpin, and the search only asks for folders.
function panelRows(page) {
  const searchInput = { value: '', focus() {}, addEventListener() {} };
  const panelBox = {
    innerHTML: '',
    addEventListener() {},
    querySelector: (selector) =>
      selector === '.cp-search' ? searchInput : { innerHTML: '', textContent: '' },
  };
  page.registered.panel(panelBox, { close() {} });
  const markup = panelBox.innerHTML;
  check(
    'panel shows the current folder as its own row',
    /class="cp-mi cp-pin-current"[^>]*>[\s\S]*app/.test(markup),
    markup.slice(0, 300),
  );
  check(
    'panel keeps Unpin as a separate button',
    /<button type="button" class="cp-mi" data-unpin="1">/.test(markup),
  );
  check(
    'folder search asks the server for folders only',
    MODULE_SOURCE.indexOf('only_dirs=true') !== -1 &&
      MODULE_SOURCE.indexOf('include_dirs=true') === -1,
  );
}

async function main() {
  await heldPinIsClaimedOnFirstSend();
  await heldPinStaysInItsBrain();
  await tooltipKnowsInsideFromOutside();
  await refusedClaimExplainsWhy();
  panelRows(await extraFoldersShowAsCount());

  if (failures.length) {
    console.log('\nFAIL - test_pinned_folder_flow: ' + failures.length);
    process.exit(1);
  }
  console.log('\nOK - test_pinned_folder_flow: all pass');
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
