"""Jobs created in a partner chat report back to that chat and run as that assistant.

The trigger: an auto-post job scheduled from a partner (agent) chat sent its failures to Naota
Core. There were three separate causes, each fixed:

1. naota_schedule left `chat_id` blank, because an agent chat never gave the model its own
   `web:<id>`, so reports fell through to Naota Core. The tool now reads the chat from the
   turn the host bound, and the agent prompt spells the id out.
2. The job lost track of the assistant that made it and ran on the plain Naota prompt. It now
   stores `agent` and runs as that assistant (its prompt, memory and owner rules), with
   NAOTA_LESSON lines going into the assistant's memory.
3. The incident desk always wrote to Naota Core. Reports now carry the chat the job came from
   and the desk writes there.

No engine, no network and no server: fakes simply record what reaches them.

    python tests/python/test_partner_jobs_report_home.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-partner-jobs-'))
sys.path.insert(0, str(ROOT / 'system' / 'plugins' / 'naota-schedule'))

import incident_desk as idk  # noqa: E402
import luot_dang_chay  # noqa: E402
import plugin as sched  # noqa: E402
import reminders  # noqa: E402
import self_improve  # noqa: E402
import turn_context  # noqa: E402

failures = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def write_text_file(path, text):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding='utf-8')


VAULT = tempfile.mkdtemp(prefix='naota-partner-vault-')
PARTNER_CHAT = 'web:s-partner'
ASSISTANT = 'dang-bai'


def inside_turn(turn, action):
    """Run `action` with `turn` bound as the current turn context."""
    token = turn_context.bind(turn)
    try:
        return action()
    finally:
        turn_context.reset(token)


def origin_during(turn):
    return inside_turn(turn, lambda: sched._turn_origin(VAULT))


def schedule_from_partner(**request):
    payload = {'op': 'create', **request}
    return inside_turn(partner_turn, lambda: asyncio.run(sched._do_create(VAULT, payload)))


def loop_text(slug):
    return (Path(VAULT) / 'Naota' / 'loops' / f'{slug}.md').read_text(encoding='utf-8')


# ---- 1. naota_schedule reads the asking chat and assistant off the host turn --------------
partner_turn = turn_context.make(
    'dashboard', chat_id='s-partner', la_chu=True, session_id='s-partner'
)
# run_turn sets this, the way a chatbot turn gets its bot_id.
partner_turn['assistant'] = ASSISTANT
check(
    'bind/current keeps the assistant key the host set',
    inside_turn(partner_turn, lambda: (turn_context.current() or {}).get('assistant')) == ASSISTANT,
)
check(
    'partner turn resolves to web:<session> plus its assistant',
    origin_during(partner_turn) == (PARTNER_CHAT, ASSISTANT),
)
core_turn = turn_context.make('dashboard', session_id='s-core', la_chu=True)
check(
    'plain dashboard chat resolves to itself, no assistant',
    origin_during(core_turn) == ('web:s-core', ''),
)
kanban_turn = turn_context.make('kanban', chat_id='web:s-x', job='kanban:1')
check('a Kanban worker turn is never mapped onto some chat', origin_during(kanban_turn) == ('', ''))
running = luot_dang_chay.bat_dau('web:s-only', VAULT)
try:
    check(
        'with no turn bound, the one chat running in the brain is used',
        sched._turn_origin(VAULT) == ('web:s-only', ''),
    )
finally:
    luot_dang_chay.ket_thuc(running)

reply = schedule_from_partner(
    name='Đăng bài mỗi 2 tiếng', prompt='Đăng một bài video lên trang.', schedule='120m'
)
loop_path = Path(VAULT) / 'Naota' / 'loops' / 'dang-bai-moi-2-tieng.md'
loop_body = loop_path.read_text(encoding='utf-8') if loop_path.is_file() else ''
check(
    'a loop made in a partner chat reports to that chat', 'owner_chat: "web:s-partner"' in loop_body
)
check('a loop made in a partner chat records its assistant', 'agent: "dang-bai"' in loop_body)
check(
    'the reply tells where results go and who runs the job',
    PARTNER_CHAT in reply and ASSISTANT in reply,
)

explicit_reply = schedule_from_partner(
    name='Báo về Telegram', prompt='x', schedule='60m', chat_id='12345'
)
telegram_loop = loop_text('bao-ve-telegram')
check(
    'a chat_id given by the model wins',
    'owner_chat: "12345"' in telegram_loop and 'agent: "dang-bai"' in telegram_loop,
)
check(
    "the 'picked the chat for you' line is absent when the model chose",
    'khung chat đang hỏi' not in explicit_reply,
)

posted_reminders = []


async def capture_reminder(payload, brain_name=''):
    posted_reminders.append(payload)
    return 'Đã đặt lịch lặp 7:00 mỗi ngày (id r_1).'


original_post = sched._post_reminder
sched._post_reminder = capture_reminder
try:
    schedule_from_partner(name='Đăng poster', prompt='Đăng poster.', schedule='0 7 * * *')
finally:
    sched._post_reminder = original_post
first_payload = posted_reminders[0] if posted_reminders else {}
check(
    'a reminder from a partner chat sends both chat and assistant',
    posted_reminders
    and first_payload.get('chat_id') == PARTNER_CHAT
    and first_payload.get('agent') == ASSISTANT,
)

# ---- 2. the reminder store remembers the assistant and runs as it ------------------------
BRAIN = tempfile.mkdtemp(prefix='naota-partner-brain-')
prompted_agents = []
finished_runs = []


def assistant_prompt(brain, slug):
    if slug != ASSISTANT:
        raise FileNotFoundError(slug)
    prompted_agents.append(slug)
    return 'SYS-AGENT dang-bai'


def finish_run(brain, slug, task, output):
    finished_runs.append((slug, task))
    kept = [line for line in output.splitlines() if not line.startswith('NAOTA_LESSON:')]
    return '\n'.join(kept)


async def deliver(chat_id, text, **options):
    return True, ''


reminder_feature = reminders.RemindersFeature(
    reminders.RemindersDeps(
        brain_root=lambda _brain: BRAIN,
        atomic_write_text=write_text_file,
        send_telegram=deliver,
        build_system_prompt=lambda _brain: 'SYS-NAOTA',
        aux_model=lambda: None,
        safe_tools=[],
        readonly_tools=[],
        scheduler_brains=lambda: [BRAIN],
        build_agent_prompt=assistant_prompt,
        finish_agent_run=finish_run,
    )
)
DAILY = {'cron': '0 7 * * *', 'mode': 'task', 'allow_no_channel': True}
reminder = reminder_feature._create(
    BRAIN, 'Đăng poster', chat_id=PARTNER_CHAT, agent=ASSISTANT, **DAILY
)
check('the reminder keeps its assistant', reminder.get('agent') == ASSISTANT)
check(
    'its view carries the assistant (the Tasks page groups by it)',
    reminder_feature._view(reminder).get('agent') == ASSISTANT,
)
path_like = reminder_feature._create(BRAIN, 'x', agent='../etc/passwd', **DAILY)
check('a path never gets stored as the assistant', 'agent' not in path_like)
check(
    'agent_slug lets only a plain slug through',
    reminders.agent_slug('viet-email') == 'viet-email'
    and reminders.agent_slug('a/b') == ''
    and reminders.agent_slug('..') == '',
)

engine_prompts = []


class RecordingEngine:
    max_wall_s = 0
    model = None

    def __init__(self, system_prompt='', **options):
        engine_prompts.append(system_prompt)

    def is_available(self):
        return True

    async def query(self, prompt):
        yield {'type': 'final', 'content': 'Đã đăng poster.\nNAOTA_LESSON: luôn kèm hashtag'}


def run_reminder_task(prompt, **extra):
    return asyncio.run(reminder_feature._run_task(BRAIN, prompt, 'full', **extra))


original_engine = reminders.claude_engine
reminders.claude_engine = RecordingEngine
try:
    result, _error = run_reminder_task('Đăng poster.', agent=ASSISTANT)
    check(
        "it runs with the assistant prompt, not Naota's", engine_prompts[-1] == 'SYS-AGENT dang-bai'
    )
    check(
        'lesson lines are removed from the posted result',
        result == 'Đã đăng poster.' and finished_runs,
    )
    result_gone, _ = run_reminder_task('Đăng poster.', agent='da-xoa')
    check(
        'a deleted assistant falls back to plain Naota and the job still runs',
        engine_prompts[-1] == 'SYS-NAOTA' and 'NAOTA_LESSON' in result_gone,
    )
    run_reminder_task('Nhắc gọi khách.')
    check('no assistant means plain Naota, unchanged', engine_prompts[-1] == 'SYS-NAOTA')
finally:
    reminders.claude_engine = original_engine

incident_calls = []
reminder_feature.deps.incident_hook = lambda *args, **fields: incident_calls.append(fields)


async def explode(*args, **options):
    return '', 'engine exploded'


reminder_feature._run_task = explode
asyncio.run(reminder_feature._fire(BRAIN, dict(reminder)))
check(
    'a failing reminder gives the incident desk its chat',
    incident_calls and incident_calls[-1].get('chat') == PARTNER_CHAT,
)

# ---- 3. loops keep the assistant and use it -----------------------------------------------
LOOP_BRAIN = tempfile.mkdtemp(prefix='naota-partner-loops-')
loop_system_prompts = []


class LoopEngine:
    max_wall_s = 0

    def is_available(self):
        return True

    async def query(self, prompt):
        yield {'type': 'final', 'content': 'Đã đăng 1 video.\nNAOTA_LESSON: giờ vàng là 20h'}


loop_feature = self_improve.LoopFeature(
    self_improve.LoopDeps(
        build_system_prompt=lambda brain: 'SYS-NAOTA',
        brain_root=lambda brain: LOOP_BRAIN,
        aux_model=lambda: None,
        atomic_write_text=write_text_file,
        project_root=Path('.'),
        state_dir=Path(os.environ['NAOTA_STATE_DIR']),
        safe_tools=['Read'],
        readonly_tools=['Read'],
        build_agent_prompt=assistant_prompt,
        finish_agent_run=finish_run,
    )
)


def make_loop_engine(loop, cwd, system_prompt, **options):
    loop_system_prompts.append(system_prompt)
    return LoopEngine()


loop_feature._make_cli = make_loop_engine
loops_dir = Path(LOOP_BRAIN) / 'Naota' / 'loops'
loops_dir.mkdir(parents=True, exist_ok=True)
LOOP_HEAD = '---\nname: {name}\ngoal: custom\nmode: suggest\nenabled: false\nagent: {agent}\n'
(loops_dir / 'video.md').write_text(
    LOOP_HEAD.format(name='Video', agent=ASSISTANT)
    + 'owner_chat: web:s-partner\n---\nĐăng một video.\n',
    encoding='utf-8',
)
(loops_dir / 'la.md').write_text(
    LOOP_HEAD.format(name='La', agent='../x') + '---\nx\n', encoding='utf-8'
)
video_loop = loop_feature.get_loop('brain', 'video')
check('the assistant in a loop file is read', video_loop and video_loop.get('agent') == ASSISTANT)
check(
    'a path in a loop file is not taken as an assistant',
    (loop_feature.get_loop('brain', 'la') or {}).get('agent') == '',
)
loop_feature.toggle('brain', 'video')
check(
    'toggling the loop leaves the assistant in place',
    'agent: dang-bai' in (loops_dir / 'video.md').read_text(encoding='utf-8'),
)
cycle = asyncio.run(loop_feature.run_cycle('brain', 'video', 'manual'))
check(
    'a loop round runs with the assistant prompt',
    loop_system_prompts and loop_system_prompts[-1] == 'SYS-AGENT dang-bai',
)
check(
    'the lesson line is removed from the loop round',
    'NAOTA_LESSON' not in str(cycle.get('summary') or ''),
)

# ---- 4. the incident desk writes to the chat the job came from ---------------------------
desk_posts = []


async def post_to_chat(brain, text, chat=''):
    desk_posts.append((brain, chat, text))


async def post_without_chat(brain, text):
    desk_posts.append((brain, '<old>', text))


def new_desk(post):
    folder = Path(tempfile.mkdtemp(prefix='naota-inc-'))
    return idk.IncidentDesk(idk.IncidentDeps(state_dir=lambda: folder, post=post, ask=None))


async def file_report(target_desk, ref, **fields):
    target_desk.report('reminder', ref, brain='b', **fields)
    await target_desk.wait_idle()


desk = new_desk(post_to_chat)
asyncio.run(
    file_report(desk, 'r_1', title='Đăng poster', error='api key invalid', chat=PARTNER_CHAT)
)
check('the incident notice lands in the job chat', desk_posts and desk_posts[-1][1] == PARTNER_CHAT)
asyncio.run(file_report(desk, 'r_2', title='Nhắc', error='api key invalid'))
check('without a chat the chat is empty (the host sends it to Naota Core)', desk_posts[-1][1] == '')
check(
    'the incident list remembers the chat',
    any(item.get('ref') == 'r_1' and item.get('chat') == PARTNER_CHAT for item in desk.list('b')),
)
legacy_desk = new_desk(post_without_chat)
asyncio.run(file_report(legacy_desk, 'r_3', title='x', error='api key invalid', chat=PARTNER_CHAT))
check(
    'a post function with no chat argument still receives the notice', desk_posts[-1][1] == '<old>'
)

# ---- 5. host wiring, checked in the source (importing main is slow and pulls in everything) ----
main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
check('the agent chat prompt states its web:<id>', 'This chat is `web:{conv_sid}`' in main_source)
check(
    'a dashboard turn is stamped with the session assistant',
    'identity["assistant"] = _session_assistant(conv_sid, brain, store.get_session)' in main_source,
)
check(
    'incident posts are routed to the job chat',
    'await _notify_owner(chat, text, source="incident", kind="report"' in main_source,
)
check(
    'both reminders and loops receive the assistant prompt builder',
    main_source.count('build_agent_prompt=_background_agent_prompt') == 2,
)
tasks_source = (SERVER / 'tasks.py').read_text(encoding='utf-8')
check(
    'a blocked Kanban job passes its chat to the desk',
    "chat=str(task.get('chat_id') or '')" in tasks_source,
)
tasks_js = (ROOT / 'dashboard' / 'tasks.js').read_text(encoding='utf-8')
check(
    'the Tasks page groups reminders and loops under their assistant',
    'if (agent && known[agent]) return agent;' in tasks_js
    and "whoOf(`l:${loop.slug}`, '', loop.agent)" in tasks_js,
)

if failures:
    print(f'\n{len(failures)} FAILED')
    sys.exit(1)
print('\nall passed')
