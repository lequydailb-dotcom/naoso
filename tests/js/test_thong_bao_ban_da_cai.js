/*
 * Once a release is INSTALLED, the bell stops nagging about it.
 *
 *   node tests/js/test_thong_bao_ban_da_cai.js
 *
 * Reported: after reading every notification and upgrading, the unread count was still there.
 *
 * Measured first on a real page against a real server: "Read all" works. The count clears, stays
 * clear after a reload, and the state is kept in localStorage. Patching the read marker, as the
 * report suggested, would have fixed the wrong thing.
 *
 * What happened: between "Read all" and the upgrade a few more releases came out. Never read,
 * they were unread, as they should be. Then the user installed exactly those releases and the
 * bell kept counting them. A release note only matters for something you do not have yet.
 *
 * Measured on the real page (uvicorn plus the real dashboard, /notifications stubbed):
 *   - on 0.27.2 with 2 newer releases      -> bell shows 2 (old and new code alike)
 *   - after upgrading to 0.28.1            -> new code 0, old code 3
 *   - rows in the list                     -> new code 0, old code 3 rows still drawn unread
 *   - 0.29.0 appears, not installed        -> both show 1 (the fix must not mute the bell)
 * CI only has node, so this file pins the contract readable from the source.
 */
const fs = require('fs');
const path = require('path');

const DASHBOARD = path.join(__dirname, '..', '..', 'dashboard');
const notificationsSource = fs.readFileSync(path.join(DASHBOARD, 'notifications.js'), 'utf8');
const bellPanelSource = fs.readFileSync(path.join(DASHBOARD, 'bell-panel.js'), 'utf8');

const failures = [];
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failures.push(label);
}

// Rule 1: installed means no longer unread.
check('one function decides what is unread', /function isUnreadNews\(item\)/.test(notificationsSource));
check(
  'CANARY: an INSTALLED update does not count as unread',
  /if \(item\.kind === 'update' && item\.installed\) return false;/.test(notificationsSource),
);
check(
  'the bell count goes through that same function',
  /return state\.items\.filter\(isUnreadNews\);/.test(notificationsSource),
);

// Rule 2: the bell and the rows share one rule. The rows used to read state.read on their own
// while the bell used unreadItems(); two separate counts drift, and then the bell says 0 while a
// row is still bold. bell-panel.js draws the list using the function the bell counts with (exported as chuaDoc).
check(
  'CANARY: rows in the list use the same function as the bell',
  /unread: api\.chuaDoc\(x\)/.test(bellPanelSource) && /chuaDoc: isUnreadNews/.test(notificationsSource),
);
check(
  'CANARY: rows no longer check state.read themselves',
  !/state\.read\.has\(id\) \? ['"]['"] : ['"] unread['"]/.test(notificationsSource),
);

// Rule 3: the fix must not silence the bell. A release that is NOT installed is the whole reason
// the bell exists, and community or marketing news has no "installed" state, so it keeps the
// plain read/unread rule.
check(
  'the rule only touches items of kind "update"',
  /item\.kind === 'update' && item\.installed/.test(notificationsSource),
);
check(
  'marking as read by hand still works',
  /function readAllShown\(\)/.test(notificationsSource) &&
    /function markNewsRead\(/.test(notificationsSource),
);
check(
  'the read state is still saved',
  /writeIdSet\(READ_KEY, state\.read\)/.test(notificationsSource) &&
    /localStorage\.setItem\(key, JSON\.stringify/.test(notificationsSource),
);

console.log('');
if (failures.length) {
  console.log(`THẤT BẠI ${failures.length}: ${failures.join(', ')}`);
  process.exit(1);
}
console.log('OK - test_thong_bao_ban_da_cai: tất cả pass');
