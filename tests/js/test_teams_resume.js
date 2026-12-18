// the Team chat no longer hangs on a phone (dashboard/teams.js).
// On an iPhone the team chat used to hang until the app was fully closed and reopened.
//
//     node tests/js/test_teams_resume.js
'use strict';
const fs = require('fs');
const path = require('path');
const src = fs.readFileSync(path.join(__dirname, '..', '..', 'dashboard', 'teams.js'), 'utf8');
let fails = 0;
function check(name, cond) {
  console.log((cond ? 'ok   ' : 'FAIL ') + name);
  if (!cond) fails++;
}

check(
  'every request gives up after a while (a hung fetch kept Send disabled forever)',
  /var REQUEST_TIMEOUT_MS = 30000;/.test(src) &&
    /init\.signal = aborter\.signal;\s*watchdog = setTimeout\(function \(\) \{\s*aborter\.abort\(\);\s*\}, REQUEST_TIMEOUT_MS\);/.test(
      src,
    ) &&
    /function \(outcome\) \{\s*stopWatchdog\(\);\s*return outcome;\s*\},\s*function \(failure\) \{\s*stopWatchdog\(\);\s*throw failure;\s*\}/.test(
      src,
    ) &&
    /var stopWatchdog = function \(\) \{\s*clearTimeout\(watchdog\);/.test(src),
);
// Since the pending bubble (teams.js postEntry): the composer is free at once, and a send that gave up turns the
// bubble "Not sent" with Try again, which posts the SAME body and client id (test_team_pending_send.js).
check(
  'a send that gave up leaves the composer usable and keeps its client id for the retry',
  /\.catch\(function \(\) \{\s*hasFailed\(tr\('teams\.err_network'\)\);\s*\}\);/.test(src) &&
    /request\('POST', teamPath\('\/messages'\), outboxEntry\.body\)/.test(src) &&
    /if \(openEl && openEl\.state === 'failed'\) \{\s*sendOutboxEntry\(openEl\);/.test(src),
);
check(
  'back after 20 s or more: the open team is read again (dead socket on iPhone), a short switch reloads nothing',
  /var AWAY_THRESHOLD_MS = 20000,\s*hiddenSince = 0;/.test(src) &&
    /if \(document\.visibilityState === 'hidden'\) \{\s*hiddenSince = Date\.now\(\);\s*return;\s*\}/.test(
      src,
    ) &&
    /if \(wentAway\) \{\s*if \(state\.jumped === null \|\| state\.jumped === undefined\) fetchMessages\(false\);\s*fetchQueue\(\);\s*fetchTeam\(\);/.test(
      src,
    ),
);
check(
  'the resume hook is still bound to visibilitychange',
  /document\.addEventListener\('visibilitychange', handleVisible\)/.test(src),
);
check(
  'no em or en dash',
  src.indexOf(String.fromCharCode(0x2014)) < 0 && src.indexOf(String.fromCharCode(0x2013)) < 0,
);
process.exit(fails ? 1 : 0);
