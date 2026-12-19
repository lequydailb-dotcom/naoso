/* Result cards of reminders and loops collapse to a single line in chat (dashboard/chat-viec.js).

       node tests/js/test_reminder_card_fold.js

   Three or four schedules a day, each leaving a 5 to 10 line card, made the conversation long
   and the older turns hard to find. A schedule that ran cleanly now collapses into a strip like
   the background-job strip in the top bar: kind icon, schedule name, run time and a caret; a
   tap expands it. Anything that failed, got blocked, asks a question or is unverified stays
   expanded, because that is exactly the card someone has to read. */
const fs = require('fs');
const path = require('path');

const dashboardDir = path.join(__dirname, '..', '..', 'dashboard');
const readDashboard = (name) => fs.readFileSync(path.join(dashboardDir, name), 'utf8');
const styleCss = readDashboard('style.css');
const viStrings = JSON.parse(readDashboard(path.join('i18n', 'vi.json')));
const enStrings = JSON.parse(readDashboard(path.join('i18n', 'en.json')));
const ChatViec = require('../../dashboard/chat-viec.js');

const failed = [];
function check(label, passed, detail) {
  const suffix = !passed && detail ? '  [' + String(detail).slice(0, 400) + ']' : '';
  console.log((passed ? 'ok   ' : 'FAIL ') + label + suffix);
  if (!passed) failed.push(label);
}

// Just enough of a DOM element for the calls chat-viec.js makes.
function makeNode() {
  const classes = new Set();
  const node = {
    _html: '',
    _on: {},
    _attr: {},
    get innerHTML() {
      return this._html;
    },
    set innerHTML(value) {
      this._html = String(value);
    },
    classList: {
      add: (name) => classes.add(name),
      remove: (name) => classes.delete(name),
      contains: (name) => classes.has(name),
    },
    setAttribute(name, value) {
      this._attr[name] = String(value);
    },
    insertAdjacentHTML(position, markup) {
      this._html = position === 'afterbegin' ? markup + this._html : this._html + markup;
    },
    addEventListener(eventName, handler) {
      this._on[eventName] = handler;
    },
    querySelector(selector) {
      const bubbleHtml = node._bubble._html;
      switch (selector) {
        case '.bubble':
          return node._bubble;
        case '.viec-mo':
          return /class="viec-mo"/.test(bubbleHtml) ? node._open : null;
        case '.viec-pill':
          return /class="viec-pill"/.test(bubbleHtml) ? node._row : null;
        default:
          return null;
      }
    },
  };
  return node;
}
// A chat message holding a bubble, plus the page button and strip the selectors hand back.
function makeMessage(bubbleHtml) {
  const message = makeNode();
  message._bubble = makeNode();
  message._bubble._html = bubbleHtml;
  message._open = makeNode();
  message._row = makeNode();
  return message;
}

const ranAt = new Date(2026, 11, 2, 15, 0).getTime() / 1000;
const viewedAt = new Date(2026, 11, 2, 18, 0).getTime();

// --- 1. the block records when the result arrived ---------------------------------------------
const withTime = ChatViec.tach(
  '<!-- NAOTA_VIEC: {"kind":"reminder","status":"done","title":"example.com","id":"r1","at":"' +
    ranAt +
    '"} -->\nDone.',
);
check(
  'the run time comes out of the block',
  withTime.viec && withTime.viec.at === ranAt,
  JSON.stringify(withTime.viec),
);
check(
  'an older block with no time still parses',
  ChatViec.tach('<!-- NAOTA_VIEC: {"kind":"reminder","status":"done"} -->x').viec.at === undefined,
);

// --- 2. which cards collapse -----------------------------------------------------------------
check(
  'a cleanly finished reminder collapses',
  ChatViec.folds({ kind: 'reminder', status: 'done' }),
);
check('a cleanly finished loop collapses', ChatViec.folds({ kind: 'loop', status: 'done' }));
const STAYS_OPEN = ['failed', 'blocked', 'timeout', 'hoi', 'kiem', 'review', 'cancelled'];
for (const status of STAYS_OPEN) {
  check(
    'a reminder ending as ' + status + ' stays expanded',
    !ChatViec.folds({ kind: 'reminder', status }),
  );
}
check(
  'an unverified result stays expanded',
  !ChatViec.folds({ kind: 'reminder', status: 'done', acceptance_check: 'unverified' }),
);
check(
  'a finished Kanban task is left alone (only schedules collapse)',
  !ChatViec.folds({ kind: 'task', status: 'done' }),
);

// --- 3. the collapsed strip ------------------------------------------------------------------
const head = (card) => ChatViec.dauThe(card, viewedAt);
let markup = head({
  kind: 'reminder',
  status: 'done',
  title: 'example.com - write posts',
  at: ranAt,
});
check(
  'one strip line whose button expands it, starting closed',
  /class="viec-head viec-strip"><button type="button" class="viec-pill" aria-expanded="false"/.test(
    markup,
  ),
  markup,
);
check(
  'the kind is an icon, not a word',
  /class="viec-kico"/.test(markup) &&
    markup.indexOf('>' + viStrings['viec.reminder_done'] + '<') === -1,
  markup,
);
check(
  'name, run time and caret are all there',
  /class="viec-pill-txt">example.com - write posts</.test(markup) &&
    /class="viec-pill-meta">15:00</.test(markup) &&
    /class="viec-caret"/.test(markup),
  markup,
);
const spokenLabel =
  'aria-label="' + viStrings['viec.reminder_done'] + ': example.com - write posts, 15:00';
check('screen readers still hear the kind', markup.indexOf(spokenLabel) !== -1, markup);
const pageButton = new RegExp(
  'class="viec-mo" data-trang="selfimprove" title="' +
    viStrings['viec.mo_dinh_ky'] +
    '" aria-label="',
);
check(
  'the page link is an icon button named by its tooltip',
  pageButton.test(markup) && !/class="viec-mo"[^>]*>[^<]*<span>/.test(markup),
  markup,
);
check(
  'a run on another day also shows the date',
  ChatViec.runTime(new Date(2026, 11, 1, 9, 5).getTime() / 1000, viewedAt) === '09:05 01/12',
);
markup = head({ kind: 'loop', status: 'done', title: '', at: ranAt });
check(
  'an unnamed loop shows its short kind name',
  markup.indexOf('>' + viStrings['viec.loop_short'] + '<') !== -1,
  markup,
);
markup = head({ kind: 'reminder', status: 'failed', title: 'x', at: ranAt });
check(
  'a failed card keeps the full header, with an icon page button as well',
  markup.indexOf('viec-strip') === -1 &&
    /class="viec-head"/.test(markup) &&
    /class="viec-mo"[^>]*title="/.test(markup),
  markup,
);

// --- 4. ve collapses the card and a tap toggles it -------------------------------------------
let message = makeMessage('<p>Posted 10 articles.</p>');
ChatViec.ve(message, {
  kind: 'reminder',
  status: 'done',
  title: 'example.com',
  id: 'r1',
  at: ranAt,
});
const isFolded = () => message.classList.contains('viec-gon');
check(
  'the card is collapsed and tagged with its kind',
  isFolded() &&
    message.classList.contains('msg-viec') &&
    message.classList.contains('viec-k-reminder'),
);
const strip = message._row;
check('the strip reacts to clicks', typeof strip._on.click === 'function');
strip._on.click();
check('one tap expands it', !isFolded() && strip._attr['aria-expanded'] === 'true');
strip._on.click();
check('a second tap collapses it again', isFolded() && strip._attr['aria-expanded'] === 'false');
message = makeMessage('<p>Error</p>');
ChatViec.ve(message, { kind: 'reminder', status: 'failed', title: 'x' });
check('a failed card is left expanded', !isFolded());

// --- 5. styles and strings -------------------------------------------------------------------
const CSS_RULES = [
  [
    'the card body is hidden while collapsed',
    /\.msg-viec\.viec-gon \.viec-than[^{]*\{ display: none; \}/,
  ],
  [
    'the page button only appears once expanded',
    /\.msg-viec\.viec-gon \.viec-strip \.viec-mo \{ display: none; \}/,
  ],
  [
    'collapsed, the card frame disappears and only the strip remains',
    /\.msg-viec\.viec-gon \.bubble \{ background: none; border: 0;/,
  ],
  [
    'strip and button never wrap onto two lines',
    /\.msg-viec \.viec-strip \{[^}]*flex-wrap: nowrap/,
  ],
  [
    'the strip is 44px tall with 16px text',
    /\.viec-pill \{[^}]*height: 44px;[^}]*font-size: 16px;/,
  ],
  [
    'the caret rotates when expanded',
    /\.viec-pill\[aria-expanded="true"\] \.viec-caret \{ transform: rotate\(-135deg\)/,
  ],
];
for (const [label, rule] of CSS_RULES) check(label, rule.test(styleCss));
check(
  'both languages carry the strings',
  viStrings['viec.xem'] &&
    enStrings['viec.xem'] &&
    viStrings['viec.loop_short'] &&
    enStrings['viec.loop_short'],
);

console.log(failed.length ? '\n' + failed.length + ' FAILED' : '\nall ok');
process.exit(failed.length ? 1 : 0);
