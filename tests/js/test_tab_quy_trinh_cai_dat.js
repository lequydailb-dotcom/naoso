/* Partners page: opening a WORKFLOW lands the right column on the Settings tab (that is where
   the Run workflow button lives), while an assistant still opens on History as agreed. Each
   kind remembers its own tab, and the workflow tab is never written to localStorage: the
   request was "always start on Settings", so surviving an F5 would be the opposite.

   Run: node tests/js/test_tab_quy_trinh_cai_dat.js */
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const workspacePath = path.join(__dirname, '..', '..', 'dashboard', 'workspace.js');
const workspaceSource = fs.readFileSync(workspacePath, 'utf8');

const failed = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failed.push(label);
}

// ---- Source shape: two separate tab memories with the right defaults
check(
  'view keeps a tab per kind: workflow defaults to Settings, assistant to History',
  /tabCua: \{ agent: 'lichsu', workflow: 'cai' \}/.test(workspaceSource),
);
check(
  'on page load the assistant tab comes from localStorage, the workflow tab is always Settings',
  /view\.tabCua = \{ agent: view\.tabPhai, workflow: 'cai' \};\s*\n\s*view\.tabPhai = view\.tabCua\[view\.loai\] \|\| view\.tabPhai;/.test(
    workspaceSource,
  ),
);
check(
  'CANARY: the assistant default is still History (that decision stands)',
  /tabPhai: 'lichsu'/.test(workspaceSource) &&
    /RIGHT_TABS\.indexOf\(savedTab\) >= 0 \? savedTab : 'lichsu'/.test(workspaceSource),
);
const perKindCalls = workspaceSource.match(/pickRightTab\(rightTabForKind\(\)\)/g) || [];
check(
  'the right column picks its tab by the kind on screen (with or without an item)',
  perKindCalls.length >= 2 &&
    /function rightTabForKind\(\) \{\s*return \(view\.tabCua && view\.tabCua\[view\.loai\]\) \|\| view\.tabPhai;\s*\}/.test(
      workspaceSource,
    ),
);
check(
  'only the assistant tab is persisted to localStorage',
  /if \(view\.loai !== 'workflow'\) \{\s*try \{\s*localStorage\.setItem\('naota_ws_rtab', view\.tabPhai\);\s*\}/.test(
    workspaceSource,
  ),
);

// ---- Behaviour: run the real pickRightTab
const pickerStart = workspaceSource.indexOf('\tfunction pickRightTab(tab) {');
const pickerEnd = workspaceSource.indexOf('\n\t}\n', pickerStart) + 4;
const pickerSource = workspaceSource.slice(pickerStart, pickerEnd);
check(
  'pickRightTab cut out of workspace.js',
  pickerStart > 0 &&
    /function pickRightTab/.test(pickerSource) &&
    /returnVaultTree\(\)/.test(pickerSource),
);

// A page sandbox for one kind ("agent" or "workflow"); `saved` exposes the fake localStorage.
function pageFor(kind, tabMemory) {
  const saved = {};
  const tabButtons = [];
  const tabPanes = [];
  const byQuery = { '[data-rtab]': tabButtons, '[data-rpane]': tabPanes };
  const sandbox = {
    view: {
      loai: kind,
      el: { querySelectorAll: (query) => byQuery[query] || [], querySelector: () => null },
      tabPhai: 'lichsu',
      tabCua: tabMemory,
    },
    RIGHT_TABS: ['lichsu', 'files', 'cai'],
    localStorage: {
      getItem: (key) => (key in saved ? saved[key] : null),
      setItem(key, value) {
        saved[key] = String(value);
      },
    },
    window: {
      NaotaVaultPanel: {
        borrow() {
          return true;
        },
        giveBack() {},
      },
    },
    returnVaultTree() {},
    // Draws the red dots on the History and Jobs tabs; lives outside the cut function.
    paintRightTabDots() {},
    // Jobs tab state that pickRightTab clears on leaving that tab; also outside the cut.
    jobsPanel: null,
    saved,
  };
  vm.createContext(sandbox);
  vm.runInContext(pickerSource, sandbox);
  return sandbox;
}

const defaultMemory = () => ({ agent: 'lichsu', workflow: 'cai' });

// Workflow: the choice is remembered for this visit (view.tabCua.workflow) but never persisted.
const workflowPage = pageFor('workflow', defaultMemory());
workflowPage.pickRightTab('lichsu');
check(
  'workflow: switching to History is remembered in view.tabCua.workflow',
  workflowPage.view.tabCua.workflow === 'lichsu' && workflowPage.view.tabPhai === 'lichsu',
);
check(
  'workflow: naota_ws_rtab is not written (F5 returns to Settings)',
  !('naota_ws_rtab' in workflowPage.saved),
);
check('workflow: the assistant slot is untouched', workflowPage.view.tabCua.agent === 'lichsu');

// Assistant: persisted through localStorage as before.
const assistantPage = pageFor('agent', defaultMemory());
assistantPage.pickRightTab('files');
check(
  'assistant: switching tabs writes naota_ws_rtab as before',
  assistantPage.saved['naota_ws_rtab'] === 'files' && assistantPage.view.tabCua.agent === 'files',
);
check('assistant: the workflow slot stays on Settings', assistantPage.view.tabCua.workflow === 'cai');

// Older setups without view.tabCua must keep working.
const legacyPage = pageFor('agent', undefined);
let thrown = null;
try {
  legacyPage.pickRightTab('cai');
} catch (err) {
  thrown = err;
}
check('no view.tabCua: still no exception', !thrown && legacyPage.view.tabPhai === 'cai');

if (failed.length) {
  console.log('\nFAIL:', failed.length, failed);
  process.exit(1);
}
console.log('\nOK - workflows open on the Settings tab');
