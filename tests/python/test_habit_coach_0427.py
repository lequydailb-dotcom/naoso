"""Tasks page: the habit coach and Google Calendar.

What must hold:
  - Core's reply is parsed as JSON; a line that is too long, has a long dash, or uses a placeholder its
    key does not allow is thrown out (the fixed line remains); unknown habits are ignored;
  - the prompt includes every habit's state and how each nudge style has done so far;
  - refresh_coach stores today's lines; GET /my-tasks hands them back (minus the log);
  - the daily reminder sends Core's nudge for the habit, records its style, and ticking the habit that
    day marks the nudge followed, which the next prompt counts;
  - no model, or a model that fails: nothing is stored and the fixed lines remain;
  - gcal_read finds a calendar connection and its list tool, fills the time window by the tool's own
    schema, parses JSON replies and workspace-mcp plain lines, drops cancelled events, and reports
    "not connected" when there is none;
  - GET /my-tasks/calendar is cached for five minutes.

Run:
    python tests/python/test_habit_coach_0427.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

import gcal_read  # noqa: E402
import my_tasks  # noqa: E402

EM_DASH = '\u2014'
EN_DASH = '\u2013'
failures = []


def expect(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ') + label + ('' if passed or not detail else f'  [{detail}]')
    )
    if not passed:
        failures.append(label)


def client_for(feature):
    app = FastAPI()
    app.include_router(feature.router)
    return TestClient(app)


# ---- reading Core's reply ----
reply = (
    'Sure: {"head": {"all": "Xong cả {n}, mình tự hào ghê", "part": "Còn {left} thôi, cố lên {bad}",\n'
    ' "mile": "Thêm {left} ngày là chạm mốc {n} của {name}", "week": "x' + 'y' * 200 + '"},\n'
    ' "habits": {"m_a": {"frozen": "{name} đang đóng băng, chuỗi {n} ngày chờ bạn", '
    f'"nudge": "Mình chờ {{name}} nãy giờ {EM_DASH} làm đi mà", "style": "sulk"}},\n'
    '            "m_ghost": {"nudge": "x"}}}'
)
parsed = my_tasks.parse_coach(reply, {'m_a'})
expect('the JSON is found inside surrounding prose', bool(parsed))
head = parsed['head']
expect('a line using a placeholder its key may not use is dropped', 'part' not in head, head)
expect('an overlong line is dropped', 'week' not in head)
expect(
    'the good lines survive',
    head.get('all', '').startswith('Xong cả {n}') and '{left}' in head.get('mile', ''),
)
nudge = parsed['habits']['m_a']['nudge']
expect('a long dash is turned into a comma', EM_DASH not in nudge and ', làm đi mà' in nudge)
expect('an unknown habit is left out', 'm_ghost' not in parsed['habits'])
expect('the nudge keeps the style it came with', parsed['habits']['m_a']['style'] == 'sulk')
expect('a reply without JSON is rejected', my_tasks.parse_coach('I cannot help', {'m_a'}) is None)
expect(
    "fill() drops today's numbers in",
    my_tasks.fill('Chuỗi {n} ngày của {name}', n=5, name='đọc sách') == 'Chuỗi 5 ngày của đọc sách',
)

history = [
    {'style': 'sulk', 'sent': 1, 'done': 2},
    {'style': 'sulk', 'sent': 1, 'done': 0},
    {'style': 'cheer', 'sent': 1, 'done': 0},
    {'style': 'fixed', 'sent': 1, 'done': 1},
]
by_style = my_tasks.style_stats(history)
expect(
    'per-style stats count what was sent and what was followed',
    by_style['sulk'] == {'sent': 2, 'done': 1} and by_style['cheer'] == {'sent': 1, 'done': 0},
)
habit_row = {
    'id': 'm_a',
    'title': 'Đọc sách',
    'cur': 4,
    'frozen': True,
    'done_today': False,
    'rest': False,
    'usual': '21:10',
    'last14': 'ffffffffffffit',
}
prompt = my_tasks.coach_prompt([habit_row], by_style, True)
expect(
    'the prompt includes the state of the habit',
    all(part in prompt for part in ('id=m_a', 'streak 4', 'frozen=true', '21:10')),
)
expect('the prompt includes what has worked', 'sulk: sent 2, done after 1' in prompt)
expect('the prompt asks for Vietnamese using bạn/mình', 'Vietnamese' in prompt and 'bạn' in prompt)
expect('the prompt has no long dash of its own', EM_DASH not in prompt and EN_DASH not in prompt)

# ---- refresh, tick, check, GET ----
brain_dir = Path(tempfile.mkdtemp(prefix='naota-coach-'))


def write_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


outbox, prompts = [], []


async def fake_notify(chat_id, text, brain='', dedup='', source='habit', ngan=''):
    outbox.append((text, dedup, ngan))
    return True, ''


CORE_REPLY = {
    'head': {'all': 'Xong hết {n} rồi!', 'start': 'Bắt đầu thôi'},
    'habits': {
        'm_due': {
            'nudge': '{name}: chuỗi {n} ngày đang đợi bạn đó nha',
            'style': 'challenge',
            'frozen': '{name} đóng băng rồi',
        }
    },
}


async def fake_core(text):
    prompts.append(text)
    return json.dumps(CORE_REPLY)


def daily(task_id, title, habit):
    return {
        'id': task_id,
        'title': title,
        'date': today,
        'repeat': {'unit': 'day', 'n': 1},
        'habit': habit,
        'done_dates': {},
    }


# Pick a zone where it is roughly noon right now, so both the 05:00 coach gate and the 00:00 reminder
# are open whenever the test runs.
zone = timezone(timedelta(hours=12 - datetime.now(timezone.utc).hour))
today = datetime.now(zone).date().isoformat()
coach = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda b: str(brain_dir),
        atomic_write_text=write_file,
        scheduler_brains=lambda: [],
        notify=fake_notify,
        tz=lambda: zone,
        ask=fake_core,
    )
)
coach.save(
    'brain',
    {
        'rev': 0,
        'projects': [],
        'tasks': [
            daily('m_due', 'Read 30 minutes', {'start': today, 'remind': 'time', 'at': '00:00'}),
            daily('m_plain', 'Pay bills', None),
        ],
    },
)

expect(
    "refresh_coach stores today's lines", asyncio.run(coach.refresh_coach('brain', today)) is True
)
stored = coach.load_coach('brain')
expect(
    "the store keeps today's date, the head and the habit lines",
    stored['date'] == today
    and stored['head']['all'] == 'Xong hết {n} rồi!'
    and stored['habits']['m_due']['style'] == 'challenge',
)
expect('only habits end up in the prompt', 'm_due' in prompts[0] and 'm_plain' not in prompts[0])

coach._coach_tried.clear()
asyncio.run(coach.tick())
# The morning "Mine" list can leave in the same tick; only the habit nudges matter here.
nudges = [item for item in outbox if str(item[1]).startswith('habit:')]
# The web chat copy adds "mark done" links below the line; the bare line is sent as `ngan`.
expect(
    "the reminder sends Core's nudge with today's numbers",
    nudges
    and nudges[0][2] == 'Read 30 minutes: chuỗi 0 ngày đang đợi bạn đó nha'
    and nudges[0][0].startswith(nudges[0][2]),
    outbox,
)
expect('Core is not asked a second time that day (lines are stored)', len(prompts) == 1)
last = (coach.load_coach('brain')['log'] or [{}])[-1]
expect(
    'the nudge is logged together with its style',
    last.get('id') == 'm_due' and last.get('style') == 'challenge' and not last.get('done'),
)
coach.check('brain', 'm_due', today, 'me', True)
last = coach.load_coach('brain')['log'][-1]
expect('ticking the habit that day marks the nudge as followed', bool(last.get('done')))
expect(
    'and the following prompt counts it',
    my_tasks.style_stats(coach.load_coach('brain')['log'])['challenge'] == {'sent': 1, 'done': 1},
)

page = client_for(coach).get('/my-tasks', params={'brain': 'brain'}).json()
expect(
    "GET /my-tasks hands back today's coach lines",
    page['coach']['date'] == today and page['coach']['head']['all'] == 'Xong hết {n} rồi!',
)
expect(
    'including each habit frozen line, but neither the log nor the nudges',
    page['coach']['habits'] == {'m_due': {'frozen': '{name} đóng băng rồi'}}
    and 'log' not in page['coach'],
)


async def failing_core(text):
    raise RuntimeError('background engine not ready')


offline = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda b: str(brain_dir), atomic_write_text=write_file, ask=failing_core
    )
)
snapshot = offline.load_coach('brain')
expect(
    'without a model nothing is stored and the fixed lines remain',
    asyncio.run(offline.refresh_coach('brain', today)) is False
    and offline.load_coach('brain') == snapshot,
)

# ---- gcal_read ----
expect(
    'the Google Calendar connector is treated as a calendar',
    gcal_read.is_calendar({'connector_id': 'google-calendar'}),
)
expect(
    'a custom connection labelled calendar is treated as one too',
    gcal_read.is_calendar({'connector_id': 'custom', 'label': 'Lịch công ty (Calendar)'}),
)
expect('Gmail is not', not gcal_read.is_calendar({'connector_id': 'gmail', 'label': 'Gmail'}))
LIST_SCHEMA = {
    'properties': {'calendarId': {}, 'timeMin': {}, 'timeMax': {}, 'maxResults': {}},
    'required': ['calendarId'],
}
catalog = [
    {'name': 'create_event'},
    {'name': 'list_calendars'},
    {'name': 'list_events', 'inputSchema': LIST_SCHEMA},
]
chosen = gcal_read.pick_tool(catalog)
expect(
    'list_events gets picked, create_event never does', chosen and chosen['name'] == 'list_events'
)
expect(
    'a reading tool about events is recognised by name',
    gcal_read.pick_tool([{'name': 'delete_event'}, {'name': 'get_upcoming_events'}])['name']
    == 'get_upcoming_events',
)
start, end = '2026-10-31T00:00:00+07:00', '2026-11-14T00:00:00+07:00'
expect(
    "the window and the calendar go into the tool's own argument names",
    gcal_read.build_args(chosen, start, end, {})
    == {'calendarId': 'primary', 'timeMin': start, 'timeMax': end, 'maxResults': 100},
)
workspace_tool = {
    'name': 'get_events',
    'inputSchema': {
        'properties': {'user_google_email': {}, 'time_min': {}, 'time_max': {}},
        'required': ['user_google_email'],
    },
}
filled = gcal_read.build_args(workspace_tool, 'a', 'b', {'env': {'USER_GOOGLE_EMAIL': 'x@y.z'}})
expect('workspace-mcp takes the email from its connection', filled['user_google_email'] == 'x@y.z')
expect(
    'when a required argument cannot be filled the tool is not called',
    gcal_read.build_args(workspace_tool, 'a', 'b', {}) is None,
)

calendar_json = json.dumps(
    {
        'items': [
            {
                'id': 'e1',
                'summary': 'Họp nhà cung cấp',
                'start': {'dateTime': '2026-10-31T09:00:00+07:00'},
                'end': {'dateTime': '2026-10-31T10:00:00+07:00'},
                'location': 'Kho',
                'htmlLink': 'https://calendar.google.com/event?eid=1',
            },
            {
                'id': 'e2',
                'summary': 'Nghỉ lễ',
                'start': {'date': '2026-11-02'},
                'end': {'date': '2026-11-03'},
            },
            {
                'id': 'e3',
                'summary': 'Đã huỷ',
                'status': 'cancelled',
                'start': {'dateTime': '2026-10-31T11:00:00+07:00'},
            },
        ]
    }
)
found = gcal_read.parse_events(calendar_json)
expect(
    'JSON events are parsed and the cancelled one is dropped',
    [e['id'] for e in found] == ['e1', 'e2'],
)
expect(
    'an all-day event is flagged',
    found[1]['all_day'] and found[1]['start'] == '2026-11-02' and not found[0]['all_day'],
)
expect(
    'location and link are kept',
    found[0]['location'] == 'Kho' and found[0]['link'].startswith('https://calendar.google.com'),
)
plain = (
    'Successfully retrieved 1 events:\n'
    '- "Gọi khách sỉ" (Starts: 2026-10-31T14:00:00+07:00, Ends: 2026-10-31T14:30:00+07:00) '
    'ID: abc123 | Link: https://calendar.google.com/event?eid=2'
)
found = gcal_read.parse_events(plain)
expect(
    'the plain lines of workspace-mcp are parsed',
    len(found) == 1
    and found[0]['title'] == 'Gọi khách sỉ'
    and found[0]['id'] == 'abc123'
    and found[0]['end'].startswith('2026-10-31T14:30'),
    found,
)


class StubPool:
    def __init__(self, raw):
        self.raw = raw
        self.calls = []

    async def list_tools(self, spec, fresh=False):
        return catalog

    async def call_tool(self, spec, name, args):
        self.calls.append((name, args))
        return self.raw


def read_calendar(conns, pool):
    return asyncio.run(
        gcal_read.events('brain', 's', 'e', conns=conns, pool=pool, spec_of=lambda c: c)
    )


pool = StubPool(calendar_json)
out = read_calendar(
    [{'connector_id': 'google-calendar', 'label': 'Google Calendar'}, {'connector_id': 'gmail'}],
    pool,
)
expect(
    'events() only queries the calendar connection',
    len(pool.calls) == 1 and pool.calls[0][0] == 'list_events',
)
expect(
    'and returns its events tagged with the source',
    out['ok']
    and out['connected']
    and [e['source'] for e in out['events']] == ['Google Calendar'] * 2,
)
out = read_calendar([{'connector_id': 'gmail'}], pool)
expect(
    'with no calendar connected it says so and calls nothing',
    out == {'ok': True, 'connected': False, 'events': [], 'sources': []} and len(pool.calls) == 1,
)
out = read_calendar(
    [{'connector_id': 'google-calendar', 'label': 'G'}], StubPool('ERROR: token expired')
)
expect(
    'an MCP error returns as an error, not as an empty calendar',
    not out['ok'] and 'token expired' in out['error'],
)

windows = []


async def fake_calendar(brain, start, end):
    windows.append((start, end))
    return {'ok': True, 'connected': True, 'events': [{'id': 'x'}]}


cached = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda b: str(brain_dir),
        atomic_write_text=write_file,
        tz=lambda: zone,
        calendar=fake_calendar,
    )
)
http = client_for(cached)
query = {'brain': 'brain', 'days': 14}
first = http.get('/my-tasks/calendar', params=query).json()
second = http.get('/my-tasks/calendar', params=query).json()
expect(
    'GET /my-tasks/calendar returns the events',
    first['events'] == [{'id': 'x'}] and second == first,
)
expect('and keeps them cached for five minutes', len(windows) == 1)
span = datetime.fromisoformat(windows[0][1]) - datetime.fromisoformat(windows[0][0])
expect(
    'the window begins today at 00:00 and covers the days asked for',
    windows[0][0].startswith(today + 'T00:00:00') and span.days == 14,
)
bare = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(brain_root=lambda b: str(brain_dir), atomic_write_text=write_file)
)
expect(
    'without calendar wiring: not connected',
    client_for(bare).get('/my-tasks/calendar').json()
    == {'ok': True, 'connected': False, 'events': []},
)

print(f'\n{len(failures)} failed' if failures else '\nall passed')
raise SystemExit(1 if failures else 0)
