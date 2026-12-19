"""A Claude chat turn that starts a new thread is served by the process opened ahead for it.

Measured: 38% of Claude turns started cold because Naota had just rotated a long thread, and a
turn without a session never looked at the warm pool at all. This file runs the real
`claude_warm._query` over a stub `claude` client and checks that:

  - the first turn of a chat is cold and reports that it had no thread ("new_thread");
  - the next turn resumes on the process that was kept, so it is warm;
  - `prepare_new_thread` closes that process before opening one for a fresh thread, never two;
  - the rotated turn (no session) is warm and learns its new session id, even when its system
    prompt differs from the previous turn's (70% of rotated turns in real history), like any
    warm turn;
  - a rotated turn whose context rides in the system prompt (a prompt that is not plain text)
    does NOT use it, and the event names the part that changed.

Run:
    python tests/run.py warm_new_thread_turn
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-warm-turn-')
os.environ['NAOTA_WARM_BUDGET_MB'] = '400'  # RAM budget for exactly ONE Claude process

import claude_warm  # noqa: E402
import warm_pool  # noqa: E402
from claude_cli import claude_engine  # noqa: E402

fails = []
CHAT = 'conv-1'
COLD_NEW_THREAD = {'type': 'warm', 'warm': False, 'cold': 'new_thread'}
WARM = {'type': 'warm', 'warm': True}
WARM_OPENED_AHEAD = {'type': 'warm', 'warm': True, 'opened_ahead': True}


def check(name, cond, detail=None):
    shown = '' if cond or detail is None else f'  -> {detail!r}'
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        fails.append(name)


engine = claude_engine(system_prompt='rules v1', cwd=tempfile.mkdtemp(), tag='chat:abc:1')
if type(engine).__name__ != 'ClaudeSDK':
    print('skip: claude-agent-sdk not installed')
    raise SystemExit(0)

from claude_agent_sdk import ResultMessage  # noqa: E402

lifecycle = []  # "open ..." and "close ..." lines of the stub processes, oldest first
new_session_ids = iter(f'S{n}' for n in range(1, 50))


def processes_opened():
    return sum(1 for line in lifecycle if line.startswith('open'))


class StubClaudeClient:
    def __init__(self, options):
        self.name = f'p{processes_opened() + 1}'
        self.resume = getattr(options, 'resume', None)
        self.session = self.resume or None
        self.open = True

    async def query(self, prompt):
        if not self.open:
            raise RuntimeError('closed')

    async def receive_response(self):
        if self.session is None:
            # A process started without --resume creates its thread on the first turn.
            self.session = next(new_session_ids)
        yield ResultMessage(
            subtype='success',
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id=self.session,
            result='ok',
        )

    async def disconnect(self):
        self.open = False
        lifecycle.append('close ' + self.name)

    async def interrupt(self):
        pass


async def open_stub(options, handle):
    client = StubClaudeClient(options)
    lifecycle.append(f'open {client.name} resume={client.resume or "-"}')
    handle.client = client
    return handle


claude_warm._open = open_stub


def warm_info(events):
    return next(event for event in events if event['type'] == 'warm')


async def chat_turn(prompt='hi'):
    events = [event async for event in claude_warm._query(engine, prompt, CHAT, allow_warm=True)]
    return warm_info(events), events


async def rotate():
    """Mirror main before a rotated turn: request the new thread's process and let it start."""
    requested = await claude_warm.prepare_new_thread(CHAT)
    await asyncio.sleep(0.05)
    return requested


def forget_session():
    engine.session_id = None  # main drops the session id when it rotates the thread


async def opening_turns():
    info, events = await chat_turn()
    check('turn 1 (new chat) is cold and says it had no thread', info == COLD_NEW_THREAD, info)
    check('turn 1 learned its session', engine.session_id == 'S1', engine.session_id)
    kinds = [event['type'] for event in events]
    check('turn 1 answered', 'final' in kinds, kinds)

    info, _ = await chat_turn()
    check('turn 2 resumes on the kept process', info == WARM, info)
    check('still one process', lifecycle == ['open p1 resume=-'], lifecycle)


async def rotation_served_warm():
    check("the next turn will rotate: the new thread's process is asked for", await rotate())
    check(
        'the old process closed BEFORE the new one opened, and the new one resumes nothing',
        lifecycle == ['open p1 resume=-', 'close p1', 'open p2 resume=-'],
        lifecycle,
    )
    status = warm_pool.POOL.status()
    check('one slot, same RAM', status['used_mb'] == 300, status)

    forget_session()
    info, _ = await chat_turn()
    check(
        'the rotated turn is served warm, and says a process was opened ahead for it',
        info == WARM_OPENED_AHEAD,
        info,
    )
    check('no third process was started for it', processes_opened() == 2, lifecycle)
    check('the rotated turn learned the NEW session', engine.session_id == 'S2', engine.session_id)

    info, _ = await chat_turn()
    check(
        'the turn after resumes the new thread on the same process',
        info['warm'] is True and processes_opened() == 2,
        (info, lifecycle),
    )


async def rotation_edge_cases():
    # Changing the system prompt on a rotated turn is fine, just as on any warm turn.
    await rotate()
    forget_session()
    engine.system_prompt = 'rules v2'
    info, _ = await chat_turn()
    check(
        'another system prompt on the rotated turn: still served by the process opened ahead',
        info.get('warm') is True and info.get('opened_ahead') is True,
        info,
    )

    # A structured prompt moves its context into the system prompt, so it needs its own process.
    await rotate()
    forget_session()
    count_before = processes_opened()
    info, _ = await chat_turn([{'type': 'text', 'text': 'hi'}])
    check(
        'a prompt that is not plain text: the process opened ahead is not used, and the event'
        ' says which part',
        info.get('warm') is False
        and info.get('cold') == 'config_changed'
        and info.get('cold_parts') == ['new_thread_prompt'],
        info,
    )
    check(
        'that turn ran on a process of its own', processes_opened() == count_before + 1, lifecycle
    )

    # When the guess is wrong and the turn resumes after all, it costs a single cold start.
    await rotate()
    info, _ = await chat_turn()
    check(
        'a wrong forecast: the resumed turn runs cold and says the process was opened for a new'
        ' thread',
        info.get('warm') is False
        and info.get('cold') == 'config_changed'
        and 'resume' in info.get('cold_parts', []),
        info,
    )


async def refused_send_goes_cold():
    slot = warm_pool.POOL.peek(CHAT)
    slot.handle.client.open = False
    try:
        await chat_turn()
        check('a refused message raises for the cold rerun', False)
    except claude_warm._WarmStartFailed:
        events = [event async for event in claude_warm._query(engine, 'hi', CHAT, allow_warm=False)]
        info = warm_info(events)
        check(
            'the cold rerun says the warm start failed',
            info.get('cold') == 'warm_start_failed',
            info,
        )
    await warm_pool.POOL.close_all()


async def scenario():
    await opening_turns()
    await rotation_served_warm()
    await rotation_edge_cases()
    await refused_send_goes_cold()


asyncio.run(scenario())

# An engine that can never get a warm process says why before anything else.
engine.tag = 'loop:x'


async def background_turn_events():
    async def silent_cold_query(cli, prompt):
        return
        yield

    claude_warm.cold_query = silent_cold_query
    return [event async for event in claude_warm.query(engine, 'hi', 'conv-2')]


leading = asyncio.run(background_turn_events())
check(
    'background work is told apart from a pool miss',
    leading[:1] == [{'type': 'warm', 'warm': False, 'cold': 'not_owner_chat'}],
    leading,
)

print()
print('FAIL' if fails else 'PASS', f'({len(fails)} failed)')
raise SystemExit(1 if fails else 0)
