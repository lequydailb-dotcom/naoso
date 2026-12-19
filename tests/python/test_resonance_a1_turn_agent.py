"""Resonance A1: the host, not the model's words, puts the session's agent into the turn context
(`turn_context`).

    python tests/run.py resonance_a1_turn_agent -v

Three layers, no model calls:
1. `turn_context.make` now carries `session_id`, `message_id` and `agent`; what callers read back
   is a copy one level deep.
2. `main._resonance_turn_agent` resolves from the stored session row and the registry: a plain
   chat, an unregistered agent, a session from another brain and a workflow session all give
   None; a vanished agent file moves the registry entry to `missing`; with no store yet, reading
   does not create one.
3. The REAL body of `run_turn` (pulled out of main.py) on a real session store, with a fake
   `_do_turn` reading `turn_context.current()` the way a tool would. Two agents' turns running
   side by side each see only their own agent.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import ast
import asyncio
import os
import sys
import tempfile
import time
import types
import uuid
from pathlib import Path

_STATE = tempfile.mkdtemp(prefix='naota-resonance-a1t-')
os.environ['NAOTA_STATE_DIR'] = _STATE

import main  # noqa: E402
import luot_dang_chay  # noqa: E402
import localefmt  # noqa: E402
import nghe_sua  # noqa: E402
import resonance_store as RS  # noqa: E402
import sessions  # noqa: E402
import steer_inbox  # noqa: E402
import turn_context  # noqa: E402

failed = []


def check(label, passed, info=None):
    tail = f'  ({info})' if not passed and info is not None else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


# ---- 1. turn_context -------------------------------------------------------------------------

ctx = turn_context.make('dashboard', chat_id='s1', la_chu=True)
check(
    'make: the new keys default to empty',
    ctx['session_id'] == '' and ctx['message_id'] == 0 and ctx['agent'] is None,
)
check(
    'make: the existing keys are unchanged',
    ctx['kenh'] == 'dashboard' and ctx['la_chu'] is True and ctx['chat_id'] == 's1',
)
ctx = turn_context.make(
    'dashboard',
    session_id=' s1 ',
    message_id='7',
    agent={'key': 'ag_x', 'slug': 'viet-bai', 'config_version': 3, 'la': 'rác'},
)
check(
    'make: session, message id and agent are normalised (unknown keys dropped)',
    ctx['session_id'] == 's1'
    and ctx['message_id'] == 7
    and ctx['agent'] == {'key': 'ag_x', 'slug': 'viet-bai', 'config_version': 3},
    ctx,
)
check(
    'make: an agent without a key becomes None',
    turn_context.make('x', agent={'slug': 'a'})['agent'] is None,
)
check(
    'make: a malformed message id becomes 0',
    turn_context.make('x', message_id='abc')['message_id'] == 0,
)
binding = turn_context.bind(ctx)
snapshot = turn_context.current()
snapshot['agent']['key'] = 'ag_gia'
check(
    'current(): editing the agent in a read copy leaves the turn alone',
    turn_context.current()['agent']['key'] == 'ag_x',
)
turn_key = turn_context.issue_key()
resolved = turn_context.resolve_key(turn_key)
resolved['agent']['config_version'] = 99
check(
    'resolve_key(): a deep copy, the key table entry cannot be edited',
    turn_context.resolve_key(turn_key)['agent']['config_version'] == 3,
)
turn_context.reset(binding)
check(
    'after the turn the key is dead',
    turn_context.resolve_key(turn_key) is None and turn_context.current() is None,
)

# ---- 2. _resonance_turn_agent ----------------------------------------------------------------

BRAIN = str(Path(tempfile.mkdtemp(prefix='brain-a1t-')).resolve())
OTHER = str(Path(tempfile.mkdtemp(prefix='brain-a1t-b-')).resolve())
agents_dir = Path(BRAIN) / 'agents'
agents_dir.mkdir()
for slug in ('viet-bai', 'kiem-tra', 'chua-dk'):
    (agents_dir / f'{slug}.md').write_text(
        f'---\nname: {slug}\n---\nAgent {slug}\n', encoding='utf-8'
    )
DB = Path(_STATE) / 'resonance.sqlite3'


def row(channel, brain=BRAIN):
    # Every case uses its own session id, because the first resolution pins a session to an
    # agent key (review, P1-1).
    return lambda sid: {'id': sid, 'channel': channel, 'brain': brain, 'created_at': time.time()}


def resolve(session_id, channel, brain=BRAIN, turn_brain=BRAIN):
    return main._resonance_turn_agent(session_id, turn_brain, row(channel, brain=brain))


check('no store yet: agent is None', resolve('s1', 'agent:viet-bai') is None)
check('no store yet: reading does not create resonance.sqlite3', not DB.exists())

OWNER = RS.Principal('owner', 'owner', main._brain_key(BRAIN))
registry = main._resonance_store()
writer = registry.agent_set_enabled(OWNER, 'viet-bai', True)
checker = registry.agent_set_enabled(OWNER, 'kiem-tra', True)

found = resolve('s2', 'agent:viet-bai')
picked = {field: (found or {}).get(field) for field in ('key', 'slug', 'config_version')}
check(
    'a registered agent session: right key, slug and version',
    picked
    == {'key': writer['agent_key'], 'slug': 'viet-bai', 'config_version': writer['config_version']},
    found,
)
# A4: an assistant turn also carries a snapshot of the authority sequence (taken before the
# engine starts) and the main brain's provider.
check(
    'A4: the authority sequence snapshot is a non-negative int',
    isinstance((found or {}).get('authority_seq'), int) and found['authority_seq'] >= 0,
    found,
)
check('a plain chat: None', resolve('s3', 'web') is None)
check(
    'a session with no stored row: None',
    main._resonance_turn_agent('s4', BRAIN, lambda sid: None) is None,
)
check('a workflow session with the same slug: None', resolve('s5', 'workflow:viet-bai') is None)
check('an agent file that was never registered: None', resolve('s6', 'agent:chua-dk') is None)
check(
    'a session stored under another brain: None',
    resolve('s7', 'agent:viet-bai', brain=OTHER) is None,
)
check(
    'a turn in a different brain from its session: None',
    resolve('s8', 'agent:viet-bai', turn_brain=OTHER) is None,
)


def broken_session_reader(sid):
    raise RuntimeError('kho phiên hỏng')


check(
    'the session reader throws: None, and the turn is not broken',
    main._resonance_turn_agent('s9', BRAIN, broken_session_reader) is None,
)
registry.agent_set_enabled(OWNER, 'viet-bai', False)
switched_off = resolve('s10', 'agent:viet-bai')
check(
    'a switched-off agent still has an identity (the tool gate explains why), with a new version',
    switched_off is not None and switched_off['config_version'] == writer['config_version'] + 1,
    switched_off,
)
registry.agent_set_enabled(OWNER, 'viet-bai', True)
checker_file = agents_dir / 'kiem-tra.md'
checker_file.unlink()
check('agent file gone: None', resolve('s11', 'agent:kiem-tra') is None)
check(
    'agent file gone: the registry marks it missing',
    registry.agent(main._brain_key(BRAIN), 'kiem-tra')['status'] == 'missing',
)
checker_file.write_text('---\nname: kiem-tra\n---\nkhác\n', encoding='utf-8')
check(
    'the file comes back: still None until the project owner confirms',
    resolve('s12', 'agent:kiem-tra') is None,
)
registry.agent_confirm(OWNER, checker['agent_key'], True)
reconfirmed = resolve('s13', 'agent:kiem-tra')
check(
    'confirmed as the same assistant: the key is kept',
    reconfirmed is not None and reconfirmed['key'] == checker['agent_key'],
    reconfirmed,
)

# ---- 3. the real body of run_turn ------------------------------------------------------------

session_store = sessions.SessionStore(str(Path(_STATE) / 'sessions.db'))


def new_session(channel=None):
    extra = {'channel': channel} if channel else {}
    return session_store.create_session(brain=BRAIN, engine='test', model='test', **extra)


WRITER_TEXT = 'Viết giúp anh bài giới thiệu'
CHECKER_TEXT = 'Kiểm giúp anh bài này'
PLAIN_TEXT = 'Mấy giờ rồi em?'
SID_A = new_session('agent:viet-bai')
SID_B = new_session('agent:kiem-tra')
SID_N = new_session()
MID_A = session_store.append_message(SID_A, 'user', WRITER_TEXT)
MID_B = session_store.append_message(SID_B, 'user', CHECKER_TEXT)
MID_N = session_store.append_message(SID_N, 'user', PLAIN_TEXT)

reads_by_session = {}


async def _noop(*args, **kwargs):
    pass


async def fake_do_turn(conv_sid, message, *args, user_mid=0, **kwargs):
    # Behave like a tool called mid-turn: read the context a few times, yielding to the other
    # turns in between.
    reads = []
    for _ in range(3):
        reads.append(turn_context.current())
        await asyncio.sleep(0.01)
    reads_by_session[conv_sid] = reads
    return 'xong'


def ignore(*args):
    return None


# Globals that the extracted run_turn body looks up by name.
run_turn_globals = {
    'asyncio': asyncio,
    'sys': sys,
    'time': time,
    'uuid': uuid,
    'nghe_sua': nghe_sua,
    'localefmt': localefmt,
    'turn_context': turn_context,
    'store': session_store,
    'send_raw': _noop,
    '_persist_turn': _noop,
    '_CHAT_RUNTIME': types.SimpleNamespace(finish_job=ignore),
    'context_runtime': types.SimpleNamespace(
        bind_trace=ignore, reset_trace=ignore, event_fields=lambda *args: {}
    ),
    '_CONTEXT_RUNTIME': types.SimpleNamespace(finish=ignore, note_error=ignore),
    'luot_dang_chay': luot_dang_chay,
    'WEB_CHAT_PREFIX': 'web:',
    '_brain_root': main._brain_root,
    '_do_turn': fake_do_turn,
    '_resonance_after_turn': ignore,
    '_record_quality_shadow': ignore,
    '_resonance_turn_agent': main._resonance_turn_agent,
    '_session_assistant': main._session_assistant,
    'tien_trinh_nen': types.SimpleNamespace(bo_tag=ignore),
    'steer_inbox': steer_inbox,
    '_engine_outcome_reset': ignore,
    '_engine_outcome_exception': ignore,
    '_engine_outcome_turn': ignore,
    '_engine_outcome_pop': lambda *args: {},
}
main_tree = ast.parse((SERVER / 'main.py').read_text(encoding='utf-8'))
run_turn_node = next(
    node
    for node in ast.walk(main_tree)
    if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_turn'
)
exec(
    compile(ast.Module(body=[run_turn_node], type_ignores=[]), 'main-run_turn', 'exec'),
    run_turn_globals,
)
run_turn = run_turn_globals['run_turn']


async def three_turns_at_once():
    await asyncio.gather(
        run_turn(SID_A, WRITER_TEXT, BRAIN, 'ta', None, user_mid=MID_A),
        run_turn(SID_B, CHECKER_TEXT, BRAIN, 'tb', None, user_mid=MID_B),
        run_turn(SID_N, PLAIN_TEXT, BRAIN, 'tn', None, user_mid=MID_N),
    )


asyncio.run(three_turns_at_once())
writer_reads = reads_by_session.get(SID_A) or [None]
checker_reads = reads_by_session.get(SID_B) or [None]
plain_reads = reads_by_session.get(SID_N) or [None]
check(
    'agent A turn: every read shows agent A with its session and message id',
    all(
        read
        and read['agent']
        and read['agent']['key'] == writer['agent_key']
        and read['session_id'] == SID_A
        and read['message_id'] == MID_A
        for read in writer_reads
    ),
    writer_reads[0],
)
check(
    'agent B turn running alongside: sees only agent B',
    all(
        read
        and read['agent']
        and read['agent']['key'] == checker['agent_key']
        and read['message_id'] == MID_B
        for read in checker_reads
    ),
    checker_reads[0],
)
check(
    'plain chat turn running alongside: no agent, but session and message id are there',
    all(
        read
        and read['agent'] is None
        and read['session_id'] == SID_N
        and read['message_id'] == MID_N
        for read in plain_reads
    ),
    plain_reads[0],
)
check(
    'dashboard turns still belong to the project owner',
    all(
        read and read['la_chu'] and read['kenh'] == 'dashboard'
        for read in writer_reads + plain_reads
    ),
)
check('after the turns no context is left behind', turn_context.current() is None)


# ---- lifecycle on a STORED session: delete, recreate, restart, manual rename (review, P1-1) --


def turn_agent(sid, mid):
    """Run one turn through run_turn and return the agent its first read saw."""
    reads_by_session.pop(sid, None)
    asyncio.run(run_turn(sid, 'tin', BRAIN, 'tx', None, user_mid=mid))
    return (reads_by_session.get(sid) or [None])[0]['agent']


writer_file = agents_dir / 'viet-bai.md'
renamed_file = writer_file.with_name('viet-bai-moi.md')
registry.agent_retire(OWNER, 'viet-bai')  # deleted through the host
writer_file.unlink()
time.sleep(0.01)
writer_file.write_text('---\nname: viet-bai\n---\nTrợ lý khác, cùng tên file\n', encoding='utf-8')
reborn = registry.agent_set_enabled(OWNER, 'viet-bai', True)
check('recreated with the same slug: a new key', reborn['agent_key'] != writer['agent_key'])
check(
    "A's old session (stored, with turns) does NOT pick up the new key via run_turn",
    turn_agent(SID_A, MID_A) is None,
)
SID_A2 = new_session('agent:viet-bai')
MID_A2 = session_store.append_message(SID_A2, 'user', 'Chào trợ lý mới')
seen_agent = turn_agent(SID_A2, MID_A2)
check(
    "the new assistant's new session gets the new key",
    seen_agent and seen_agent['key'] == reborn['agent_key'],
    seen_agent,
)
main._RESONANCE_STORE = None  # same as a restart: the store is reopened from disk
check('after restart the old session still lacks the new key', turn_agent(SID_A, MID_A) is None)
seen_agent = turn_agent(SID_A2, MID_A2)
check(
    'after restart the new session still has the new key',
    seen_agent and seen_agent['key'] == reborn['agent_key'],
    seen_agent,
)
writer_file.rename(renamed_file)  # renamed by hand
check('renamed by hand: the session loses its identity', turn_agent(SID_A2, MID_A2) is None)
check(
    'renamed by hand: the key goes missing',
    main._resonance_store().agent_by_key(main._brain_key(BRAIN), reborn['agent_key'])['status']
    == 'missing',
)
renamed_file.rename(writer_file)
check('renamed back: rights are not taken back automatically', turn_agent(SID_A2, MID_A2) is None)
main._resonance_store().agent_confirm(OWNER, reborn['agent_key'], True)
seen_agent = turn_agent(SID_A2, MID_A2)
check(
    'the owner confirms the assistant: the session has its identity again',
    seen_agent and seen_agent['key'] == reborn['agent_key'],
    seen_agent,
)

if failed:
    print(f'\n{len(failed)} FAIL:', failed)
    sys.exit(1)
print('\nOK')
