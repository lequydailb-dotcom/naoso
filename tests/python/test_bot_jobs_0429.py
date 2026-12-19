"""A job a chatbot created belongs to that bot.

The case: the Tasks page listed every job under Naota Core, although most were created by the
owner's Zalo assistant bot. Expected:
  - a dedicated bot's turn carries `bot_id` in turn_context (a string, so no hook can change it for
    the next reader);
  - naota_schedule stamps the bot on a reminder (bot_id in POST /reminders) and on a loop (bot_id:
    in the frontmatter), naota_task stamps a Kanban job created_by "bot:<id>", and the owner's own
    turns stamp nothing;
  - reminders keep and show bot_id, loops keep it across a save, repeat hints still see bot jobs;
  - older jobs are guessed from the bot's turn log: made during exactly one bot turn (the same chat
    when the job names one), a loop by the chat it reports to on the day it was saved; two bots at
    once or no turn means Naota Core; a guess once made is kept; bots of another brain are ignored;
  - the stats count a bot's jobs for the bot's assistant, or for the bot itself when that assistant
    is not in the brain.

Run:
    python tests/python/test_bot_jobs_0429.py
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import importlib.util
import json
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import bot_jobs  # noqa: E402
import my_tasks  # noqa: E402
import reminders  # noqa: E402
import self_improve  # noqa: E402
import task_stats  # noqa: E402
import turn_context  # noqa: E402
import work_log  # noqa: E402
from task_store import TaskStore  # noqa: E402

failed = []


def check(label, passed, detail=''):
    print(
        ('ok   ' if passed else 'FAIL ') + label + ('' if passed or not detail else f'  [{detail}]')
    )
    if not passed:
        failed.append(label)


def load_system_plugin(name):
    module_name = 'plugin_' + name.replace('-', '_')
    spec = importlib.util.spec_from_file_location(
        module_name, ROOT / 'system' / 'plugins' / name / 'plugin.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_text(path, text):
    Path(path).write_text(text, encoding='utf-8')


VN_TIME = timezone(timedelta(hours=7))
NOW = time.time()
BOT_ID = 'bot_vu'

# ---- the turn context ----
bot_turn = turn_context.from_meta('zalo_personal', {'chat_id': 'c1', 'user_id': 'u1'}, la_chu=False)
bot_turn['bot_id'] = BOT_ID
context_token = turn_context.bind(bot_turn)
reader_copy = turn_context.current()
reader_copy['bot_id'] = 'bot_evil'
check(
    'the bot of the turn can be read, and a reader cannot change it',
    turn_context.current()['bot_id'] == BOT_ID,
)

# ---- naota_schedule ----
schedule_plugin = load_system_plugin('naota-schedule')
check('naota_schedule reads the bot of the turn', schedule_plugin._turn_bot() == BOT_ID)
posted = {}


async def capture_post(payload, brain_name=''):
    posted.update(payload)
    return 'ok'


schedule_plugin._post_reminder = capture_post
vault = Path(tempfile.mkdtemp(prefix='naota-botjobs-'))


def schedule(spec):
    asyncio.run(schedule_plugin._do_create(str(vault), spec))


schedule({'name': 'Báo cáo', 'prompt': 'Gửi báo cáo', 'schedule': '0 7 * * *'})
check('a reminder made in a bot turn carries bot_id', posted.get('bot_id') == BOT_ID, posted)
schedule({'name': 'Soi đơn', 'prompt': 'Soi đơn mới', 'schedule': '2 tiếng', 'chat_id': 'zalo:c1'})
loop_file_text = (vault / 'Naota' / 'loops' / 'soi-don.md').read_text(encoding='utf-8')
check(
    'a loop made in a bot turn carries bot_id in its frontmatter',
    'bot_id: "bot_vu"' in loop_file_text,
    loop_file_text,
)

# ---- naota_task ----
task_plugin = load_system_plugin('naota-task')
enqueued = {}


class RecordingTasks:
    deps = SimpleNamespace(workflows_dir=lambda v: str(vault / 'workflows'))
    store = SimpleNamespace(get_task=lambda tid: {'created_at': time.time(), 'status': 'triage'})

    def enqueue(self, *args):
        enqueued['created_by'] = args[7]
        return 't_1'

    def board_view(self, v):
        return {'orchestration': 'auto'}


task_plugin._feature = lambda: (RecordingTasks(), '')
TOOL_CONTEXT = SimpleNamespace(vault_root=str(vault))
task_plugin._them({'title': 'Gom đơn', 'chat_id': 'c1'}, TOOL_CONTEXT)
check(
    'a Kanban job made in a bot turn is created by bot:<id>',
    enqueued.get('created_by') == 'bot:bot_vu',
    enqueued,
)
turn_context.reset(context_token)
posted.clear()
schedule({'name': 'Nhắc chủ', 'prompt': 'Nhắc', 'schedule': '0 8 * * *'})
task_plugin._them({'title': 'Việc của chủ', 'chat_id': 'c9'}, TOOL_CONTEXT)
check(
    "the owner's own turn stamps nothing",
    'bot_id' not in posted and enqueued.get('created_by') == 'chat',
    (posted, enqueued),
)

# ---- the reminders store ----
reminder_feature = reminders.RemindersFeature.__new__(reminders.RemindersFeature)
reminder_feature.deps = SimpleNamespace(
    brain_root=lambda b: str(vault), atomic_write_text=write_text
)
reminder_feature._dang_chay = set()
reminder_feature._load = lambda brain: {'reminders': []}
stored = {}
reminder_feature._save = lambda brain, data: stored.update(data)
reminder_feature._register = lambda brain: None
reminder_feature.notify_status = lambda: (True, '')
made = reminder_feature._create(
    'b', 'Gửi báo cáo', delay_min=5, created_by='naota_schedule', bot_id=BOT_ID
)
malformed = reminder_feature._create('b', 'x', delay_min=5, bot_id='../../etc')
shown = reminder_feature._view(made)
check(
    'a reminder keeps its bot and shows who made it',
    shown['bot_id'] == BOT_ID and shown['created_by'] == 'naota_schedule',
)
check('a malformed bot id is dropped', 'bot_id' not in malformed)

# ---- a loop keeps bot_id across a save ----
LOOPS_DIR = vault / 'Naota' / 'loops'
loop_feature = self_improve.LoopFeature.__new__(self_improve.LoopFeature)
loop_feature.deps = SimpleNamespace(atomic_write_text=write_text)
loop_feature._loops_dir = lambda brain: LOOPS_DIR
loop_feature._loop_path = lambda brain, slug: LOOPS_DIR / f'{slug}.md'
loop = loop_feature._norm_loop(
    {'name': 'Soi đơn', 'bot_id': BOT_ID, 'goal': 'custom'}, 'Soi đơn mới', 'soi-don'
)
check('a loop file is read together with its bot', loop['bot_id'] == BOT_ID)
loop['enabled'] = True
loop_feature.save_loop('b', loop)
check(
    'a loop keeps its bot when saved again (toggle, edit)',
    ('bot_id: bot_vu' in (LOOPS_DIR / 'soi-don.md').read_text(encoding='utf-8')) is True,
)
hint_store = TaskStore(Path(tempfile.mkdtemp()) / 'k.sqlite3')
hint_brain = str(Path(tempfile.mkdtemp()).resolve())
for _ in range(3):
    hint_store.enqueue(
        hint_brain, 'Tổng hợp đơn Zalo', 'x', created_by='bot:bot_vu', dedupe_title=False
    )
check(
    'repeat hints still see the jobs a bot made',
    bool(hint_store.repeat_hints(hint_brain)),
    hint_store.repeat_hints(hint_brain),
)

# ---- guessing older jobs from the turn log ----
main_brain = Path(tempfile.mkdtemp(prefix='naota-botjobs-brain-'))
main_root = str(main_brain.resolve())
other_brain = Path(tempfile.mkdtemp(prefix='naota-botjobs-other-'))
brain_roots = {'main': main_root, 'other': str(other_brain.resolve())}
BOTS = [
    {
        'id': BOT_ID,
        'name': 'Naota An',
        'icon': 'headset',
        'brain': 'main',
        'agent': {'brain': 'main', 'slug': 'vu'},
    },
    {
        'id': 'bot_shop',
        'name': 'Shop',
        'brain': 'main',
        'agent': {'brain': 'main', 'slug': 'ghost'},
    },
    {'id': 'bot_far', 'name': 'Far', 'brain': 'other', 'agent': {}},
]
turn_logs = {
    BOT_ID: [
        {'ts': NOW - 3000, 'chat_id': 'zalo:c1', 'dap': 'ok'},
        {'ts': NOW - 1000, 'chat_id': 'c1', 'dap': 'ok'},
        {'ts': NOW - 500, 'chat_id': 'c1', 'dap': '', 'bo_qua': 'skip'},
    ],
    'bot_shop': [
        {'ts': NOW - 1000, 'chat_id': 's7', 'dap': 'ok'},
        {'ts': NOW - 20000, 'chat_id': 's7', 'dap': 'ok'},
    ],
    'bot_far': [{'ts': NOW - 7000, 'chat_id': 'f1', 'dap': 'ok'}],
}


def old_reminder(reminder_id, made_before, chat='', made_by='naota_schedule', **extra):
    entry = {'id': reminder_id, 'created_by': made_by, 'created_at': NOW - made_before}
    if 'bot_id' not in extra:
        entry['chat_id'] = chat
    entry.update(extra)
    return entry


REMINDERS = [
    old_reminder('r_new', 99999, bot_id=BOT_ID),  # already stamped
    old_reminder('r_old', 3100),  # inside one of vu's turns
    old_reminder('r_both', 1100),  # two bots answering at that moment
    old_reminder('r_chat', 1100, chat='s7'),  # names the shop's chat
    old_reminder('r_dash', 3100, made_by='dashboard'),  # typed by the owner
    old_reminder('r_far', 7100),  # only the other brain's bot was answering
]
(main_brain / 'Naota').mkdir(parents=True)
write_text(main_brain / 'Naota' / 'reminders.json', json.dumps({'reminders': REMINDERS}))
kanban = TaskStore(Path(tempfile.mkdtemp()) / 'kb.sqlite3')
stamped_job = kanban.enqueue(main_root, 'Gom đơn', 'x', created_by='bot:bot_vu')
older_job = kanban.enqueue(main_root, 'Đồng bộ kho', 'x', created_by='chat', chat_id='zalo:c1')
owner_job = kanban.enqueue(main_root, 'Việc chủ giao', 'x', created_by='user')
with kanban._lock:
    kanban._db.execute('UPDATE tasks SET created_at=? WHERE id=?', (NOW - 1050, older_job))
    kanban._db.commit()
saved_day = datetime.fromtimestamp(NOW - 1000, VN_TIME).date().isoformat()
LOOPS = [
    {'slug': 'soi-don', 'bot_id': BOT_ID, 'owner_chat': '', 'updated': saved_day},
    {'slug': 'cham-khach', 'bot_id': '', 'owner_chat': 'zalo:s7', 'updated': saved_day},
    {'slug': 'bao-cao', 'bot_id': '', 'owner_chat': '', 'updated': saved_day},
]
job_deps = bot_jobs.BotJobsDeps(
    brain_root=lambda brain: brain_roots.get(brain, brain),
    list_bots=lambda: BOTS,
    turns=lambda bot: turn_logs.get(bot, []),
    task_store=lambda: kanban,
    loops=lambda root: LOOPS,
)


def owner_map():
    return bot_jobs.job_map(job_deps, 'main', VN_TIME)


mapping = owner_map()
owners = mapping['jobs']
check(
    "only this brain's bots",
    {bot['id'] for bot in mapping['bots']} == {BOT_ID, 'bot_shop'},
    mapping['bots'],
)
check('a stamped reminder keeps its bot', owners.get('r:r_new') == BOT_ID)
check(
    'an old reminder made during one bot turn goes to that bot',
    owners.get('r:r_old') == BOT_ID,
    owners,
)
check('two bots answering at that moment: no guess (Naota Core)', 'r:r_both' not in owners)
check(
    'a reminder naming a chat goes to the bot of that chat',
    owners.get('r:r_chat') == 'bot_shop',
    owners,
)
check('a reminder the owner made on the dashboard is never guessed', 'r:r_dash' not in owners)
check('a bot of another brain is never matched', 'r:r_far' not in owners)
check(
    "Kanban: stamped and guessed jobs are mapped, the owner's own stays",
    owners.get('k:' + stamped_job) == BOT_ID
    and owners.get('k:' + older_job) == BOT_ID
    and 'k:' + owner_job not in owners,
    owners,
)
check(
    'loops: by stamp, by the chat they report to on that day, none without a chat',
    owners.get('l:soi-don') == BOT_ID
    and owners.get('l:cham-khach') == 'bot_shop'
    and 'l:bao-cao' not in owners,
    owners,
)
turn_logs[BOT_ID] = []
check(
    'a guess is kept after the turn log is trimmed',
    owner_map()['jobs'].get('r:r_old') == BOT_ID,
)

# ---- the stats ----
for reminder_id, title, seconds_ago in (
    ('r_old', 'Báo cáo', 60),
    ('r_chat', 'Chăm khách', 50),
    ('r_dash', 'Nhắc chủ', 40),
):
    work_log.append(
        main_root, 'reminder', reminder_id, title, 'ok', mode='task', ts=NOW - seconds_ago
    )
owner_tasks = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(
        brain_root=lambda b: main_root, tz=lambda: VN_TIME, atomic_write_text=write_text
    )
)
stats = task_stats.TaskStats(
    task_stats.TaskStatsDeps(
        brain_root=lambda b: main_root,
        my_tasks=lambda: owner_tasks,
        task_store=lambda: kanban,
        tz=lambda: VN_TIME,
        agent_names=lambda b: {'vu': 'Trợ lý Vũ'},
        bot_jobs=lambda b: owner_map(),
    )
)
today = datetime.now(VN_TIME).date().isoformat()
per_agent = {row['key']: row for row in stats.compute('main', today, today)['ai']['agents']}
check(
    "stats: the bot's job counts for its assistant",
    per_agent.get('vu', {}).get('n') == 1 and per_agent['vu']['name'] == 'Trợ lý Vũ',
    per_agent,
)
check(
    'stats: a bot whose assistant is not here counts as the bot',
    per_agent.get('bot:bot_shop', {}).get('name') == 'Shop',
    per_agent,
)
check(
    "stats: the owner's reminder stays with Naota Core",
    per_agent.get('core', {}).get('n') == 1,
    per_agent,
)

print(f'\n{len(failed)} failed' if failed else '\nall passed')
raise SystemExit(1 if failed else 0)
