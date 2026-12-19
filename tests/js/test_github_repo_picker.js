/* Repo chip and repo picker, exercised on the real dashboard/github-connect.js inside a tiny fake DOM.

   Run: node tests/js/test_github_repo_picker.js

A user asked for a plain X on the chat chip and in the picker, and for a picker that is harder to
misuse. The old picker posted the chat's FULL repo list on every tick. When one repo still had
unsaved work the server rejected that whole list, the picker reverted every tick (the new repo
too), and there was no way on screen to drop the risky repo regardless. This file pins down:
  1. one tap attaches a single repo (`add=`) and one X detaches a single repo (`/detach`), never the full list;
  2. a rejected detach leaves the freshly added repo alone and asks on that row whether to keep or force it;
  3. tapping an already chosen row is a no-op, only its X detaches;
  4. the composer chip carries an X, and on a risky repo that X opens the picker on the question;
  5. a chat without a session keeps its picks locally until the first message is sent.
*/
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const ROOT = path.join(__dirname, '../..');
const readText = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');
const SRC = readText('dashboard/github-connect.js');
const gh = require(path.join(ROOT, 'dashboard/github-connect.js'));
const vi = JSON.parse(readText('dashboard/i18n/vi.json'));
const en = JSON.parse(readText('dashboard/i18n/en.json'));

const failed = [];
function check(label, passed, detail) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label + (!passed && detail ? '  ' + detail : ''));
  if (!passed) failed.push(label);
}

/* Let queued promise chains (fake fetch -> json -> render) run to the end. */
async function settle() {
  for (let round = 0; round < 12; round += 1) {
    await new Promise((done) => setTimeout(done, 0));
  }
}

const countMatches = (html, re) => (html.match(re) || []).length;

// Pure helpers first: no page needed.
const dirtyAsk = gh.askSpec({ risk: 'dirty' });
check(
  'unsaved edits: the question says they are deleted, the button says so too',
  dirtyAsk.text === 'gh.ask_dirty' && dirtyAsk.go === 'gh.ask_drop',
);
const unpushedAsk = gh.askSpec({ risk: 'unpushed', count: 3 });
check(
  'unpushed commits: another question, with their count',
  unpushedAsk.text === 'gh.ask_unpushed' &&
    unpushedAsk.n === 3 &&
    gh.askSpec({ risk: 'unpushed' }).go === 'gh.ask_go',
);
const singleLabel = gh.removeLabel(['a/x']);
const multiLabel = gh.removeLabel(['a/x', 'a/y']);
check(
  "the chip's X names one repo, or counts several",
  singleLabel.key === 'gh.remove_chat' &&
    singleLabel.vars.name === 'a/x' &&
    multiLabel.key === 'gh.remove_all' &&
    multiLabel.vars.n === 2,
);

const PICKER_TEXT_KEYS = [
  'gh.remove_one',
  'gh.remove_chat',
  'gh.remove_all',
  'gh.add_one',
  'gh.adding',
  'gh.removing',
  'gh.ask_dirty',
  'gh.ask_unpushed',
  'gh.ask_keep',
  'gh.ask_drop',
  'gh.ask_go',
];
const fitsOutsideInfo = (text) => !!text && text.length <= 100;
for (const key of PICKER_TEXT_KEYS) {
  check(
    'text ' + key + ' in vi and en, short enough to stand outside an (i)',
    fitsOutsideInfo(vi[key]) && fitsOutsideInfo(en[key]),
  );
}

/* A class list good enough for toggle/contains. */
function fakeClassList() {
  const names = new Set();
  return {
    set: names,
    add: (name) => names.add(name),
    remove: (name) => names.delete(name),
    toggle: (name, on) => (on ? names.add(name) : names.delete(name)),
    contains: (name) => names.has(name),
  };
}

/* Builds the fake server and fake page, loads the script, and returns a handle to drive it. */
function buildPage(options) {
  const opts = options || {};
  const registry = {};

  function makeNode(id) {
    const node = {
      id: id || '',
      children: [],
      attrs: {},
      innerHTML: '',
      title: '',
      className: '',
      parentElement: null,
      handlers: {},
      classList: fakeClassList(),
      setAttribute(name, value) {
        node.attrs[name] = value;
      },
      getAttribute: (name) => node.attrs[name],
      addEventListener(type, handler) {
        node.handlers[type] = handler;
      },
      remove() {
        const parent = node.parentElement;
        if (parent) {
          parent.children.splice(parent.children.indexOf(node), 1);
          node.parentElement = null;
        }
        delete registry[node.id];
      },
      appendChild(child) {
        if (child.parentElement) child.remove();
        node.children.push(child);
        child.parentElement = node;
        registry[child.id] = child;
      },
      get nextElementSibling() {
        const siblings = node.parentElement ? node.parentElement.children : [];
        return siblings[siblings.indexOf(node) + 1] || null;
      },
    };
    if (id) registry[id] = node;
    return node;
  }

  const contextHost = makeNode('cpCtx');
  contextHost.hidden = true;

  // Server state: the repos attached to the chat, and which of them would lose work on detach.
  const page = {
    sid: opts.sid || '',
    attached: (opts.attached || []).slice(),
    dirty: opts.dirty || {},
    calls: [],
    opened: [],
    notes: [],
    host: contextHost,
  };

  const sessionView = () => ({
    ok: true,
    repos: page.attached.map((name) => ({
      full_name: name,
      default_branch: 'main',
      base_branch: 'main',
    })),
    icon: null,
  });

  function detach(form) {
    const risk = page.dirty[form.full_name];
    if (risk && form.force !== '1') {
      return {
        ok: false,
        error: 'refused',
        code: 'work_at_risk',
        full_name: form.full_name,
        risk,
        count: 2,
      };
    }
    page.attached = page.attached.filter((name) => name !== form.full_name);
    return { ok: true, detached: true };
  }

  function saveRepos(form) {
    if (!form.add) {
      page.attached = String(form.repos || '')
        .split(',')
        .filter(Boolean);
    } else if (!page.attached.includes(form.add)) {
      page.attached.push(form.add);
    }
    return sessionView();
  }

  function answer(url, form) {
    if (/\/github\/status/.test(url)) return { ok: true, connected: true, source: 'token' };
    if (/\/github\/repos\?/.test(url)) {
      const items = (opts.remote || []).map((name) => ({ full_name: name, cloned: true }));
      return { ok: true, items };
    }
    if (/\/detach$/.test(url)) return detach(form);
    if (/\/repos$/.test(url)) return saveRepos(form);
    if (/\/github\/session\//.test(url)) return sessionView();
    return { ok: true };
  }

  const fakeWindow = {
    t: (key, vars) => key + (vars ? JSON.stringify(vars) : ''),
    NaotaSessions: { brain: () => 'brain', current: () => page.sid },
    NaotaComposerMenu: {
      register(item) {
        page.item = item;
      },
      openItem(id) {
        page.opened.push(id);
      },
    },
    NaotaAttach: {
      note(text) {
        page.notes.push(text);
      },
    },
    matchMedia: () => ({ matches: false }),
    addEventListener() {},
    dispatchEvent() {},
  };

  function FakeFormData() {
    this.data = {};
    this.append = (name, value) => {
      this.data[name] = value;
    };
  }
  function FakeCustomEvent(type, init) {
    this.type = type;
    this.detail = init && init.detail;
  }

  const sandbox = {
    window: fakeWindow,
    document: {
      readyState: 'complete',
      hidden: false,
      getElementById: (id) => registry[id] || null,
      createElement: () => makeNode(''),
      addEventListener() {},
      removeEventListener() {},
    },
    CustomEvent: FakeCustomEvent,
    FormData: FakeFormData,
    fetch(url, init) {
      const form = (init && init.body && init.body.data) || null;
      page.calls.push({ url, body: form });
      const reply = answer(url, form);
      return Promise.resolve({ json: () => Promise.resolve(reply) });
    },
    setTimeout,
    clearTimeout,
    setInterval() {},
    console,
  };
  vm.createContext(sandbox);
  vm.runInContext(SRC, sandbox);

  page.api = fakeWindow.NaotaGithubRepos;
  page.chip = () => registry.ghChip || null;
  page.chipHtml = () => (registry.ghChip ? registry.ghChip.innerHTML.replace(/&quot;/g, '"') : '');
  page.posts = () => page.calls.filter((call) => call.body);
  page.clickChip = (selector) =>
    page.chip().handlers.click({
      stopPropagation() {},
      target: { closest: (asked) => (asked === selector ? {} : null) },
    });

  // Opens the panel the way the + menu does. `tap(attr, i)` clicks the element that carries `attr`.
  page.openPanel = () => {
    const search = {
      value: '',
      focused: false,
      focus() {
        search.focused = true;
      },
      addEventListener() {},
    };
    const results = {
      innerHTML: '',
      handlers: {},
      addEventListener(type, handler) {
        results.handlers[type] = handler;
      },
    };
    const errorLine = { textContent: '' };
    const known = { '.cp-search': search, '.cp-results': results, '.cp-pin-err': errorLine };
    const stubs = {};
    const box = {
      innerHTML: '',
      isConnected: true,
      parentElement: null,
      addEventListener() {},
      querySelector(selector) {
        if (known[selector]) return known[selector];
        if (!stubs[selector]) stubs[selector] = { focus() {} };
        return stubs[selector];
      },
    };
    page.item.panel(box, {
      close() {},
      back() {
        page.wentBack = true;
      },
      brain: () => 'brain',
    });
    const tap = (attr, index) =>
      results.handlers.click({
        target: {
          closest: (selector) =>
            selector === '[' + attr + ']' ? { getAttribute: () => String(index) } : null,
        },
      });
    return { box, out: results, err: errorLine, search, stubs, click: tap };
  };

  return page;
}

/* Tap inside a panel, then wait for the request and the redraw. */
async function tapAndSettle(panel, attr, index) {
  panel.click(attr, index);
  await settle();
}

const lastPost = (page) => page.posts().slice(-1)[0];

async function swapWhileDirty() {
  // Sections 1 to 3: add the brain repo, then try to drop acme/app while it still has unsaved edits.
  const page = buildPage({
    sid: 's1',
    attached: ['acme/app'],
    dirty: { 'acme/app': 'dirty' },
    remote: ['acme/app', 'loc/brain'],
  });
  await settle();
  const chip = page.chip();
  check(
    'an open chat with a repo shows the chip with an X',
    chip && /class="cp-pin-open"/.test(chip.innerHTML) && /class="cp-pin-x"/.test(chip.innerHTML),
    chip && chip.innerHTML.slice(0, 200),
  );
  check('the chip is a group, not a button holding buttons', !!chip && chip.type === undefined);
  check(
    'the X says what it removes',
    /gh\.remove_chat\{"name":"acme\/app"\}/.test(page.chipHtml()),
  );

  const panel = page.openPanel();
  await settle();
  // With something attached the panel starts on its short menu; the repo list sits behind "Change repo".
  check(
    'with repos attached the panel opens on the short menu',
    /data-gh-go="repos"/.test(panel.box.innerHTML),
  );
  panel.stubs['[data-gh-go="repos"]'].onclick();
  await settle();
  const listHtml = () => panel.out.innerHTML;
  check(
    'a chosen repo is a plain row with an X, not a button that toggles',
    /<div class="gh-sel"><div class="cp-mi gh-repo gh-on">/.test(listHtml()) &&
      /class="gh-row-x" data-gh-x="0"/.test(listHtml()),
    listHtml().slice(0, 300),
  );
  check(
    'any other repo is one tap to add, marked with a +',
    /<button type="button" class="cp-mi gh-repo" data-gh-i="1"/.test(listHtml()) &&
      /class="gh-add"/.test(listHtml()),
  );
  check(
    'the old tick is gone from the repo list',
    !/gh-tick/.test(listHtml()) && !/aria-selected/.test(listHtml()),
  );

  // Section 3: tapping the chosen row's body (anything but its X) must not send anything.
  const postsBefore = page.posts().length;
  await tapAndSettle(panel, 'data-nothing', 0);
  check(
    'a tap on a chosen row does nothing: only its X removes it',
    page.posts().length === postsBefore && page.attached.join() === 'acme/app',
  );

  await tapAndSettle(panel, 'data-gh-i', 1);
  const addPost = lastPost(page);
  check(
    'a tap adds ONE repo: the request names it and leaves the rest alone',
    /\/github\/session\/s1\/repos$/.test(addPost.url) &&
      addPost.body.add === 'loc/brain' &&
      addPost.body.repos === undefined,
    JSON.stringify(addPost),
  );
  check(
    'both repos are on the chat now',
    page.attached.join() === 'acme/app,loc/brain' &&
      countMatches(listHtml(), /class="gh-row-x"/g) === 2,
  );

  await tapAndSettle(panel, 'data-gh-x', 0);
  const detachPost = lastPost(page);
  check(
    'the X removes ONE repo through /detach, without force',
    /\/github\/session\/s1\/detach$/.test(detachPost.url) &&
      detachPost.body.full_name === 'acme/app' &&
      detachPost.body.force === '',
    JSON.stringify(detachPost),
  );
  check(
    'a refused removal keeps the repo that was just added (no more jumping back)',
    page.attached.join() === 'acme/app,loc/brain' &&
      /loc<\/span>|loc ·/.test(listHtml()) &&
      countMatches(listHtml(), /class="gh-row-x"/g) === 2,
  );
  check(
    'the row asks: keep it, or remove it and delete the changes',
    /class="gh-sel is-asking"/.test(listHtml()) &&
      /gh\.ask_dirty/.test(listHtml()) &&
      /data-gh-keep="1"/.test(listHtml()) &&
      /data-gh-force="0"[^>]*>gh\.ask_drop/.test(listHtml()),
    listHtml().slice(0, 600),
  );
  check('no raw server sentence or path under the list', panel.err.textContent === '');
  check(
    'the whole list is never sent',
    !page.posts().some((call) => call.body.repos !== undefined),
  );

  await tapAndSettle(panel, 'data-gh-keep', 1);
  check(
    'Keep it closes the question and changes nothing',
    !/gh-ask/.test(listHtml()) && page.attached.length === 2,
  );

  await tapAndSettle(panel, 'data-gh-x', 0);
  await tapAndSettle(panel, 'data-gh-force', 0);
  const forcedPost = lastPost(page);
  check(
    'Remove anyway sends force',
    /\/detach$/.test(forcedPost.url) &&
      forcedPost.body.force === '1' &&
      forcedPost.body.full_name === 'acme/app',
  );
  check(
    'the chat ends on the brain repo alone',
    page.attached.join() === 'loc/brain' &&
      /gh\.remove_chat\{"name":"loc\/brain"\}/.test(page.chipHtml()),
  );
}

async function chipCloseButton() {
  // Section 4: the X on the composer chip itself.
  let page = buildPage({ sid: 's2', attached: ['a/clean'], remote: ['a/clean'] });
  await settle();
  page.clickChip('.cp-pin-x');
  await settle();
  check(
    "the chip's X takes a clean repo off in one tap, and the chip goes",
    page.attached.length === 0 && !page.chip() && page.host.hidden === true,
  );
  check('it does not open the panel for that', page.opened.length === 0);

  page = buildPage({
    sid: 's3',
    attached: ['a/clean', 'acme/app'],
    dirty: { 'acme/app': 'unpushed' },
    remote: ['a/clean', 'acme/app'],
  });
  await settle();
  check('several repos: the X counts them', /gh\.remove_all\{"n":2\}/.test(page.chipHtml()));
  page.clickChip('.cp-pin-x');
  await settle();
  check(
    "the chip's X on a repo with unsaved work keeps it and opens the picker",
    page.attached.join() === 'acme/app' && page.opened.join() === 'github',
  );
  const firstOpen = page.openPanel();
  await settle();
  const html = firstOpen.out.innerHTML;
  check(
    "the picker opens straight on the list, on that repo's question, without raising the keyboard",
    /class="gh-sel is-asking"/.test(html) &&
      /gh\.ask_unpushed\{&quot;n&quot;:2\}/.test(html) &&
      /gh\.ask_go/.test(html) &&
      firstOpen.search.focused === false,
    html.slice(0, 400),
  );
  const secondOpen = page.openPanel();
  await settle();
  check(
    'the question is asked once: the next opening is the short menu again',
    /data-gh-go="repos"/.test(secondOpen.box.innerHTML),
  );

  page.clickChip('.cp-pin-open');
  check('the name of the chip opens the panel', page.opened.slice(-1)[0] === 'github');
}

async function chatWithoutSession() {
  // Section 5: no session yet, so picks stay on the page and nothing reaches the server.
  const page = buildPage({ sid: '', remote: ['a/x', 'a/y'] });
  await settle();
  const panel = page.openPanel();
  await settle();
  check(
    'no repo yet: the panel opens on the list',
    /data-gh-i="0"/.test(panel.out.innerHTML) && panel.search.focused === true,
  );
  await tapAndSettle(panel, 'data-gh-i', 0);
  await tapAndSettle(panel, 'data-gh-i', 1);
  check(
    'picks on an empty chat are held: chip shows, no request sent',
    page.posts().length === 0 && /x \+1/.test(page.chip().innerHTML),
    page.chip() && page.chip().innerHTML.slice(0, 200),
  );
  await tapAndSettle(panel, 'data-gh-x', 0);
  check(
    'an X on an empty chat drops the held pick',
    page.posts().length === 0 && /<span>y<\/span>/.test(page.chip().innerHTML),
  );
  page.sid = 'new1';
  await page.api.claimPending('new1');
  await settle();
  const claimPost = page.posts()[0];
  check(
    'the first message attaches what was held',
    /\/github\/session\/new1\/repos$/.test(claimPost.url) &&
      claimPost.body.repos === 'a/y' &&
      page.attached.join() === 'a/y',
  );
}

function sourceCanaries() {
  // Things the fake DOM cannot render (CSS sizes, the sibling folder chip) are read from source.
  const css = readText('dashboard/style.css');
  check(
    'the row X is a bordered round button, 44px on a touch screen',
    /\.gh-row-x \{[^}]*border: 1px solid var\(--border\)/.test(css) &&
      css.includes(
        '@media (pointer: coarse) { .gh-row-x, .gh-add { width: 44px; height: 44px; } }',
      ),
  );
  check(
    "the question's buttons are 44px tall",
    /\.gh-ask-keep, \.gh-ask-go \{[^}]*min-height: 44px/.test(css),
  );
  const folderChip = readText('dashboard/composer-folder.js');
  check(
    'the folder chip next to it has the same X',
    (() => {
      const cf = fs.readFileSync(path.join(ROOT, 'dashboard/composer-folder.js'), 'utf8');
      return (
        /class="cp-pin-open"/.test(cf) &&
        /class="cp-pin-x"/.test(cf) &&
        /closest\('\.cp-pin-x'\)\) \{\s*unpinFromChip\(\)/.test(cf) &&
        /const unpinFromChip = \(\) => \{\s*pin\(''\)/.test(cf)
      );
    })(),
  );
  check('no em dash in the script', SRC.indexOf(String.fromCharCode(0x2014)) < 0);
}

async function main() {
  await swapWhileDirty();
  await chipCloseButton();
  await chatWithoutSession();
  sourceCanaries();
  if (failed.length) {
    console.log('\nFAIL - test_github_repo_picker: ' + failed.length + ': ' + failed.join(', '));
    process.exit(1);
  }
  console.log('\nOK - test_github_repo_picker: all pass');
  process.exit(0);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
