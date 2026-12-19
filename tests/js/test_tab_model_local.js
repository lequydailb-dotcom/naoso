/* The Models page has two tabs, and the Local Model tab must not repeat the demo's mistake.

       node tests/js/test_tab_model_local.js

   The first HTML demo offered an "Install Ollama" button that ran a script, with three states
   (not installed, installing, installed). That only works when Naota and Ollama share one
   physical machine. Most people run Naota inside Docker or on a VPS, where Naota has neither
   the right nor any route to install software on the owner's own computer. That is exactly why
   the local ollama provider was blocked on purpose from day one (server/config.py), and this
   file keeps the real tab from sliding back into that assumption. */
const fs = require('fs');
const path = require('path');

const REPO = path.join(__dirname, '..', '..');
const readDashboard = (rel) => fs.readFileSync(path.join(REPO, 'dashboard', rel), 'utf8');
const consoleJs = readDashboard('console.js');
const consoleCss = readDashboard('console.css');
const vi = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
const en = JSON.parse(readDashboard(path.join('i18n', 'en.json')));
const viText = (key) => vi[key] || '';

const failed = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + detail + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// Look only at the Local tab code, from its marker up to the Cloud tab renderer.
const tabStart = consoleJs.indexOf('// ===== Trang Models: hai tab =====');
const cloudStart = consoleJs.indexOf('\tasync function renderModelsCloudTab(el) {');
check('the Local tab block can be located', tabStart > 0 && cloudStart > tabStart);
const localTab = consoleJs.slice(tabStart, cloudStart);
const cloudAndAfter = consoleJs.slice(cloudStart);

/* ---------- 1. Two tabs, never a tab bar nested inside a tab ---------- */
check(
  'a two-tab bar exists',
  /class="mtabs"/.test(localTab) &&
    /data-mtab="\$\{key\}"/.test(localTab) &&
    /tab\('cloud',/.test(localTab) &&
    /tab\('local',/.test(localTab),
);
check(
  'the old Cloud panel now lives in its own function',
  /async function renderModelsCloudTab\(el\)/.test(consoleJs),
);
// renderModels draws the tab bar too. If the Cloud panel still redrew itself through
// renderModels(el), every model change would grow one more tab bar inside the panel.
check(
  'the Cloud panel redraws itself, never by calling renderModels back',
  !/renderModels\(el\)/.test(cloudAndAfter),
  'a call back into renderModels remains in the Cloud panel',
);
check(
  'the selected tab is a module variable, not sent to the server',
  /let _modelTab = 'cloud';/.test(localTab) && !/fetch\([^)]*modelTab/.test(localTab),
);

/* ---------- 2. No "Naota installs it on your machine" assumption ---------- */
// The install command is shown as text for the owner to copy. What must not exist is a button
// that makes Naota run it for them; that was the wrong assumption.
check(
  'CANARY: no button installs Ollama automatically',
  !/\/ollama-local\/install(?![a-z])/.test(localTab) &&
    !/btnInstallOllama/.test(consoleJs) &&
    !/ol-cai\b|installOllama/.test(localTab),
);
check(
  'the install command is only displayed, with a copy button',
  /OL_LENH/.test(localTab) && /ol-copy/.test(localTab) && /clipboard\.writeText/.test(localTab),
);
check(
  'commands exist for all three platforms',
  /linux:/.test(localTab) && /mac:/.test(localTab) && /windows:/.test(localTab),
);
// Without an install button there is no "installing" step, so only two states remain.
check(
  'exactly two states remain, no installing state',
  /olVeChuaNoi/.test(localTab) &&
    /olVeDaNoi/.test(localTab) &&
    !/installing|dangCai/.test(localTab),
);
// The single most important sentence of the tab: under Docker, "this machine" is the
// container. Get it wrong and people install Ollama in the one place it cannot help.
check(
  'Docker gets its own note, separate from the native one',
  /info\.deploy_mode === 'docker'/.test(localTab) && vi['ol.note_docker'] !== vi['ol.note_native'],
);
check(
  'that note says the container is not your computer',
  /container/.test(viText('ol.note_docker')) && /container/i.test(en['ol.note_docker'] || ''),
);

// Someone pasted the install command straight into Naota's own terminal and hit
// "requires superuser". Understandable, the copy button sits next to an app with a terminal.
// Even on the right machine two more walls remain, and missing either one fails silently.
check(
  'the Docker steps say plainly not to use the Naota terminal',
  /terminal/i.test(viText('ol.dk_b1')) && /root/i.test(viText('ol.dk_b1')),
);
check(
  'and that anything installed in the container is wiped on update',
  /cập nhật/i.test(viText('ol.dk_b1')),
);
// By default Ollama listens on 127.0.0.1 only, which a container never reaches. A real VPS had
// Ollama running and lacked exactly this step. The old advice was 0.0.0.0 plus enabling ufw,
// and on that VPS ufw was off, so turning it on blindly would have locked out SSH. Binding to
// the bridge address lets only local containers in, no firewall needed; 0.0.0.0 is a fallback.
check(
  'a step makes Ollama listen beyond loopback',
  /function olLenhNghe\(info\)/.test(localTab) && /OLLAMA_HOST=/.test(localTab) && !!vi['ol.dk_b3'],
);
check(
  'CANARY: the listen command binds to the detected bridge, 0.0.0.0 only as fallback',
  /info\.docker_gateway \? info\.docker_gateway : '0\.0\.0\.0'/.test(localTab),
);
check(
  'no more systemctl edit (it opens an editor, nothing can be pasted)',
  !/systemctl edit/.test(localTab) && /override\.conf/.test(localTab),
);
// Saved the address and still cannot connect: from inside a container "not installed" and
// "running but only on 127.0.0.1" look the same. Give one diagnostic command and how to read it.
check(
  'a failed connection shows a diagnostic line with the ss command',
  /ol\.dk_chan_doan/.test(localTab) &&
    /ss -ltnp/.test(viText('ol.dk_chan_doan')) &&
    /127\.0\.0\.1/.test(viText('ol.dk_chan_doan')),
);
check(
  'a failed connection redraws the tab so that line appears, not just an alert',
  /alert\(\(?resp\.error \|\| t\('ol\.err_connect'\)\)?\);[\s\S]{0,240}renderModelsLocalTab\(el\);/.test(
    localTab,
  ),
);
// Nobody can guess the Docker bridge address, and the old code guessed wrong for them: the
// OL_DIA_CHI_DOCKER constant hard coded 172.17.0.1, the gateway of the DEFAULT bridge (docker0).
// A docker-compose install sits on its own project network, 172.18.0.0/16 and up, so following
// the guide still failed. The server has to detect the real gateway. Comments may still quote
// the old number to explain the mistake, so strip them and inspect only the live code.
const localTabCode = localTab.replace(/^\s*\/\/.*$/gm, '');
check(
  'no hard coded guess of the bridge address',
  !/OL_DIA_CHI_DOCKER\s*=/.test(localTabCode) && !/172\.17\.0\.1/.test(localTabCode),
);
check(
  'the address comes from the server (goi_y_endpoint), not made up in the UI',
  /info\.goi_y_endpoint/.test(localTab),
);
// One owner read "fill in this address" and could not tell which one: it sat in grey
// placeholder text, looked like a hint rather than a value, and the narrow box cut it off.
check(
  'the address goes into the input value, not the grey placeholder',
  /info\.goi_y_endpoint \? ' value="' \+ esc\(info\.goi_y_endpoint\)/.test(localTab),
);
check('the guide says the box is already filled in', /điền sẵn/.test(viText('ol.dk_b4')));
// Detection can miss (unusual Docker network, --network=host). An empty silent box is a dead end.
check(
  'when detection fails it says so and gives one command to find it',
  /ol\.dk_khong_do_duoc/.test(localTab) && /ip route/.test(localTab) && !!vi['ol.dk_khong_do_duoc'],
);
// Telling people to open 0.0.0.0 without saying it is reachable from the Internet with no
// password pushes them into running a public model server.
check(
  'opening 0.0.0.0 carries a security warning with a concrete firewall command',
  /mật khẩu/.test(viText('ol.dk_canh_bao')) && /ufw/.test(viText('ol.dk_canh_bao')),
);
check(
  'and the default bridge route is said to need no firewall',
  /không cần tường lửa/.test(viText('ol.dk_canh_bao')),
);
// Having to go to the Cloud tab, press Set Main Model and hunt Ollama in a long list after a
// download is half a feature. Setting it happens right in the installed list.
check(
  'the installed list has a set-as-main-model button',
  /ol-main/.test(localTab) &&
    /provider: 'ollama-local', model: btn\.dataset\.model/.test(localTab) &&
    !!vi['ol.use_main'] &&
    !!en['ol.use_main'],
);
check(
  'embedding models do not get that button (they cannot chat)',
  /\/embed\/i\.test/.test(localTab),
);
check(
  'the current main model is marked',
  /ol\.is_main/.test(localTab) && /laChinh\(/.test(localTab),
);
check(
  'the tab is named Local Model in both languages',
  vi['models.tab_local'] === 'Local Model' && en['models.tab_local'] === 'Local Model',
);
// An ordinary VPS has no GPU and little RAM. Say so before someone downloads 5GB for nothing.
check(
  'it states plainly that a VPS runs local models slowly',
  /chậm/.test(viText('ol.dk_cham')) && /GPU/.test(viText('ol.dk_cham')),
);

// Someone installed two models, one of them embeddinggemma, and asked why only one worked.
// The filter was right, but quietly dropping the button left no way to know why short of
// asking. A feature that needs a support question to understand is not finished.
check(
  'a model that cannot chat says why instead of silently losing the button',
  /ol-row-note/.test(localTab) && /ol\.embed_note/.test(localTab) && !!vi['ol.embed_note'],
);
check(
  'and that note says Naota does not use this kind yet',
  /Naota chưa dùng/.test(viText('ol.embed_note')),
);
// Whether a model can chat is the server's call, since only it can ask Ollama via /api/show.
// Guessing from the name in the UI misses the most common ones (all-minilm, bge-m3).
check(
  'the UI reads the server flag instead of guessing',
  /model\.chat_duoc === 'boolean'/.test(localTab),
);
check(
  'CANARY: the name based fallback for old servers is still there',
  /\/embed\/i\.test/.test(localTab),
);

/* ---------- 3. The right backend endpoints are called ---------- */
const endpointNames = ['status', 'endpoint', 'specs', 'installed'].concat([
  'recommended',
  'search',
  'pull',
  'delete',
]);
for (const name of endpointNames) {
  const url = '/ollama-local/' + name;
  check('gọi ' + url, localTab.includes(url));
}
// Ollama has no cancel API: cancelling means closing the stream, and the next pull resumes.
check(
  'cancel closes the stream rather than calling a cancel endpoint',
  /AbortController/.test(localTab) && !localTab.includes('/pull/cancel'),
);
check(
  'after cancel the card gets its Download button back',
  /olNoiNutTai\(box, onDone\)/.test(localTab),
);
check(
  'progress is read from SSE and the end marker is skipped',
  /startsWith\('data: '\)/.test(localTab) && /'__done__'/.test(localTab),
);

/* ---------- 4. Changing the machine specs refreshes the suggestions ---------- */
// Suggestions depend on the specs; saving specs without redrawing them leaves the screen lying.
check(
  'saving specs redraws the suggestions too',
  /await olVeSpecs\(node\);\s*\n\s*await olVeGoiY\(node\);/.test(localTab),
);
check(
  'manual specs are said to win over detected ones',
  /ưu tiên hơn/.test(viText('ol.specs_hint')),
);
check(
  'unknown specs are stated plainly, not guessed',
  /ol\.specs_unknown/.test(localTab) && /mức an toàn/.test(viText('ol.specs_unknown')),
);
check(
  'each model card shows why it is suggested',
  /ol-card-note/.test(localTab) && /model\.note/.test(localTab),
);

/* ---------- 5. Translations and icons ---------- */
function distinctCaptures(pattern, cut) {
  const hits = localTab.match(pattern) || [];
  return [...new Set(hits.map((hit) => hit.slice(cut, -1)))];
}
const i18nKeys = distinctCaptures(/t\(['"]([\w.]+)['"]/g, 3);
check('strings go through t()', i18nKeys.length > 30, String(i18nKeys.length));
const missingVi = i18nKeys.filter((key) => !(key in vi));
const missingEn = i18nKeys.filter((key) => !(key in en));
check('every key exists in vi.json', missingVi.length === 0, missingVi.join(', '));
check('and in en.json', missingEn.length === 0, missingEn.join(', '));
// A missing icon is an invisible icon, a bug the eye rarely catches.
const manifest = JSON.parse(readDashboard('icons.manifest.json'));
const knownIcons = new Set(Object.values(manifest.groups).flat());
const unknownIcons = distinctCaptures(/ic\(['"]([a-z0-9-]+)['"]/g, 4).filter(
  (name) => !knownIcons.has(name),
);
check('every icon used here exists', unknownIcons.length === 0, unknownIcons.join(', '));
check(
  'CSS exists for the tab bar and the local cards',
  /\.mtabs \{/.test(consoleCss) && /\.ol-card \{/.test(consoleCss),
);

console.log('');
if (failed.length) {
  console.log('ĐỎ ' + failed.length + ' mục');
  process.exit(1);
}
console.log('Tất cả xanh.');
