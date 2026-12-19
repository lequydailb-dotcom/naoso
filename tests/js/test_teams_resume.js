/*
 * The Team chat no longer freezes on a phone (dashboard/teams.js). On an iPhone it used to hang
 * until the app was closed completely and opened again.
 *
 *   node tests/js/test_teams_resume.js
 */
'use strict';
const fs = require('fs');
const path = require('path');

const teamsSource = fs.readFileSync(
  path.join(__dirname, '..', '..', 'dashboard', 'teams.js'),
  'utf8',
);

let failureCount = 0;
function check(label, passed) {
  console.log(`${passed ? 'ok   ' : 'FAIL '}${label}`);
  if (!passed) failureCount++;
}

// True when teams.js matches every one of the patterns.
const hasAll = (...patterns) => patterns.every((pattern) => pattern.test(teamsSource));

check(
  'each request gives up after a while (a hung fetch used to keep Send disabled for good)',
  hasAll(
    /var REQUEST_TIMEOUT_MS = 30000;/,
    /init\.signal = aborter\.signal;\s*watchdog = setTimeout\(function \(\) \{\s*aborter\.abort\(\);\s*\}, REQUEST_TIMEOUT_MS\);/,
    /function \(outcome\) \{\s*stopWatchdog\(\);\s*return outcome;\s*\},\s*function \(failure\) \{\s*stopWatchdog\(\);\s*throw failure;\s*\}/,
    /var stopWatchdog = function \(\) \{\s*clearTimeout\(watchdog\);/,
  ),
);
// With the pending bubble (sendOutboxEntry) the composer frees up at once; a send that gave up
// marks the bubble "Not sent" with Try again, which re-posts the SAME body and client id
// (see test_team_pending_send.js).
check(
  'a send that gave up leaves the composer usable and keeps its client id for the retry',
  hasAll(
    /\.catch\(function \(\) \{\s*hasFailed\(tr\('teams\.err_network'\)\);\s*\}\);/,
    /request\('POST', teamPath\('\/messages'\), outboxEntry\.body\)/,
    /if \(openEl && openEl\.state === 'failed'\) \{\s*sendOutboxEntry\(openEl\);/,
  ),
);
check(
  'after 20 s or more away the open team is read again (dead iPhone socket); a quick switch reloads nothing',
  hasAll(
    /var AWAY_THRESHOLD_MS = 20000,\s*hiddenSince = 0;/,
    /if \(document\.visibilityState === 'hidden'\) \{\s*hiddenSince = Date\.now\(\);\s*return;\s*\}/,
    /if \(wentAway\) \{\s*if \(state\.jumped === null \|\| state\.jumped === undefined\) fetchMessages\(false\);\s*fetchQueue\(\);\s*fetchTeam\(\);/,
  ),
);
check(
  'the resume handler is still bound to visibilitychange',
  hasAll(/document\.addEventListener\('visibilitychange', handleVisible\)/),
);
const EM_DASH = String.fromCharCode(0x2014);
const EN_DASH = String.fromCharCode(0x2013);
check('no em or en dash', !teamsSource.includes(EM_DASH) && !teamsSource.includes(EN_DASH));

process.exit(failureCount ? 1 : 0);
