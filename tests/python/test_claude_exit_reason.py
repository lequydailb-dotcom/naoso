"""When `claude` exits before answering, the chat names the reason it printed (customer report,
2026-11-12).

    python tests/run.py claude_exit_reason

If the process dies before a result, claude-agent-sdk raises
ProcessError("Command failed with exit code 1", stderr="Check stderr output for details"). That
second string is only a placeholder; the real stderr arrives through the engine's callback, yet
the chat used to show the placeholder. Nothing here needs the Claude CLI or a sign-in, because the
SDK client is faked. The four stderr lines used below were captured on Claude Code 2.1.322 with
SDK 0.2.172.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-exitreason-'))

import claude_agent_sdk  # noqa: E402
import claude_exit_reason  # noqa: E402
import claude_sdk_engine  # noqa: E402
import claude_warm  # noqa: E402
import localefmt  # noqa: E402
from claude_cli import claude_engine  # noqa: E402
from claude_sdk_engine import ClaudeSDK  # noqa: E402

failures = []
explain = claude_exit_reason.explain
rewrite = claude_exit_reason.rewrite
EM, EN = '\u2014', '\u2013'


def check(name, cond, more=None):
    print(('ok   ' if cond else 'FAIL ') + name + ('' if cond or more is None else f'  [{more}]'))
    if not cond:
        failures.append(name)


PLACEHOLDER = 'Error output: Check stderr output for details'
BARE_EXIT = (
    'SDK engine: ProcessError: Command failed with exit code 1 (exit code: 1)\n' + PLACEHOLDER
)
AS_ROOT = (
    '--dangerously-skip-permissions cannot be used with root/sudo privileges for security reasons'
)
BAD_MCP = ['Error: Invalid MCP configuration:', 'MCP config file not found: /x/mcp.json']
UNKNOWN_FLAG = "error: unknown option '--effort'"
OTHER_REASON = 'Error: Settings file not found: /tmp/x/{"fastMode": fal'


def explained(stderr_lines, error_text=BARE_EXIT):
    """explain() in Vietnamese, then in English: returns [vi, en]."""
    messages = []
    for lang in ('vi', 'en'):
        handle = localefmt.dat_ngon_ngu_yeu_cau(lang)
        try:
            messages.append(explain(error_text, stderr_lines))
        finally:
            localefmt.bo_ngon_ngu_yeu_cau(handle)
    return messages


# --- 1. explain(): which errors it takes on, and what it says
check(
    'an error that is not the bare exit code is left alone',
    explain('SDK engine: ValueError: abc', [AS_ROOT]) is None
    and explain('', ()) is None
    and explain(None, ()) is None,
)
ALREADY_EXPLAINED = (
    'SDK engine: ResultError: Claude Code returned an error result: Error: --resume requires a valid '
    'session ID (exit code: 1)'
)
check(
    'an exit code that already carries its reason (SDK 0.2.17x ResultError) is left alone',
    explain(ALREADY_EXPLAINED, ['x']) is None,
)

vi, en = explained([AS_ROOT])
check(
    'root: says Naota runs as root, first thing',
    vi.startswith('Claude Code từ chối chạy vì Naota đang chạy bằng tài khoản root')
    and 'runs as root' in en[:70],
)
check(
    'root: names both ways out',
    all(word in vi for word in ('IS_SANDBOX=1', 'tài khoản thường'))
    and all(word in en for word in ('IS_SANDBOX=1', 'regular user')),
)
check('root: still quotes what claude printed', AS_ROOT in vi and AS_ROOT in en)

vi, en = explained(BAD_MCP)
check(
    'bad MCP config: points at the Connections page',
    'trang Kết nối' in vi and 'Connections page' in en,
)
check(
    'bad MCP config: quotes both lines, joined',
    'Error: Invalid MCP configuration: | MCP config file not found' in vi,
)

vi, en = explained([UNKNOWN_FLAG])
check(
    'unknown option: says to update Claude Code',
    'claude update' in vi and 'claude update' in en and UNKNOWN_FLAG in vi,
)

vi, en = explained([OTHER_REASON])
check(
    'any other reason: exit code plus the quoted line, braces intact',
    vi.startswith('Claude Code dừng với mã thoát 1 trước khi trả lời.')
    and OTHER_REASON in vi
    and en.startswith('Claude Code stopped with exit code 1 before answering.')
    and OTHER_REASON in en,
)

vi, en = explained([])
check(
    'nothing printed: says so and says where to look',
    'không in ra lý do' in vi and 'printed no reason' in en,
)
check(
    'the SDK placeholder never reaches the user',
    not any(
        marker in message
        for message in explained([]) + explained([AS_ROOT]) + explained(BAD_MCP)
        for marker in ('Check stderr', 'SDK engine')
    ),
)

KILLED = (
    'SDK engine: ProcessError: Command failed with exit code -9 (exit code: -9)\n' + PLACEHOLDER
)
vi = explained(['x'], KILLED)[0]
check('a signal exit keeps its own code', 'mã thoát -9' in vi)

noisy = [f'noise {i}' for i in range(10)] + ['  ', f'last {EM} line ' + 'y' * 400]
vi = explained(noisy)[0]
check(
    'only the last three lines are quoted, each cut',
    'noise 7' not in vi and 'noise 8 | noise 9 | last' in vi and len(vi) < 500,
)
DASH_CASES = {
    'root': [AS_ROOT],
    'mcp': BAD_MCP,
    'flag': [UNKNOWN_FLAG],
    'other': [f'a {EM} b {EN} c'],
    'none': [],
}
for label, lines in DASH_CASES.items():
    check(
        f"no long dash in the '{label}' message, quoted lines included",
        not any(EM in message or EN in message for message in explained(lines)),
    )

# --- 2. rewrite(): only the bare error event changes
error_event = {
    'type': 'error',
    'content': BARE_EXIT,
    'error_type': 'ProcessError',
    'status_code': None,
}
rewritten = rewrite(error_event, [AS_ROOT])
check(
    'the error event keeps its other fields',
    rewritten['error_type'] == 'ProcessError'
    and 'root' in rewritten['content']
    and error_event['content'] == BARE_EXIT,
)
passthrough = (
    {'type': 'text', 'content': BARE_EXIT},
    {'type': 'final', 'content': BARE_EXIT},
    {'type': 'error', 'content': 'other'},
    None,
    'x',
)
check(
    'text, final and tool events come back as they are',
    all(rewrite(item, [AS_ROOT]) is item for item in passthrough),
)
lost_thread = {'type': 'error', 'resume_failed': True, 'content': BARE_EXIT}
check(
    'a lost thread is left to the callers that prime a new one',
    rewrite(lost_thread, ['x']) is lost_thread,
)


# --- 3. the engine: every caller of ClaudeSDK.query gets the explanation
def client_that_fails_with(exc):
    class FailingClient:
        def __init__(self, options=None):
            pass

        async def connect(self):
            raise exc

        def receive_response(self):
            raise exc

        async def query(self, prompt):
            return None

        async def interrupt(self):
            return None

        async def disconnect(self):
            return None

    return FailingClient


def printing_to_stderr(engine, lines):
    """Make the engine 'print' these stderr lines while it builds its options."""
    build_options = engine._options

    def options_then_stderr():
        built = build_options()
        for line in lines:
            engine._on_stderr(line)
        return built

    engine._options = options_then_stderr
    return engine


def error_texts(stream):
    async def drain():
        return [event async for event in stream]

    events = asyncio.run(drain())
    return events, [event['content'] for event in events if event['type'] == 'error']


def new_engine(stderr_lines, tag='exit-test'):
    return printing_to_stderr(claude_engine(system_prompt='x', cwd='.', tag=tag), stderr_lines)


SDK_FAILURE = Exception('Command failed with exit code 1 (exit code: 1)\n' + PLACEHOLDER)
real_client, real_available = claude_agent_sdk.ClaudeSDKClient, ClaudeSDK.is_available
ClaudeSDK.is_available = lambda self: True
claude_agent_sdk.ClaudeSDKClient = client_that_fails_with(SDK_FAILURE)
try:
    engine = new_engine([AS_ROOT])
    check(
        'claude_engine installs the wrapper, once',
        getattr(ClaudeSDK.query, '_naota_exit_reason', False)
        and claude_exit_reason.install()
        and not getattr(ClaudeSDK.query.__wrapped__, '_naota_exit_reason', False),
    )
    _, errors = error_texts(engine.query('hi'))
    check(
        'ClaudeSDK.query: exit 1 as root names root, not the SDK placeholder',
        len(errors) == 1 and 'root' in errors[0] and 'Check stderr' not in errors[0],
        errors,
    )

    _, errors = error_texts(claude_warm.cold_query(new_engine(BAD_MCP), 'hi'))
    check(
        'cold_query (Telegram): the same',
        len(errors) == 1 and 'MCP' in errors[0] and 'Check stderr' not in errors[0],
        errors,
    )

    chat_engine = new_engine([UNKNOWN_FLAG], tag='chat')
    _, errors = error_texts(claude_warm._query(chat_engine, 'hi', 'conv-1', allow_warm=False))
    check(
        'claude_warm._query (dashboard chat, its own loop): the same',
        len(errors) == 1 and 'claude update' in errors[0] and 'Check stderr' not in errors[0],
        errors,
    )

    GONE_THREAD = '3f1c2a9e-0000-4000-8000-123456789abc'
    engine = new_engine([f'No conversation found with session ID: {GONE_THREAD}'])
    engine.session_id = GONE_THREAD
    events, _ = error_texts(claude_warm.cold_query(engine, 'hi'))
    check(
        'a lost thread by exit code is still flagged resume_failed (07/11/2026)',
        [event.get('resume_failed') for event in events if event['type'] == 'error'] == [True]
        and engine.session_id is None,
    )

    claude_agent_sdk.ClaudeSDKClient = client_that_fails_with(ValueError('abc'))
    _, errors = error_texts(new_engine([AS_ROOT]).query('hi'))
    check(
        'an unrelated SDK error keeps its original text', errors == ['SDK engine: ValueError: abc']
    )
finally:
    claude_agent_sdk.ClaudeSDKClient, ClaudeSDK.is_available = real_client, real_available

check(
    'claude_cli installs it where every Claude engine is built',
    'claude_exit_reason.install()'
    in (ROOT / 'server' / 'claude_cli.py').read_text(encoding='utf-8'),
)

print('\n' + ('GREEN' if not failures else f'RED: {len(failures)} failed'))
raise SystemExit(1 if failures else 0)
