/* The "Files & links" drawer opens for an ASSISTANT too, not only for projects and conversations.

       node tests/js/test_tai_san_tro_ly.js

   The request: assistants should be able to collect files and links the same way a chat project does.
   What needs guarding is NOT "is there a button" but that there is EXACTLY ONE drawer. A second copy
   for the Partners page would drift on the very first edit (a pin rule changed here, forgotten there),
   and the user would face two identical-looking panels that behave differently.

   Three SILENT traps get their own checks:
   - `brain` missing from a write call: an assistant is a file inside a brain, unlike projects and
     conversations (rows in the DB the server can trace to a brain). Leave it out and the action lands
     in the default brain.
   - Dictionary keys per mode: otherwise "remove from project?" appears while removing from an assistant.
   - An assistant that is NOT SAVED has no slug to attach to yet, so the button must stay disabled and
     say why. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepo = (...parts) => fs.readFileSync(path.join(repoRoot, ...parts), 'utf8');
const sessionsUi = readRepo('dashboard', 'sessions-ui.js');
const studioJs = readRepo('dashboard', 'studio.js');
const consoleCss = readRepo('dashboard', 'console.css');
const viDictionary = JSON.parse(readRepo('dashboard', 'i18n', 'vi.json'));
const enDictionary = JSON.parse(readRepo('dashboard', 'i18n', 'en.json'));

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- 1. ONE drawer, three modes ----------
check(
  'an agent mode exists',
  /function inAssistantMode\(\) \{\s*return drawerMode === 'agent';\s*\}/.test(sessionsUi),
);
// The optional `keepPartner` lets the Partners page keep its scope switch while flipping between views.
check(
  'the drawer opens for an assistant',
  /async function showAssistantDrawer\(slug, name(, keepPartner)?\)/.test(sessionsUi),
);
check(
  'and loads its list from the assistant route',
  /const url = `\/agents\/\$\{encodeURIComponent\(slug\)\}\/assets\?brain=/.test(sessionsUi) &&
    /getJson\(url\)/.test(sessionsUi),
);
check(
  'assetBase points at the assistant root',
  /if \(inAssistantMode\(\)\)\s*return `\/agents\/\$\{encodeURIComponent\(\(assistantDocs \|\| \{\}\)\.slug \|\| ''\)\}\/assets`;/.test(
    sessionsUi,
  ),
);
// CANARY: no second drawer for the Partners page.
check(
  'CANARY: exactly ONE drawer render function',
  (sessionsUi.match(/function paintDrawer\(/g) || []).length === 1,
);
check(
  'CANARY: no separate panes built for assistants',
  !/function paneAgentFile/.test(sessionsUi) && !/function paneAgentLink/.test(sessionsUi),
);

// ---------- 2. `brain` rides along with EVERY write in assistant mode ----------
// Projects and conversations live in the DB, so the server finds their brain. An assistant is a FILE,
// and without `brain` every action would quietly hit the default brain.
check(
  'there is one place that adds the mode-specific fields',
  /function extraFields\(\) \{\s*return inAssistantMode\(\) \? \{ brain: activeBrain\(\) \} : \{\};\s*\}/.test(
    sessionsUi,
  ),
);
check(
  'and every write goes through postAsset (which already merges them)',
  /function postAsset\(suffix, additions\)[\s\S]{0,220}postForm\(assetBase\(\) \+ suffix, payload\)/.test(
    sessionsUi,
  ),
);
const writeFunctions = [
  'attachFile',
  'detachFromResults',
  'toggleFilePin',
  'detachFile',
  'attachLink',
  'toggleLinkPin',
  'detachLink',
];
for (const name of writeFunctions) {
  const bodyPattern = new RegExp('async function ' + name + '\\([\\s\\S]*?\\n\\t\\}');
  const body = (sessionsUi.match(bodyPattern) || [''])[0];
  check(name + ' writes through postAsset', /postAsset\(/.test(body), body.slice(0, 80));
}

// ---------- 3. on-screen text names the RIGHT thing ----------
check(
  'dictionary key prefix depends on the mode',
  /function modeKey\(suffix\) \{\s*return \(inChatMode\(\) \? 'cts\.' : inAssistantMode\(\) \? 'ags\.' : 'proj\.'\) \+ suffix;\s*\}/.test(
    sessionsUi,
  ),
);
// Each key reached through modeKey must exist under all three prefixes. A missing one shows the raw key on
// screen, and the i18n test cannot catch it because the key is assembled at runtime.
const modeKeys = [
  'files_empty',
  'links_empty',
  'pin_note',
  'err_load',
  'remove',
  'confirm_remove_file',
  'confirm_remove_link',
];
for (const key of modeKeys) {
  for (const prefix of ['proj.', 'cts.', 'ags.']) {
    const fullKey = prefix + key;
    check(
      `key ${fullKey} exists in both vi and en`,
      !!viDictionary[fullKey] && !!enDictionary[fullKey],
    );
  }
}
const removeQuestion = viDictionary['ags.confirm_remove_file'] || '';
check(
  'the assistant remove prompt says removing from the ASSISTANT, the file stays in the brain',
  /trợ lý/.test(removeQuestion) && /vẫn còn trong bộ não/.test(removeQuestion),
);
check(
  'the note states the scope: material belongs to the assistant, not one chat',
  /quy trình/.test(viDictionary['ags.note'] || ''),
);
check(
  'the load cap in the note matches the server',
  /2000/.test(viDictionary['ags.pin_note'] || '') &&
    /PROJECT_GHIM_FILE_MAX = 2000/.test(readRepo('server', 'main.py')),
);

// ---------- 4. header and buttons do not speak for another mode ----------
check(
  'assistants get no Instructions tab (their prompt already lives in the editor)',
  /if \(inChatMode\(\) \|\| inAssistantMode\(\)\) return \[tabDocs\];/.test(sessionsUi),
);
check(
  'no rename button in assistant mode',
  /\.pd-ren'\)\.style\.display = chatMode \|\| inAssistantMode\(\) \? 'none' : ''/.test(sessionsUi),
);
check(
  'no CONVERSATION pin button in assistant mode',
  /if \(inAssistantMode\(\)\) \{\s*btn\.style\.display = 'none';\s*return;\s*\}/.test(sessionsUi),
);
check(
  'the file/link count chip reloads only for projects',
  /function refreshChipCounts\(\) \{\s*if \(drawerMode === 'project'\) fetchProjects\(\);\s*\}/.test(
    sessionsUi,
  ),
);
check(
  'switching language mid-way reopens the drawer in assistant mode',
  /if \(inAssistantMode\(\) && docs\.slug\) return \(\) => showAssistantDrawer\(docs\.slug, docs\.name\);/.test(
    sessionsUi,
  ) && /const reopen = drawerOpen\(\) \? drawerReopener\(\) : null;/.test(sessionsUi),
);

// ---------- 5. the way in: a button in the assistant's Settings ----------
check(
  'the Partners page can open the assistant drawer',
  /moKhungAgent: showAssistantDrawer/.test(sessionsUi),
);
check('the assistant editor has a button for the material drawer', /id="agAssets"/.test(studioJs));
check(
  'the button calls the shared bridge instead of building its own panel',
  /const side = window\.NaotaChatSide;\s*const title = agent\.name \|\| agent\.slug;/.test(studioJs) &&
    /side\.moKhungAgent\(agent\.slug, title\)/.test(studioJs),
);
// An unsaved assistant has no slug yet. Hiding the button would suggest the feature is missing; leaving it
// clickable would make a click do nothing. A disabled button with a reason is the third way.
check(
  'an unsaved assistant gets a disabled button',
  /const saved = !!\(agent && agent\.slug\);/.test(studioJs) &&
    /id="agAssets"\$\{saved \? '' : ' disabled'\}/.test(studioJs),
);
check('and is told why', /Lưu trợ lý/.test(viDictionary['studio.assets_new'] || ''));
check('the material row in the form is styled', /\.agent-editor \.ag-assets \{/.test(consoleCss));

// ---------- 6. focus rings are not clipped (a bug found in the same round) ----------
// The right pane is `overflow:auto`, and an input's focus ring sits entirely outside its border box
// (2px outline + 2px outline-offset = 4px). Without padding the orange ring is cut off on both sides.
check(
  'the right-column pane leaves padding for focus rings',
  /\.ws-rpane \{ padding:4px; margin:0 -4px; \}/.test(consoleCss),
);
check(
  'and that padding matches the ring width in use',
  /\.agent-editor :is\(input,select,textarea\):focus-visible \{ outline:2px solid var\(--accent\); outline-offset:2px; \}/.test(
    consoleCss,
  ),
);

if (failed.length) {
  console.log(`\nFAIL ${failed.length} muc: ` + failed.join(', '));
  process.exit(1);
}
console.log('\nOK - test_tai_san_tro_ly: tat ca pass');
