"""When a Claude chat turn begins a new thread, the process prepared in advance for it serves it.

The measurement: 38% of Claude turns ran cold because Naota had just rotated a long thread, and a
turn with no session never even checked the warm pool. Here the real `claude_warm._query` runs on
top of a fake `claude` client:

  - a chat's first turn is cold and reports it had no thread ("new_thread");
  - the following turn resumes on the process that was kept (warm);
  - `prepare_new_thread` closes that process and opens one for a fresh thread, never two at once;
  - the rotated turn (no session) runs warm and picks up its new session id, even with a system
    prompt that differs from the previous turn's (true for 70% of rotated turns in real history),
    as with every warm turn;
  - a rotated turn whose context travels in the system prompt (a prompt that is not plain text)
    does NOT use it, and the event names the part that changed.

Run:
    python tests/run.py warm_new_thread_turn
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-warm-turn-')
os.environ['NAOTA_WARM_BUDGET_MB'] = '400'  # enough RAM budget for exactly ONE Claude process

import claude_warm  # noqa: E402
import warm_pool  # noqa: E402
from claude_cli import claude_engine  # noqa: E402

fails = []
CHAT_ID = 'conv-1'


def check(name, cond, detail=None):
    note = '' if cond or detail is None else f'  -> {detail!r}'
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        fails.append(name)


engine = claude_engine(system_prompt='rules v1', cwd=tempfile.mkdtemp(), tag='chat:abc:1')
if type(engine).__name__ != 'ClaudeSDK':
    print('skip: claude-agent-sdk not installed')
    raise SystemExit(0)

from claude_agent_sdk import ResultMessage  # noqa: E402

process_log = []  # open/close events of the fake processes, in the order they happened
session_ids = iter(f'S{n}' for n in range(1, 50))


def opened_count():
    return len([entry for entry in process_log if entry.startswith('open')])


class FakeClient:
    def __init__(self, options):
        self.name = f'p{opened_count() + 1}'
        self.resume = getattr(options, 'resume', None)
        self.session = self.resume or None
        self.open = True

    async def query(self, prompt):
        if not self.open:
            raise RuntimeError('closed')

    async def receive_response(self):
        if self.session is None:
            # Started without --resume, the process opens a thread on its first turn.
            self.session = next(session_ids)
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
        process_log.append('close ' + self.name)

    async def interrupt(self):
        pass


async def open_fake_process(options, handle):
    client = FakeClient(options)
    process_log.append(f'open {client.name} resume={client.resume or "-"}')
    handle.client = client
    return handle


claude_warm._open = open_fake_process


def warm_event(events):
    return next(event for event in events if event['type'] == 'warm')


async def turn(prompt='hi'):
    events = [ev async for ev in claude_warm._query(engine, prompt, CHAT_ID, allow_warm=True)]
    return warm_event(events), events


async def rotate_thread():
    """What main does before a rotated turn: ask for the new thread's process and let it open."""
    asked = await claude_warm.prepare_new_thread(CHAT_ID)
    await asyncio.sleep(0.05)
    return asked


async def first_two_turns():
    warm, events = await turn()
    check(
        'turn 1 (new chat) is cold and says it had no thread',
        warm == {'type': 'warm', 'warm': False, 'cold': 'new_thread'},
        warm,
    )
    check('turn 1 learned its session', engine.session_id == 'S1', engine.session_id)
    check(
        'turn 1 answered',
        any(event['type'] == 'final' for event in events),
        [event['type'] for event in events],
    )

    warm, _ = await turn()
    check('turn 2 resumes on the kept process', warm == {'type': 'warm', 'warm': True}, warm)
    check('still one process', process_log == ['open p1 resume=-'], process_log)


async def rotated_turn_is_warm():
    check("the next turn will rotate: the new thread's process is asked for", await rotate_thread())
    check(
        'the old process closed BEFORE the new one opened, and the new one resumes nothing',
        process_log == ['open p1 resume=-', 'close p1', 'open p2 resume=-'],
        process_log,
    )
    pool_status = warm_pool.POOL.status()
    check('one slot, same RAM', pool_status['used_mb'] == 300, pool_status)

    engine.session_id = None  # main clears the session when it rotates the thread
    warm, _ = await turn()
    check(
        'the rotated turn is served warm, and says a process was opened ahead for it',
        warm == {'type': 'warm', 'warm': True, 'opened_ahead': True},
        warm,
    )
    check('no third process was started for it', opened_count() == 2, process_log)
    check('the rotated turn learned the NEW session', engine.session_id == 'S2', engine.session_id)

    warm, _ = await turn()
    check(
        'the turn after resumes the new thread on the same process',
        warm['warm'] is True and opened_count() == 2,
        (warm, process_log),
    )


async def rotated_turn_variants():
    # A different system prompt on the rotated turn is still fine, as on any warm turn.
    await rotate_thread()
    engine.session_id = None
    engine.system_prompt = 'rules v2'
    warm, _ = await turn()
    check(
        'another system prompt on the rotated turn: still served by the process opened ahead',
        warm.get('warm') is True and warm.get('opened_ahead') is True,
        warm,
    )

    # A non-text prompt carries its context in the system prompt, so it needs a process of its own.
    await rotate_thread()
    engine.session_id = None
    opened_before = opened_count()
    warm, _ = await turn([{'type': 'text', 'text': 'hi'}])
    check(
        'a prompt that is not plain text: the process opened ahead is not used, and the event'
        ' says which part',
        warm.get('warm') is False
        and warm.get('cold') == 'config_changed'
        and warm.get('cold_parts') == ['new_thread_prompt'],
        warm,
    )
    check('that turn ran on a process of its own', opened_count() == opened_before + 1, process_log)

    # If the forecast was wrong and the next turn resumes anyway, the price is one cold start.
    await rotate_thread()
    warm, _ = await turn()
    check(
        'a wrong forecast: the resumed turn runs cold and says the process was opened for a new'
        ' thread',
        warm.get('warm') is False
        and warm.get('cold') == 'config_changed'
        and 'resume' in warm.get('cold_parts', []),
        warm,
    )


async def refused_message_reruns_cold():
    held = warm_pool.POOL.peek(CHAT_ID)
    held.handle.client.open = False
    try:
        await turn()
        check('a refused message raises for the cold rerun', False)
    except claude_warm._WarmStartFailed:
        events = [ev async for ev in claude_warm._query(engine, 'hi', CHAT_ID, allow_warm=False)]
        warm = warm_event(events)
        check(
            'the cold rerun says the warm start failed',
            warm.get('cold') == 'warm_start_failed',
            warm,
        )
    await warm_pool.POOL.close_all()


async def main():
    await first_two_turns()
    await rotated_turn_is_warm()
    await rotated_turn_variants()
    await refused_message_reruns_cold()


asyncio.run(main())

# An engine that is never eligible for a warm process explains why, before anything else.
engine.tag = 'loop:x'


async def ineligible_first_events():
    async def no_output(cli, prompt):
        return
        yield

    claude_warm.cold_query = no_output
    return [event async for event in claude_warm.query(engine, 'hi', 'conv-2')]


first_events = asyncio.run(ineligible_first_events())
check(
    'background work is told apart from a pool miss',
    first_events[:1] == [{'type': 'warm', 'warm': False, 'cold': 'not_owner_chat'}],
    first_events,
)

print()
print('FAIL' if fails else 'PASS', f'({len(fails)} failed)')
raise SystemExit(1 if fails else 0)
