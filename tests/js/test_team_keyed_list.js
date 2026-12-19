// teams.js listSync keeps the Team message list in step by key rather than rebuilding it on
// every event. Messages that did not change keep their DOM nodes, so a text selection, an open
// "Show more", a loaded picture or a swipe in progress survives. Changed messages are swapped in
// place, new ones land in the right spot, removed ones disappear, and the order always matches.
// A seeded random run compares every step against a full rebuild.
//
//     node tests/js/test_team_keyed_list.js
'use strict';
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const teams = require(path.join(DASHBOARD, 'teams.js'));
const teamsSource = fs.readFileSync(path.join(DASHBOARD, 'teams.js'), 'utf8');

let failCount = 0;
function check(label, passed, detail) {
  const suffix = passed || !detail ? '' : '  ' + detail;
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failCount++;
}

// Just enough DOM for listSync: an element holding an ordered list of children.
class FakeNode {
  constructor(tag, className) {
    this.tag = tag;
    this.cls = className || '';
    this.children = [];
    this.parentNode = null;
    this.classList = { contains: (name) => this.cls.split(' ').includes(name) };
  }
  get firstChild() {
    return this.children[0] || null;
  }
  get lastChild() {
    return this.children[this.children.length - 1] || null;
  }
  get nextSibling() {
    if (!this.parentNode) return null;
    const siblings = this.parentNode.children;
    return siblings[siblings.indexOf(this) + 1] || null;
  }
  removeChild(child) {
    const at = this.children.indexOf(child);
    if (at < 0) throw new Error('not a child');
    this.children.splice(at, 1);
    child.parentNode = null;
    return child;
  }
  insertBefore(child, reference) {
    if (child.parentNode) child.parentNode.removeChild(child);
    const at = reference ? this.children.indexOf(reference) : this.children.length;
    if (reference && at < 0) throw new Error('ref not a child');
    this.children.splice(at, 0, child);
    child.parentNode = this;
    return child;
  }
  appendChild(child) {
    return this.insertBefore(child, null);
  }
}

// Turns an item's HTML into its nodes: "a|b" gives two, "" gives none. Each node keeps the
// piece of HTML it came from, and every build is counted.
let nodesBuilt = 0;
function buildNodes(html) {
  if (!html) return [];
  return html.split('|').map((piece) => {
    nodesBuilt++;
    const node = new FakeNode('div');
    node.html = piece;
    return node;
  });
}
// The container as text; buttons show up as [class].
const render = (container) =>
  container.children.map((node) => node.html || '[' + node.cls + ']').join(',');
// What a full rebuild of these items would show.
function fullRebuildText(itemList) {
  const joined = itemList
    .map((item) => item.html)
    .filter(Boolean)
    .join('|');
  return joined.split('|').filter(Boolean).join(',');
}
const sync = (container, itemList, previous) =>
  teams.listSync(container, itemList, previous, buildNodes);
const msg = (key, html) => ({ key, html });

// ---- hand-picked steps ----
const list = new FakeNode('div');
list.appendChild(new FakeNode('button', 'nt-new-msg'));
let cache = sync(
  list,
  [msg('older', 'older'), msg('m1', 'one'), msg('m2', 'two|two-status')],
  null,
);
check(
  'initial draw builds everything and keeps the jump button at the end',
  render(list) === 'older,one,two,two-status,[nt-new-msg]',
  render(list),
);
const nodeOne = list.children[1];

nodesBuilt = 0;
cache = sync(
  list,
  [msg('older', 'older'), msg('m1', 'one'), msg('m2', 'two|two-status'), msg('m3', 'three')],
  cache,
);
check(
  'appending one message builds only that message',
  nodesBuilt === 1 &&
    list.children[1] === nodeOne &&
    render(list) === 'older,one,two,two-status,three,[nt-new-msg]',
  render(list),
);

nodesBuilt = 0;
cache = sync(
  list,
  [msg('older', ''), msg('m1', 'one'), msg('m2', 'two*|two-status'), msg('m3', 'three')],
  cache,
);
check(
  'an edited message is swapped in place and an emptied bar goes away',
  nodesBuilt === 2 &&
    list.children[0] === nodeOne &&
    render(list) === 'one,two*,two-status,three,[nt-new-msg]',
  render(list),
);

nodesBuilt = 0;
cache = sync(list, [msg('m0', 'zero'), msg('m1', 'one'), msg('m3', 'three')], cache);
check(
  'an older message on top plus a removal: correct order, untouched nodes reused',
  nodesBuilt === 1 &&
    list.children[1] === nodeOne &&
    render(list) === 'zero,one,three,[nt-new-msg]',
  render(list),
);

// Something else pulled a node out of the list: the cache no longer matches, so rebuild.
list.removeChild(nodeOne);
nodesBuilt = 0;
cache = sync(list, [msg('m0', 'zero'), msg('m1', 'one'), msg('m3', 'three')], cache);
check(
  'a cache that no longer matches the page triggers a full rebuild',
  nodesBuilt === 3 && render(list) === 'zero,one,three,[nt-new-msg]',
  render(list),
);

// ---- seeded random run ----
// Adds, removals, edits, older pages on top, empty parts and swaps; each step must equal a
// full rebuild and must not rebuild an item whose HTML stayed the same.
let seed = 7;
function nextRandom(limit) {
  seed = (seed * 1103515245 + 12345) % 2147483648;
  return seed % limit;
}
const copyItems = (itemList) => itemList.map((item) => Object.assign({}, item));

const model = [];
for (let index = 0; index < 12; index++) {
  const statusPart = nextRandom(3) === 0 ? '|s-' + index : '';
  model.push(msg('m' + index, 'v0-' + index + statusPart));
}
// Since 18/11/2026 the "@" button is the first child (sticky at the top) and the
// jump-to-latest button the last.
const randomList = new FakeNode('div');
randomList.appendChild(new FakeNode('button', 'tm-at-jump'));
randomList.appendChild(new FakeNode('button', 'nt-new-msg'));
let randomCache = sync(randomList, copyItems(model), null);

function mutate(step, freshKey) {
  const op = nextRandom(6);
  if (op === 0 && model.length) {
    model.splice(nextRandom(model.length), 1);
  } else if (op === 1) {
    model.push(msg('m' + freshKey, 'v0-' + freshKey));
    return 1;
  } else if (op === 2 && model.length) {
    const at = nextRandom(model.length);
    const key = model[at].key;
    model[at] = msg(key, 'v' + step + '-' + key + (nextRandom(2) ? '|st' : ''));
  } else if (op === 3) {
    model.unshift(msg('m' + freshKey, 'old-' + freshKey));
    return 1;
  } else if (op === 4 && model.length) {
    const at = nextRandom(model.length);
    model[at] = msg(model[at].key, '');
  } else if (op === 5 && model.length > 1) {
    const left = nextRandom(model.length);
    const right = nextRandom(model.length);
    [model[left], model[right]] = [model[right], model[left]];
  }
  return 0;
}

function findProblem(step, previousByKey) {
  const shown = randomList.children
    .filter((node) => !node.cls)
    .map((node) => node.html)
    .join(',');
  const wanted = fullRebuildText(model);
  if (shown !== wanted) return 'step ' + step + ': ' + shown + ' != ' + wanted;
  if (randomList.lastChild.cls !== 'nt-new-msg') return 'step ' + step + ': button not last';
  if (randomList.firstChild.cls !== 'tm-at-jump') return 'step ' + step + ': @ button not first';
  let problem = '';
  for (const item of randomCache) {
    const earlier = previousByKey.get(item.key);
    const reusedAll =
      !earlier || earlier.html !== item.html || earlier.nodes.every((n, i) => n === item.nodes[i]);
    if (!reusedAll) problem = 'step ' + step + ': unchanged ' + item.key + ' rebuilt';
  }
  return problem;
}

let randomProblem = '';
let freshKey = 100;
for (let step = 0; step < 400 && !randomProblem; step++) {
  freshKey += mutate(step, freshKey);
  const previousByKey = new Map(randomCache.map((item) => [item.key, item]));
  randomCache = sync(randomList, copyItems(model), randomCache);
  randomProblem = findProblem(step, previousByKey);
}
check(
  '400 seeded updates match a full rebuild, never rebuild an unchanged item, keep @ first and jump last',
  !randomProblem,
  randomProblem,
);

// A full rebuild (first draw, switching team) also keeps the @ button on top.
const rebuiltList = new FakeNode('div');
rebuiltList.appendChild(new FakeNode('button', 'tm-at-jump'));
rebuiltList.appendChild(new FakeNode('button', 'nt-new-msg'));
sync(rebuiltList, [msg('a', 'a'), msg('b', 'b')], null);
check(
  'after a full rebuild the @ button is first and the jump button last',
  render(rebuiltList) === '[tm-at-jump],a,b,[nt-new-msg]',
  render(rebuiltList),
);

// ---- source wiring in teams.js ----
check(
  'drawMsgs syncs by key and only rebuilds for a new team or a container it does not own',
  /var syncFn = function \(\) \{\s*return listSync\(boxEl, made\.items, previous, nodesFromHtml\);\s*\};/.test(
    teamsSource,
  ) &&
    /state\.listCache = \{\s*team: state\.team\.team_id,\s*box: boxEl,\s*items: [^\n]*mutateDom\(syncFn\) : syncFn\(\),\s*\};/.test(
      teamsSource,
    ) &&
    /state\.listCache = null;/.test(teamsSource) &&
    !/boxEl\.innerHTML = \(state\.jumped/.test(teamsSource),
);
check(
  'the Like corner of the newest answer is set on its nodes, not written into the HTML',
  /var ctr = context\(null\);/.test(teamsSource) &&
    /lastPattern\.classList\.add\('is-last'\)/.test(teamsSource),
);
check(
  'reply status rows of the owner are their own item, so a status change spares the bubble',
  /itemList\.push\(\{ key: 'r' \+ msg\.id, html: rsVal \}\);/.test(teamsSource),
);
check(
  'an update to an older, unloaded message is not tacked on at the bottom',
  /Number\(nameStr\.id\) > Number\(state\.msgs\[state\.msgs\.length - 1\]\.id\)/.test(teamsSource),
);

if (failCount) {
  console.log('\nFAIL - test_team_keyed_list: ' + failCount);
  process.exit(1);
}
console.log('\nOK - test_team_keyed_list');
