/* Naota speaks up BY ITSELF while background work takes a long time.

       node tests/js/test_hoi_tham_viec_nen.js

   The report: after handing off a job the app went silent for minutes, and the owner could not tell
   whether anything was really running in the background. They wanted short lines along the lines of
   "let me check", "one moment", "still not done".

   A person doing a long task looks up now and then to say a word. Saying it too often is torture,
   though, and talking over someone is the very fault barge-in exists to fix. Hence three rules:
     - SPACED OUT: 25 seconds, then 60, then 120, then every 180 seconds.
     - Speak only when the turn director allows it (nobody talking, speaker idle).
     - Only in hands-free mode with the speaker on.
   The job count comes from /background (the server's REAL ledger), never guessed in the browser. */
const fs = require('fs');
const path = require('path');

const repoRoot = path.join(__dirname, '..', '..');
const readRepo = (rel) => fs.readFileSync(path.join(repoRoot, rel), 'utf8');
const appJs = readRepo('dashboard/app.js');
const stripJs = readRepo('dashboard/background-strip.js');
const viDictionary = JSON.parse(readRepo('dashboard/i18n/vi.json'));
const enDictionary = JSON.parse(readRepo('dashboard/i18n/en.json'));

const failed = [];
function check(label, passed, detail) {
  const note = passed || detail === undefined ? '' : '  [' + detail + ']';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + note);
  if (!passed) failed.push(label);
}

// ---------- 1. data path: server -> status strip -> app ----------
check(
  'the status strip hands voice_count to the app',
  /const voiceJobs = \(answer && answer\.voice_count\) \|\| 0;/.test(stripJs) &&
    /window\.NaotaOrb\.setVoiceJobs\(voiceJobs\)/.test(stripJs),
);
check(
  'the app receives it through NaotaOrb.setVoiceJobs',
  /setVoiceJobs: \(num\) => setVoiceJobCount\(num\)/.test(appJs),
);
const SHORT_KEY = 'app.voice_cho_viec';
const LONG_KEY = 'app.voice_cho_viec_lau';
check(
  'the check-in lines exist in both languages',
  !!viDictionary[SHORT_KEY] &&
    !!enDictionary[SHORT_KEY] &&
    !!viDictionary[LONG_KEY] &&
    !!enDictionary[LONG_KEY],
);
check(
  'each key holds several lines so one sentence is not repeated forever',
  viDictionary[SHORT_KEY].split('|').length >= 3 && enDictionary[SHORT_KEY].split('|').length >= 3,
);
check('the Vietnamese lines carry diacritics', /[ạảãáàâăêôơưđ]/i.test(viDictionary[SHORT_KEY]));
const allLines = [viDictionary, enDictionary]
  .map((dictionary) => dictionary[SHORT_KEY] + dictionary[LONG_KEY])
  .join('');
check('no em dash in the check-in lines', allLines.indexOf('\u2014') === -1);

// ---------- 2. lift the whole block out of app.js and run it ----------
const blockMatch = appJs.match(
  /let voiceJobCount = 0[\s\S]*?\ncheckInTimer = setInterval\(checkBackgroundJobs, 2000\);/,
);
check('check-in block found in app.js', !!blockMatch);

let now = 1000000; // fake clock
const spoken = [];
const fakeVoice = {
  ttsEnabled: true,
  enqueueSpeak: (text, options) => spoken.push({ t: text, o: options }),
};
const fakeTurn = {
  rp: true,
  canSpeakNow() {
    return this.rp;
  },
};
const fakeWindow = {
  t: (key) =>
    key === LONG_KEY
      ? 'Việc này lâu hơn em tưởng.|Vẫn chưa xong, em không quên đâu.'
      : 'Em vẫn đang xem, chờ chút nhé.|Chưa xong đâu, đợi em tí.',
};
const EXPORTS = `
  return {
    setJobs: setVoiceJobCount,
    tick: checkBackgroundJobs,
    interval: scheduleCheckIn,
    setHandsFree: (value) => { talkMode = value; },
    state: () => ({ count: voiceJobCount, rounds: checkInCount, since: voiceJobMark }),
  };`;
const build = new Function(
  'talkMode',
  'voice',
  'turnTaker',
  'window',
  'setInterval',
  'Date',
  (blockMatch ? blockMatch[0] : '') + EXPORTS,
);
const checkIn = build(true, fakeVoice, fakeTurn, fakeWindow, () => 0, { now: () => now });

// Move the clock forward, then let the 2-second timer fire once.
function after(ms) {
  now += ms;
  checkIn.tick();
}

// Nothing running yet: silence.
checkIn.tick();
check('no background job, nothing is said', spoken.length === 0);

// A job starts.
checkIn.setJobs(1);
check(
  'a new job records its start time',
  checkIn.state().count === 1 && checkIn.state().since === now,
);
after(10000);
check('only 10 seconds in: no check-in yet (nagging is torture)', spoken.length === 0);
after(16000); // 26 seconds in total
check('past 25 seconds: first check-in', spoken.length === 1, JSON.stringify(spoken));
check(
  'the check-in line is not counted in the read-along text',
  spoken[0].o && spoken[0].o.uncounted === true,
);
check('early on the SHORT set of lines is used', spoken[0].t.indexOf('lâu hơn em tưởng') === -1);

// The gaps grow.
after(30000);
check('30 seconds after the first: not yet time for the second (60 s)', spoken.length === 1);
after(35000); // 65 seconds since the previous check-in
check('past 60 seconds: second check-in', spoken.length === 2);
check('the third gap is 120 seconds', checkIn.interval() === 120000);
after(125000);
check('past 120 seconds: third check-in', spoken.length === 3);
check('from the fourth on it repeats every 180 seconds', checkIn.interval() === 180000);
check(
  'a long wait switches to the lines that ADMIT it is taking long',
  spoken[2].t.indexOf('lâu hơn em tưởng') >= 0 || spoken[2].t.indexOf('không quên') >= 0,
  spoken[2].t,
);

// ---------- 3. three guards that keep it from being a nuisance ----------
const spokenSoFar = spoken.length;
fakeTurn.rp = false; // the user is talking, or the speaker is busy
after(400000);
check('mid-conversation it NEVER cuts in with a check-in', spoken.length === spokenSoFar);
fakeTurn.rp = true;
checkIn.tick();
check('only once the floor is free does it speak', spoken.length === spokenSoFar + 1);

checkIn.setHandsFree(false);
after(400000);
check(
  'hands-free off (back to typing): silent, the job strip is already on screen',
  spoken.length === spokenSoFar + 1,
);
checkIn.setHandsFree(true);

fakeVoice.ttsEnabled = false;
after(400000);
check('speaker off: silent', spoken.length === spokenSoFar + 1);
fakeVoice.ttsEnabled = true;

// ---------- 4. once the work is done the check-ins stop ----------
checkIn.setJobs(0);
const cleared = checkIn.state();
check(
  'no jobs left: start time and round count are reset',
  cleared.count === 0 && cleared.since === 0 && cleared.rounds === 0,
);
after(400000);
const spokenAfterDone = spoken.length;
checkIn.tick();
check(
  'with nothing left it never speaks again',
  spoken.length === spokenAfterDone && spokenAfterDone === spokenSoFar + 1,
);

// A fresh batch of work starts the count over instead of inheriting the old, wider gaps.
checkIn.setJobs(2);
check(
  'new batch of jobs: the gap is back to 25 seconds',
  checkIn.interval() === 25000 && checkIn.state().since === now,
);

console.log(failed.length ? '\n' + failed.length + ' FAIL' : '\nTat ca OK');
process.exit(failed.length ? 1 : 0);
