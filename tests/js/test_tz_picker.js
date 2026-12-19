// dashboard/tz-picker.js: the timezone dropdown used both by first-run setup and by Settings.
//   node tests/js/test_tz_picker.js
'use strict';
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const dashboardDir = path.resolve(__dirname, '..', '..', 'dashboard');
const pickerSource = fs.readFileSync(path.join(dashboardDir, 'tz-picker.js'), 'utf8');

let failureCount = 0;
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failureCount++;
}

// Load the picker in a fresh sandbox. `t` returns the key unchanged, i.e. no dictionary is
// loaded, so the module has to fall back to its own English labels.
function loadPicker(intlImpl) {
  const sandbox = {
    window: { t: (key) => key },
    Intl: intlImpl,
    Date,
    String,
    Math,
    isNaN,
    console,
  };
  vm.createContext(sandbox);
  vm.runInContext(pickerSource, sandbox);
  return sandbox.window.NaotaTz;
}

const picker = loadPicker(Intl);

// --- API and offset labels ---
check('NaotaTz is exported', picker && typeof picker.options === 'function');
check('detect gives back the browser zone as a string', typeof picker.detect() === 'string');
const offsetCases = [
  ['Ho Chi Minh is UTC+07:00 (no daylight saving)', 'Asia/Ho_Chi_Minh', 'UTC+07:00'],
  ['Kolkata keeps its extra half hour', 'Asia/Kolkata', 'UTC+05:30'],
  ['UTC is UTC+00:00', 'UTC', 'UTC+00:00'],
  ['an unknown zone gets an empty label', 'Mars/Olympus', ''],
];
for (const [label, zone, expected] of offsetCases) {
  check(label, picker.offsetLabel(zone) === expected);
}

// --- The rendered <option> list ---
const tokyoHtml = picker.options('Asia/Tokyo');
const selectedOptions = tokyoHtml.match(/<option value="[^"]+" selected>/g) || [];
check(
  'one option and only one is selected',
  selectedOptions.length === 1 && selectedOptions[0].includes('Asia/Tokyo'),
);
check(
  'the list opens with a suggestions group',
  tokyoHtml.indexOf('<optgroup label="Suggested">') === 0,
);
check('the complete list follows', tokyoHtml.includes('<optgroup label="All timezones">'));

const optionValues = tokyoHtml.match(/<option value="([^"]+)"/g) || [];
check(
  'no zone is listed twice',
  optionValues.length > 20 && new Set(optionValues).size === optionValues.length,
);
check(
  'legacy browser names are mapped to current IANA ones',
  tokyoHtml.includes('value="Asia/Ho_Chi_Minh"') &&
    !tokyoHtml.includes('value="Asia/Saigon"') &&
    tokyoHtml.includes('value="Asia/Kolkata"') &&
    !tokyoHtml.includes('value="Asia/Calcutta"'),
);
check('detect never hands back a legacy name', !/Saigon|Calcutta|Kiev$/.test(picker.detect()));
check('each label shows its offset', tokyoHtml.includes('(UTC+07:00) Asia/Ho Chi Minh'));

const unknownHtml = picker.options('Mars/Olympus');
check(
  'a stored zone the browser does not know still appears selected',
  /<option value="Mars\/Olympus" selected>Mars\/Olympus<\/option>/.test(unknownHtml),
);
check('labels are HTML-escaped', !picker.options('x"><script>').includes('<script>'));
check('nowIn formats as HH:MM', /^\d{2}:\d{2}$/.test(picker.nowIn('Asia/Ho_Chi_Minh')));

// --- Formatter reuse (2026-11-12) ---
// Every label once built its own Intl.DateTimeFormat on every render: roughly 420 of them,
// 50 ms on a desktop and several times that on a phone. A redraw should reuse what it has.
{
  let formattersBuilt = 0;
  const countingIntl = Object.create(Intl);
  countingIntl.DateTimeFormat = function (...args) {
    formattersBuilt++;
    return new Intl.DateTimeFormat(...args);
  };
  countingIntl.DateTimeFormat.prototype = Intl.DateTimeFormat.prototype;

  const countedPicker = loadPicker(countingIntl);
  const firstRender = countedPicker.options('Asia/Tokyo');
  const builtByFirst = formattersBuilt;
  const secondRender = countedPicker.options('Asia/Tokyo');
  const optionCount = (firstRender.match(/<option /g) || []).length;
  check(
    'first render builds about one formatter per zone (a few extra for legacy names and detect)',
    builtByFirst > 100 && builtByFirst < optionCount + 40,
  );
  check(
    'second render builds next to nothing and returns the same markup',
    formattersBuilt - builtByFirst <= 5 && secondRender === firstRender,
  );
}

// --- First-run wizard fills its list lazily ---
{
  const appJs = fs.readFileSync(path.join(dashboardDir, 'app.js'), 'utf8');
  const blockStart = appJs.indexOf("const selection = document.getElementById('wzTz');");
  const wizardBlock = appJs.slice(blockStart, appJs.indexOf('})();', blockStart));
  check(
    'the wizard builds its zone list only once it is visible, not on every start-up',
    blockStart > 0 &&
      /function fillWhenShown\(\) \{\s*if \(isShown\(\)\) \{\s*wasFilled = true;\s*fillFields\(\);\s*\}\s*\}/.test(
        wizardBlock,
      ) &&
      !/\n\tfillFields\(\);\n/.test(wizardBlock) &&
      /addEventListener\('naota:i18n', \(\) => \{\s*if \(wasFilled\) fillFields\(\);\s*\}\)/.test(wizardBlock),
  );
}

if (failureCount) {
  console.log(`\nFAILED ${failureCount}`);
  process.exit(1);
}
console.log('\nOK - test_tz_picker: everything holds');
