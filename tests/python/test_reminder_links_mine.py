"""Reminders from "Mine" carry a task card, so the owner can tick the item or open it on the Tasks page.

What is pinned here:
  - one card link "[name](#mt=<h|t|a>:<id>@<today>@<brain>)" rides along in the web chat and the bell;
  - the kind letter is h for a habit, t for a task and a for an appointment (no tick box for an appointment);
  - brackets or newlines inside the name cannot cut the link short;
  - Telegram and Zalo receive the plain line (`ngan`), never the in-app card;
  - the card line never becomes the bell headline, the second line or the push body;
  - an id that is not a simple slug produces no card;
  - the dashboard regex accepts what the server writes and renders a tick box, the name and an open button;
  - a card rendered again later (after leaving the page, or a reload) shows the stored tick, not an empty box.

    python tests/run.py reminder_links_mine
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import my_tasks  # noqa: E402
import notice_text  # noqa: E402

failed_labels = []
DASHBOARD = Path(ROOT) / 'dashboard'
CARD_DAY = '2026-12-04'


def check(name, condition, detail=None):
    suffix = '' if condition or detail is None else f'  {detail!r}'
    print(('ok   ' if condition else 'FAIL ') + name + suffix)
    if not condition:
        failed_labels.append(name)


def card_for(task_id, title, day=CARD_DAY, **options):
    return my_tasks.chat_card({'id': task_id, 'title': title}, day, **options)


def run_node(script, *args):
    """Run a node snippet with the given arguments and hand back what it printed."""
    completed = subprocess.run(
        ['node', '-e', script, *args], capture_output=True, text=True, timeout=60
    )
    return completed.stdout


# --- Building the card -----------------------------------------------------------------------
habit_card = my_tasks.chat_card(
    {'id': 'm_abc123', 'title': 'Chạy bộ 3 buổi / tuần'},
    CARD_DAY,
    'path:/brains/My Notes',
    'habit',
)
check(
    'GUARD: the card encodes kind, id, day and the brain',
    habit_card
    == '[Chạy bộ 3 buổi / tuần](#mt=h:m_abc123@2026-12-04@path%3A%2Fbrains%2FMy%20Notes)',
    habit_card,
)
check('a task gets the letter t', '(#mt=t:m_t@' in card_for('m_t', 'Pay', kind='task'))
check('an appointment gets the letter a', '(#mt=a:m_a@' in card_for('m_a', 'Meet', kind='appt'))
messy_card = card_for('m_o', 'Đọc [sách]\nhay')
check(
    'brackets and newlines are removed from the name',
    messy_card.startswith('[Đọc sách hay](#mt='),
    messy_card,
)
check('an unusual id yields no card', card_for('a b)', 'x') == '')
check('an invalid day yields no card', card_for('m_x', 'x', day='today') == '')

# --- The card line never becomes headline, summary or push body --------------------------------
reminder_text = 'Nhắc thói quen: Chạy bộ. Làm hôm nay để bắt đầu chuỗi giữ lửa.\n\n' + habit_card
headline = notice_text.headline(reminder_text)
check('the headline is still the reminder sentence', headline.startswith('Nhắc thói quen: Chạy bộ'))
second_line = notice_text.summary(reminder_text, headline)
check('GUARD: the card line is not taken as the second line', second_line == '', second_line)
check(
    'an ordinary line that contains a link still counts',
    notice_text.summary('Title\nĐã xong 3 việc, xem [ở đây](#task=k:1).', 'Title') != '',
)

# --- A tick: the chat gets the card, outside channels the plain line ----------------------------
brain_dir = Path(tempfile.mkdtemp(prefix='naota-links-'))
notifications = []


def save_text(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


async def record_notify(chat_id, text, brain='', dedup='', source='habit', ngan=''):
    notifications.append({'text': text, 'ngan': ngan, 'dedup': dedup})
    return True, ''


mine = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda _brain: str(brain_dir),
        atomic_write_text=save_text,
        scheduler_brains=lambda: [],
        notify=record_notify,
        tz=lambda: timezone.utc,
        brain_ui=lambda _brain: 'path:/brains/Work',
    )
)


def daily_habit(start):
    return {
        'id': 'm_run',
        'title': 'Run',
        'date': start,
        'repeat': {'unit': 'day', 'n': 1},
        'habit': {'start': start, 'remind': 'time', 'at': '00:00'},
        'done_dates': {},
    }


def save_tasks(tasks, agenda_day):
    mine.save('brain', {'rev': 0, 'projects': [], 'agenda_sent': agenda_day, 'tasks': tasks})


today = datetime.now(timezone.utc).date().isoformat()
save_tasks([daily_habit(today)], today)
asyncio.run(mine.tick())
habit_messages = [note for note in notifications if note['dedup'].startswith('habit:')]
if habit_messages:
    first = habit_messages[0]
    check(
        "GUARD: the chat copy ends with today's habit card",
        first['text'].endswith(f'[Run](#mt=h:m_run@{today}@path%3A%2Fbrains%2FWork)'),
        first['text'],
    )
    check(
        'other channels receive the plain line',
        first['ngan'] and '](#' not in first['ngan'] and 'Run' in first['ngan'],
        first['ngan'],
    )
else:
    check('the habit reminder was sent', False, notifications)

# --- The dashboard understands what the server writes --------------------------------------------
renderer_path = DASHBOARD / 'chat-render.js'
renderer_src = renderer_path.read_text(encoding='utf-8')
pattern_match = re.search(r'var (?:mt|cardMatch) = /(.+?)/\.exec\(href\);', renderer_src)
check('chat-render contains the #mt rule', bool(pattern_match))
if pattern_match:
    js_pattern = pattern_match.group(1).replace('\\/', '/')
    card_href = re.search(r'\((#mt=[^)]+)\)', habit_card).group(1)
    check(
        "GUARD: the dashboard regex accepts the server's card",
        bool(re.match(js_pattern, card_href)),
        js_pattern,
    )

# Render the cards with the real renderer in node.
RENDER_PROBE = r"""
const R = require(process.argv[1]);
const fn = R.mdToHtml;
process.stdout.write(JSON.stringify({ html: fn ? fn(process.argv[2]) : "", keys: Object.keys(R) }));
"""
markdown = 'Nhắc\n\n' + habit_card + '\n\n' + card_for('m_a', 'Họp', kind='appt')
try:
    rendered = json.loads(run_node(RENDER_PROBE, str(renderer_path), markdown) or '{}')
except Exception as error:  # no node: the regex checks above have still run
    rendered = {'err': str(error)}
html = rendered.get('html', '')
if html:
    check(
        'the habit card shows a tick box, the name and an open button',
        'class="nt-mt k-h"' in html
        and 'class="nt-mt-ck"' in html
        and 'Chạy bộ 3 buổi / tuần' in html
        and 'class="nt-task nt-mt-open" href="#task=m:m_abc123"' in html,
        html[:600],
    )
    check(
        'the appointment card comes without a tick box',
        html.count('class="nt-mt-ck"') == 1 and 'class="nt-mt k-a"' in html,
    )
else:
    check('the renderer drew the cards', False, rendered)

# --- A redrawn card shows the stored tick (ticked, left the chat, came back) ---------------------
cards_path = DASHBOARD / 'mine-cards.js'
cards_src = cards_path.read_text(encoding='utf-8') if cards_path.exists() else ''
index_html = (DASHBOARD / 'index.html').read_text(encoding='utf-8')
check(
    'GUARD: the cards ask the store for their real state',
    "fetch('/my-tasks?brain=' + encodeURIComponent(brain))" in cards_src
    and '.nt-mt:not([data-st])' in cards_src
    and "show(card, done(task, card.getAttribute('data-date')))" in cards_src,
)
check(
    'a card arriving in the chat loads that script and runs it',
    '.nt-mt:not([data-st])' in renderer_src
    and re.search(r"""(mineDo|callMineCards)\(["']hydrate["']\)""", renderer_src) is not None
    and re.search(r"""(mineDo|callMineCards)\(["']toggle["'], \w+\)""", renderer_src) is not None
    and re.search(r"""NaotaNapCham\.goi\(["']theviec["']""", renderer_src) is not None
    and '"theviec": [\n  "/static/mine-cards.js' in index_html,
)
save_tasks(
    [
        daily_habit('2026-12-01'),
        {'id': 'm_pay', 'title': 'Pay', 'date': CARD_DAY},
        {'id': 'm_open', 'title': 'Open', 'date': CARD_DAY},
    ],
    today,
)
mine.check('brain', 'm_run', CARD_DAY)
mine.check('brain', 'm_pay', CARD_DAY)
stored_tasks = mine.load('brain')['tasks']
DONE_PROBE = r"""
const R = require(process.argv[1]);
const ts = JSON.parse(process.argv[2]);
const by = {}; ts.forEach(t => { by[t.id] = t; });
const f = R.done || (() => null);
process.stdout.write(JSON.stringify([f(by.m_run, "2026-12-04"), f(by.m_run, "2026-12-05"), f(by.m_pay, "2026-12-09"),
  f(by.m_open, "2026-12-04"), f(undefined, "2026-12-04")]));
"""
try:
    states = json.loads(run_node(DONE_PROBE, str(cards_path), json.dumps(stored_tasks)) or 'null')
except Exception as error:  # no node: the source check above has still run
    states = None
    print('skip node probe:', error)
if states is not None:
    check("GUARD: a habit ticked on the card's day shows as ticked", states[0] is True, states)
    check('that habit on a different day stays open', states[1] is False, states)
    check('a one-off task done once shows ticked on every card', states[2] is True, states)
    check(
        'an open task and a missing task both stay open',
        states[3] is False and states[4] is False,
        states,
    )

if failed_labels:
    raise SystemExit(f'{len(failed_labels)} failed: {failed_labels}')
print('all ok')
