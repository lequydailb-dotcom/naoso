/* The "install as app" path must work on DESKTOP browsers too, not only on phones.

   Root cause of the old gap: the manifest listed one PNG icon with sizes "any". That
   value is only valid for SVG, so desktop Chrome and Edge judged the page not
   installable and never offered the install button. iOS reads apple-touch-icon
   instead, which is why the phone kept working and the desktop did not.

   Everything below reads the real source files: square PNG icons with explicit sizes,
   the icon files on disk, and app.js wiring beforeinstallprompt to the
   "Mở như app" button.

       node tests/js/test_cai_app_desktop.js
*/
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepoFile = (relPath) => fs.readFileSync(path.join(repoRoot, relPath), 'utf8');
const dashboardHas = (fileName) => fs.existsSync(path.join(repoRoot, 'dashboard', fileName));

const manifest = JSON.parse(readRepoFile('dashboard/manifest.json'));
const indexHtml = readRepoFile('dashboard/index.html');
const appJs = readRepoFile('dashboard/app.js');
const styleCss = readRepoFile('dashboard/style.css');

const failedChecks = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedChecks.push(label);
}

// Installability criteria that live in the manifest itself.
const iconList = manifest.icons || [];
const iconWithSize = (size) => iconList.find((icon) => icon.sizes === size);
check('manifest declares a 192x192 icon', !!iconWithSize('192x192'));
check('manifest declares a 512x512 icon', !!iconWithSize('512x512'));
check(
  'every icon is typed image/png',
  iconList.every((icon) => icon.type === 'image/png'),
);
check(
  "no PNG icon still says sizes 'any' (Chrome rejects that)",
  !iconList.some((icon) => icon.sizes === 'any'),
);
check('display stays standalone', manifest.display === 'standalone');

// Orientation must be left to the device. A "portrait" lock makes Android / One UI
// squeeze a rotated tablet into a narrow dimmed column, which wastes the wide
// multi-column dashboard layout.
const declaredOrientation = manifest.orientation;
check('manifest does not lock portrait', declaredOrientation !== 'portrait');
check('manifest does not lock landscape', declaredOrientation !== 'landscape');
check(
  "orientation is 'any' or absent (follows the rotation sensor)",
  declaredOrientation === undefined || declaredOrientation === 'any',
);

// An icon named in the manifest but missing on disk blocks installation as well.
for (const iconFile of ['icon-192.png', 'icon-512.png']) {
  check('dashboard/' + iconFile + ' exists on disk', dashboardHas(iconFile));
}

// The status-bar button that offers installation.
check(
  'index.html carries the installAppBtn button',
  indexHtml.indexOf('id="installAppBtn"') !== -1,
);
check(
  'button starts hidden (shown only once the browser says it can install)',
  /id="installAppBtn"[^>]*hidden|hidden[^>]*id="installAppBtn"/.test(indexHtml),
);
check('style.css styles .install-app-btn', styleCss.indexOf('.install-app-btn') !== -1);

// app.js has to follow the Chromium install flow step by step.
const appContains = (snippet) => appJs.indexOf(snippet) !== -1;
check('listens for beforeinstallprompt', appContains("addEventListener('beforeinstallprompt'"));
check(
  'suppresses the automatic mini-infobar (preventDefault)',
  /beforeinstallprompt[\s\S]{0,200}preventDefault\(\)/.test(appJs),
);
check('install dialog opens only on click (prompt())', appContains('.prompt()'));
check(
  'no button when already running as an app (display-mode: standalone)',
  appContains('display-mode: standalone'),
);
check('button hides after install (appinstalled)', appContains("addEventListener('appinstalled'"));

// Changing the manifest needs a new ?v= so browsers drop the cached copy.
const manifestVersionMatch = indexHtml.match(/manifest\.json\?v=(\d+)/) || [];
check('manifest.json link bumped to ?v= 3 or later', Number(manifestVersionMatch[1] || 0) >= 3);

console.log();
if (failedChecks.length) {
  console.log('FAILED ' + failedChecks.length + ': ' + failedChecks.join(', '));
  process.exit(1);
}
console.log('OK - test_cai_app_desktop: all checks passed');
