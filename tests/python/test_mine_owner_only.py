"""Only the owner puts tasks on the Mine tab.

    python tests/run.py mine_owner_only

The complaint, verbatim: "đang bị nhầm thông báo với giao việc, giao việc là tạo nhiệm vụ còn
thông báo thì không đưa vào giao việc". A webhook (new POS order) and a customer bot (new
Messenger customer) were announcing events by adding "Xử lý đơn mới..." entries to the Mine
tab through `naota_mytask`. What this file holds in place:

  1. The owner's live turn (dashboard or the owner's own channel) can still add, edit and
     tick, and so can a turn with no identity at all (owner chat on an engine that cannot yet
     carry a turn).
  2. Anyone else (customer bot, Kanban job, reminder, webhook, team step, Auto) gets every
     list-changing op refused, with a note to put the news in the final answer, and nothing
     is written. Listing still works.
  3. Background entry points (webhook run, webhook workflow, loop cycle) bind a non-owner
     turn, so none of them can pass for the owner.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import tempfile
from pathlib import Path

import my_tasks  # noqa: E402
import plugins_host  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(label, passed, note=''):
    print(('ok   ' if passed else 'FAIL ') + label + (f'  {note}' if note and not passed else ''))
    if not passed:
        failures.append(label)


VAULT = Path(tempfile.mkdtemp(prefix='naota-mine-owner-'))
PLUGIN_DIR = ROOT / 'system/plugins/naota-mine'
OWNER_TASK = 'Gọi nhà cung cấp'
NAMELESS_TASK = 'Việc từ Grok'
WEBHOOK_TITLE = 'Xử lý đơn mới từ webhook POS: khách Nguyễn Dư'


def write_file(path, text):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_text(text, encoding='utf-8')


def load_mine_tool():
    """Load the bundled naota-mine plugin and return its tool callable at full access."""
    spec = importlib.util.spec_from_file_location('naota_mine_plugin', PLUGIN_DIR / 'plugin.py')
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    context = plugins_host.PluginContext('naota-mine', 'bundled', PLUGIN_DIR, str(VAULT))
    plugin.register(context)
    return plugins_host._make_call(context._tools[0], context, 'full')


task_store = my_tasks.MyTasks(
    my_tasks.MyTasksDeps(brain_root=lambda brain: str(brain), atomic_write_text=write_file)
)
my_tasks._FEATURE = task_store
mine_tool = load_mine_tool()


def task_titles():
    return [task.get('title') for task in task_store.load(str(VAULT)).get('tasks') or []]


def call_as(turn, args):
    """Run the Mine tool with `turn` bound as the current turn and return its text answer."""
    token = turn_context.bind(turn)
    try:
        return str(asyncio.run(mine_tool(args)))
    finally:
        turn_context.reset(token)


def is_background_non_owner(captured, channel):
    return (
        len(captured) == 1
        and captured[0]
        and captured[0].get('kenh') == channel
        and not captured[0].get('la_chu')
    )


# ---- 1. The owner ----------------------------------------------------------------------
dashboard_owner = turn_context.make('dashboard', chat_id='s1', la_chu=True, session_id='s1')
answer = call_as(dashboard_owner, {'op': 'add', 'title': OWNER_TASK})
check(
    "the owner's dashboard chat adds a task",
    'OK' in answer and OWNER_TASK in task_titles(),
    answer,
)
answer = call_as(
    turn_context.make('telegram', '42', 'private', '42', True),
    {'op': 'check', 'name': OWNER_TASK},
)
check("the owner's own channel ticks it", 'REFUSED' not in answer, answer)
answer = call_as(None, {'op': 'add', 'title': NAMELESS_TASK})
check(
    "a turn with no identity (an engine that cannot carry it) is the owner's chat",
    NAMELESS_TASK in task_titles(),
    answer,
)

# ---- 2. Everybody else -----------------------------------------------------------------
non_owner_turns = {
    'a customer bot (even at full access)': turn_context.make(
        'messenger', '701', 'private', '701', False
    ),
    'a Kanban job': turn_context.make('kanban', chat_id='web:s1', job='kanban:t1'),
    'a reminder': turn_context.make('reminder', chat_id='42', job='rem:r1:1'),
    'a webhook run': turn_context.make('background'),
    'a team step': turn_context.make('team', chat_id='team1', team_gate='g1'),
    "Auto's own turn": turn_context.make('pulse', chat_id='web:s1', job='pulse:1'),
}
for caller, turn in non_owner_turns.items():
    titles_before = task_titles()
    answer = call_as(turn, {'op': 'add', 'title': WEBHOOK_TITLE})
    check(
        f'{caller}: adding is refused, nothing written, told to report in the answer',
        answer.startswith('REFUSED')
        and 'final answer' in answer
        and task_titles() == titles_before,
        answer,
    )
    answer = call_as(turn, {'op': 'delete', 'name': OWNER_TASK})
    check(
        f"{caller}: deleting the owner's task is refused too",
        answer.startswith('REFUSED') and OWNER_TASK in task_titles(),
        answer,
    )

answer = call_as(non_owner_turns['a webhook run'], {'op': 'list', 'scope': 'all'})
check(
    'listing still works in a background run',
    NAMELESS_TASK in answer and 'REFUSED' not in answer,
    answer,
)

# ---- 3. Background entry points bind a non-owner turn ---------------------------------
import reminders  # noqa: E402

captured_turns = []


class StopBeforeEngine(BaseException):
    """Raised as soon as the system prompt is requested, so no engine is ever built."""


class CapturingDeps:
    build_agent_prompt = None

    def build_system_prompt(self, brain):
        captured_turns.append(turn_context.current())
        raise StopBeforeEngine()


def run_reminder_task(text):
    try:
        asyncio.run(reminder_feature._run_task('brain', text))
    except StopBeforeEngine:
        pass


reminder_feature = object.__new__(reminders.RemindersFeature)
reminder_feature.deps = CapturingDeps()

run_reminder_task('Có đơn mới: báo anh')
check(
    'a webhook run with no turn of its own runs under a background turn, never as the owner',
    is_background_non_owner(captured_turns, 'background'),
    captured_turns,
)
check('and the turn is gone once the run ends', turn_context.current() is None)

captured_turns.clear()
reminder_token = turn_context.bind(turn_context.make('reminder', chat_id='42', job='rem:r1:1'))
try:
    run_reminder_task('7h nhắc anh')
finally:
    turn_context.reset(reminder_token)
check(
    'a reminder keeps its own turn',
    len(captured_turns) == 1 and captured_turns[0].get('kenh') == 'reminder',
    captured_turns,
)

# A loop cycle and a webhook whose action is a workflow; both used to run with no turn.
import self_improve  # noqa: E402

captured_turns.clear()
loop_feature = object.__new__(self_improve.LoopFeature)
loop_feature.lock = asyncio.Lock()
loop_feature.get_loop = lambda brain, slug: {'goal': 'x', 'mode': 'full', 'name': slug}
loop_feature.deps = type('D', (), {'brain_root': staticmethod(lambda b: str(VAULT))})()
loop_feature._running = None


async def capture_cycle(brain, slug, loop, reason):
    captured_turns.append(turn_context.current())
    return {'ok': True}


loop_feature._run_cycle_inner = capture_cycle
asyncio.run(loop_feature.run_cycle('brain', 'kiem-don', 'manual'))
check(
    'a loop cycle (even started with Run now) runs under a loop turn, never as the owner',
    is_background_non_owner(captured_turns, 'loop'),
    captured_turns,
)

import main  # noqa: E402

captured_turns.clear()


async def capture_workflow(*args, **kwargs):
    captured_turns.append(turn_context.current())
    yield {'type': 'done', 'result': 'ok'}


real_execute_workflow = main.execute_workflow
main.execute_workflow = capture_workflow
try:
    asyncio.run(main._webhook_run_workflow('brain', 'don-moi', 'Có đơn mới', 'full'))
finally:
    main.execute_workflow = real_execute_workflow
check(
    'a webhook workflow action runs under a background turn',
    is_background_non_owner(captured_turns, 'background'),
    captured_turns,
)

if failures:
    print(f'\nFAIL - test_mine_owner_only: {len(failures)} failed')
    raise SystemExit(1)
print('\nOK - test_mine_owner_only: all pass')
