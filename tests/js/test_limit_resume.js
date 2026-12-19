/* limit-resume.js: the card saying the plan's quota ran out and the turn re-runs at HH:MM.
       node tests/js/test_limit_resume.js
   Only the pure helpers are exercised (describe / fmtWhen / fmtLeft): the card text has to
   match the state the server sends, and the "time left" line has to read naturally. No DOM. */
const limitResume = require('../../dashboard/limit-resume.js');

const failedLabels = [];
function check(label, passed) {
  console.log((passed ? 'ok   ' : 'FAIL ') + label);
  if (!passed) failedLabels.push(label);
}

// Fixed reference point: 2026-09-05 10:00 local time. Built from local fields so the result
// does not depend on the machine's timezone.
const NOW = new Date(2026, 8, 5, 10, 0, 0).getTime() / 1000;
const MINUTE = 60;
const HOUR = 3600;
const DAY = 86400;
const describeAt = (status) => limitResume.describe(status, NOW);

// --- fmtLeft: remaining time in words ---
const leftCases = [
  ['fmtLeft: 0 gives empty', 0, ''],
  ['fmtLeft: 30 s reads as under a minute', 30, 'còn dưới 1 phút'],
  ['fmtLeft: 42 minutes', 42 * MINUTE + 5, 'còn 42 phút'],
  ['fmtLeft: 1 hour 5 minutes', HOUR + 5 * MINUTE, 'còn 1 giờ 5 phút'],
  ["fmtLeft: a whole 2 hours has no trailing ' 0 phut'", 2 * HOUR, 'còn 2 giờ'],
];
for (const [label, seconds, expected] of leftCases) {
  check(label, limitResume.fmtLeft(seconds) === expected);
}

// --- fmtWhen: clock time, plus the date when it is not today ---
const whenCases = [
  ['fmtWhen: same day shows hour:minute only', NOW + 3661, '11:01'],
  ['fmtWhen: another day adds day/month', NOW + DAY * 2, '10:00 ngày 07/09'],
  ['fmtWhen: 0 gives empty', 0, ''],
];
for (const [label, epoch, expected] of whenCases) {
  check(label, limitResume.fmtWhen(epoch, NOW) === expected);
}

// --- describe: an automatic re-run is booked ---
{
  const booked = describeAt({ state: 'scheduled', auto: true, resume_at: NOW + 42 * MINUTE });
  check(
    'scheduled: states the time and how long is left',
    booked.text === 'Tự chạy lại lúc 10:42' && booked.left === 'còn 42 phút',
  );
  check(
    'scheduled: checkbox and run-now button shown, not busy',
    booked.showAuto && booked.showNow && !booked.busy && booked.auto,
  );
  const overdue = describeAt({ state: 'scheduled', auto: true, resume_at: NOW - 5 });
  check(
    'scheduled but past due: waiting on the server',
    /chờ máy chủ/.test(overdue.text) && overdue.left === '',
  );
}

// --- describe: auto re-run is off, for each reason ---
{
  const manual = describeAt({ state: 'off', auto: false, reason: 'off', resume_at: NOW + 600 });
  check(
    'off: names the reset time and says it will not re-run',
    manual.text === 'Hạn mức mở lại lúc 10:10. Không tự chạy lại.' &&
      manual.showAuto &&
      !manual.auto,
  );
  const noReset = describeAt({ state: 'off', auto: false, reason: 'no_reset' });
  check(
    'no_reset: explains, and has NO checkbox (turning it on would mean nothing)',
    /không nói lúc nào/.test(noReset.text) && !noReset.showAuto && noReset.showNow,
  );
  const partial = describeAt({ state: 'off', auto: false, reason: 'partial' });
  check(
    'partial: quota ran out mid-answer, only a re-run button, no checkbox',
    /giữa chừng/.test(partial.text) && !partial.showAuto && partial.showNow && !partial.busy,
  );
  const exhausted = describeAt({
    state: 'off',
    auto: false,
    reason: 'max_attempts',
    max_attempts: 3,
  });
  check('max_attempts: says it tried 3 times', /3 lần/.test(exhausted.text) && !exhausted.showAuto);
  const distant = describeAt({
    state: 'off',
    auto: false,
    reason: 'too_far',
    resume_at: NOW + DAY * 3,
  });
  check(
    'too_far: names the date of the reset',
    /08\/09/.test(distant.text) && /quá xa/.test(distant.text),
  );
}

// --- describe: the remaining states ---
{
  const running = describeAt({ state: 'running' });
  check(
    'running: busy, no button',
    running.busy && !running.showNow && /Đang chạy lại/.test(running.text),
  );
  const done = describeAt({ state: 'done', done_at: NOW + 60 });
  check('done: says when it re-ran', done.text === 'Đã chạy lại lúc 10:01.' && !done.showNow);
  const supersededByMessage = describeAt({ state: 'cancelled' });
  check(
    'cancelled: explains a newer message replaced it',
    /tin mới/.test(supersededByMessage.text) && !supersededByMessage.showNow,
  );
  // Pressing Stop in the chat also drops the pending re-run (the server's _stop_web_chat sends
  // reason "stopped"), and the card has to say that rather than blame a new message.
  const stopped = describeAt({ state: 'cancelled', reason: 'stopped' });
  check(
    'cancelled by Stop: says the turn was stopped',
    /bị dừng/.test(stopped.text) && !/tin mới/.test(stopped.text) && !stopped.showNow,
  );
  const pending = describeAt({ state: 'pending', resume_at: NOW + 600 });
  check(
    'pending (no resume frame yet): only the reset time, no buttons',
    pending.text === 'Hạn mức mở lại lúc 10:10.' && !pending.showNow && !pending.showAuto,
  );
  check('null input does not throw', typeof describeAt(null).text === 'string');
}

// The card text must not contain long dashes of either kind.
const STATES = ['scheduled', 'off', 'running', 'done', 'cancelled', 'gone', 'pending'];
const everyCardText = STATES.map(
  (state) =>
    describeAt({ state, auto: state === 'scheduled', reason: 'off', resume_at: NOW + 100 }).text,
).join(' ');
check(
  'no em or en dash in any card',
  everyCardText.indexOf('\u2014') === -1 && everyCardText.indexOf('\u2013') === -1,
);

if (failedLabels.length) {
  console.log('\n' + failedLabels.length + ' FAIL');
  process.exit(1);
}
console.log('\nOK, everything holds');
