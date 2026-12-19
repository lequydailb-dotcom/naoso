/*
 * The pure parts of dashboard/task-suggest.js, the obsidian-tasks style suggestions.
 *
 *   node tests/js/test_task_suggest.js
 *
 * No browser needed: tsTaskStart recognises an empty "- [ ]" line, and tsDateOptions computes
 * the quick dates (today, tomorrow, the weekend, next week).
 */
const { tsDateOptions, tsTaskStart } = require('../../dashboard/task-suggest.js');

let failureCount = 0;
function check(label, passed) {
  console.log(`${passed ? 'ok  ' : 'FAIL '}${label}`);
  if (!passed) failureCount++;
}

// tsTaskStart: only a bare checkbox opener counts.
const NBSP = '\u00a0';
check("start: a standard '- [ ]'", tsTaskStart('- [ ] '));
check("start: '- []' without the inner space still counts", tsTaskStart('- []'));
check("start: a ticked '- [x]'", tsTaskStart('- [x] '));
check("start: '* [ ]' with a star", tsTaskStart('* [ ]'));
check(
  'start: the non-breaking spaces contenteditable produces',
  tsTaskStart(`-${NBSP}[${NBSP}]${NBSP}`),
);
check('start: no space after the dash -> no', !tsTaskStart('-[ ]'));
check('start: text after the box -> no (it is already a task)', !tsTaskStart('- [ ] mua sữa'));
check('start: an ordinary sentence -> no', !tsTaskStart('hello world'));

// The quick-date options for a day, keyed by their label.
function datesFrom(year, monthIndex, day) {
  const options = tsDateOptions(new Date(year, monthIndex, day));
  const byLabel = Object.fromEntries(options.map((option) => [option.label, option]));
  return { options, byLabel };
}

// 2026-07-28 is a Tuesday.
const tuesday = datesFrom(2026, 6, 28);
check('date: today', tuesday.byLabel['Hôm nay'].date === '2026-07-28');
check('date: tomorrow', tuesday.byLabel['Ngày mai'].date === '2026-07-29');
check(
  'date: the weekend is the coming Saturday',
  tuesday.byLabel['Cuối tuần (thứ 7)'].date === '2026-08-01',
);
check(
  'date: next week is the following Monday',
  tuesday.byLabel['Tuần sau (thứ 2)'].date === '2026-08-03',
);
check(
  'date: there is an entry to pick a date by hand',
  tuesday.options.some((option) => option.pick),
);

// On a Saturday (2026-08-01) "the weekend" means NEXT Saturday, not today.
const saturday = datesFrom(2026, 7, 1);
check(
  'date: on a Saturday the weekend jumps a week',
  saturday.byLabel['Cuối tuần (thứ 7)'].date === '2026-08-08',
);
// On a Monday (2026-08-03) "next week" is the Monday after.
const monday = datesFrom(2026, 7, 3);
check(
  'date: on a Monday next week jumps a week',
  monday.byLabel['Tuần sau (thứ 2)'].date === '2026-08-10',
);

console.log('');
if (failureCount) {
  console.log(`${failureCount} test FAIL`);
  process.exit(1);
}
console.log('Tất cả test task-suggest OK');
