/* "New file" and "Rename" in the dashboard never replace another file.

       node tests/js/test_new_file_no_overwrite.js

   The Files page and the Vault tree created a file by sending an EMPTY save to /files/write: a name already taken lost
   its content without a question. The server half is tests/python/test_files_create_no_overwrite.py; this file holds the
   dashboard half of the contract, read from the source (CI has node only):
     - every "new file" path sends create=1, so the server can refuse a taken name;
     - a refusal is shown to the person and the flow stops, instead of reloading the list as if it worked;
     - renaming the open file stops on a refusal instead of opening the OTHER file that owns the name. */
const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const CON = fs.readFileSync(path.join(ROOT, 'dashboard', 'console.js'), 'utf8');
const VI = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard', 'i18n', 'vi.json'), 'utf8'));
const EN = JSON.parse(fs.readFileSync(path.join(ROOT, 'dashboard', 'i18n', 'en.json'), 'utf8'));

const fails = [];
const check = (name, cond) => {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails.push(name);
};
const between = (from, to) => {
  const a = typeof from === 'string' ? CON.indexOf(from) : CON.search(from);
  return a < 0 ? '' : CON.slice(a, CON.indexOf(to, a + 1));
};
// FormData built as `x.append('k', 'v')`, in either quote style.
const appends = (k, v) => new RegExp('\\w+\\.append\\([\'"]' + k + '[\'"], ' + v + '\\)');

// ---- 1. The create form always carries create=1 ----
const form = between(/function _newFileForm\(\w+\)/, '\n\t}\n');
check('the new-file form exists', form.length > 0);
check('CANARY: the new-file form sends create=1', appends('create', '[\'"]1[\'"]').test(form));

// ---- 2. Every "new file" path goes through that form ----
const filesPage = between(
  "el.querySelector('#fmNewFile').onclick",
  "el.querySelector('#fmUpload')",
);
check('Files page: new file uses the create form', /_newFileForm\(/.test(filesPage));
check(
  'Files page: new file no longer builds its own empty save',
  !appends('content', '[\'"][\'"]').test(filesPage),
);
check(
  'Files page: the list reloads only after a create that worked',
  /const (\w+) = await _askFileName\([\s\S]*if \(\1\) load\(cur\)/.test(filesPage),
);
const tree = between(/async function _vtAddFile\(\w+, \w+\)/, 'async function _vtRename');
check(
  'Vault tree: new file uses the create form',
  /_newFileForm\((\w+)\)[\s\S]*openNote\(\1,/.test(tree),
);
check(
  'CANARY: Vault tree does not open a file when the create was refused',
  /const (\w+) = await _askFileName\([\s\S]*if \(!\1\) return;/.test(tree) &&
    tree.search(/if \(!\w+\) return;/) < tree.indexOf('openNote('),
);
const daily = between('async function _vtOpenTodayNote', 'function _vtWire()');
check(
  'daily note: created with create=1 so a note made meanwhile is kept',
  appends('create', '[\'"]1[\'"]').test(daily),
);

// No other place creates a file by saving nothing: an empty `content` is only sent together with create=1.
// Each append sits on its own line now: the create=1 must be the very next append on the same FormData.
const emptySaves = [
  ...CON.matchAll(/(\w+)\.append\(['"]content['"], ['"]['"]\);\n\s*(\w+\.append\([^\n]*)/g),
];
check(
  'CANARY: every empty save in console.js also sends create=1',
  emptySaves.length > 0 &&
    emptySaves.length === (CON.match(/\.append\(['"]content['"], ['"]['"]\)/g) || []).length &&
    emptySaves.every(
      (m) => m[2] === m[1] + ".append('create', '1');" || m[2] === m[1] + '.append("create", "1");',
    ),
);

// ---- 3. A refusal is shown, not swallowed ----
const opError = between(/async function _fileOpError\(\w+, \w+\)/, '\n\t}\n');
check(
  "the server's sentence is returned to the caller",
  /(\w+)\.error \|\| window\.t\(['"]app\.err_net['"]\)/.test(opError),
);
check(
  'a non-OK answer counts as an error even without a body',
  /(\w+)\.ok && !(\w+)\.error \?/.test(opError),
);
const ask = between(/async function _askFileName\(\w+, \w+\)/, '\n\t}\n');
check(
  'the name box keeps itself open on an error (save returns the sentence)',
  /async function _askFileName\(\w+, (\w+)\)[\s\S]*save: \((\w+)\) => \1\(\2\)/.test(ask),
);
check(
  'without the box, the error is still said',
  /const (\w+) = await \w+\(\w+\);\s*if \(\1\) \{\s*alert\(\1\);\s*return false;\s*\}/.test(ask),
);

// ---- 4. Rename paths ----
const rename = between(/async function doRename\(\w+, \w+\)/, 'async function doDelete');
check(
  "Files page: rename reports the server's answer",
  /_fileOpError\(['"]\/files\/rename['"], \w+\)/.test(rename),
);
const treeRename = between(/async function _vtRename\(\w+, \w+\)/, 'async function _vtDelete');
check(
  "Vault tree: rename reports the server's answer",
  /_fileOpError\(['"]\/files\/rename['"], \w+\)/.test(treeRename),
);
const openRename = between(/async function _neRenameCur\(\w+, \w+\)/, '_neLichSu.forEach');
check(
  "open file: rename reads the server's answer",
  /const (\w+) = await _fileOpError\(['"]\/files\/rename['"], \w+\)/.test(openRename),
);
check(
  'CANARY: open file: a refused rename stops before the new path is opened',
  /const (\w+) = await _fileOpError\([^)]*\);\s*if \(\1\) \{[^}]*return;\s*\}/.test(openRename) &&
    openRename.search(/if \(\w+\) \{[^}]*return;\s*\}/) > 0 &&
    openRename.search(/if \(\w+\) \{[^}]*return;\s*\}/) <
      openRename.search(/const \w+ = \w+ \? \w+ \+ ['"]\/['"] \+ \w+ : \w+;/),
);
check(
  'no rename in console.js swallows the answer any more',
  !/try \{\s*await fetch\(['"]\/files\/rename['"]/.test(CON) &&
    !/await fetch\(['"]\/files\/rename['"], \{ method: ['"]POST['"], body: \w+ \}\);\s*load/.test(
      CON,
    ),
);

// ---- 5. Words for the boxes exist in both languages ----
for (const key of [
  'cs.fm_new_file_title',
  'cs.fm_new_file_ph',
  'cs.fm_new_dir_title',
  'cs.fm_create_do',
  'cs.fm_rename_title',
  'cs.fm_rename_do',
  'cs.vt_new_file_ph',
]) {
  check('i18n has ' + key + ' in vi and en', !!VI[key] && !!EN[key]);
  check('console.js uses ' + key, CON.includes('"' + key + '"') || CON.includes("'" + key + "'"));
}

if (fails.length) {
  console.log('\n' + fails.length + ' FAILED: ' + fails.join('; '));
  process.exit(1);
}
console.log('\nall ok');
