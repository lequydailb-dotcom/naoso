"""A Codex chat on a ChatGPT sign-in must remember what was said in the previous turns.

    python tests/run.py codex_context

Nothing here talks to ChatGPT or needs a Codex account: the CLI output is played back from a
short Python child process.
"""

import _paths  # noqa: F401
import asyncio
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

import compaction  # noqa: E402
from claude_cli import CodexCLI, _looks_like_codex_resume_error  # noqa: E402
from sessions import SessionStore  # noqa: E402

failures = []

THREAD_ID = '0199a213-81c0-7800-8aa1-bbab2a035a53'
JSONL_THREAD = 'thread-from-jsonl'

# A sessions database as it looked before Codex threads got a column of their own.
LEGACY_TABLES = """
CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    title TEXT,
    brain TEXT NOT NULL DEFAULT 'brain',
    engine TEXT,
    model TEXT,
    cli_session_id TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    msg_count INTEGER NOT NULL DEFAULT 0,
    parent_session_id TEXT,
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    role TEXT NOT NULL,
    content TEXT,
    ts REAL NOT NULL,
    tool_calls_json TEXT
);
"""

# One short turn as `codex exec --json` prints it.
TURN_EVENTS = (
    {'type': 'thread.started', 'thread_id': JSONL_THREAD},
    {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Đã nhớ.'}},
    {
        'type': 'turn.completed',
        'usage': {'input_tokens': 378930, 'cached_input_tokens': 308480, 'output_tokens': 3},
    },
)


def check(label, passed) -> None:
    print(f'{"ok  " if passed else "FAIL "}{label}')
    if not passed:
        failures.append(label)


def legacy_store(folder):
    path = folder / 'old.db'
    with sqlite3.connect(str(path)) as conn:
        conn.executescript(LEGACY_TABLES)
    conn.close()
    return SessionStore(db_path=path)


def check_migration(folder):
    store = legacy_store(folder)
    sid = store.create_session(brain='brain', engine='codex', model='gpt-test')
    store.set_cli_session_id(sid, 'claude-session')
    store.set_codex_thread_id(sid, 'codex-thread')
    session = store.get_session(sid)
    check(
        'migration: an old DB gains codex_thread_id',
        session.get('codex_thread_id') == 'codex-thread',
    )
    check(
        'schema: the Claude id is stored apart from the Codex one',
        session.get('cli_session_id') == 'claude-session',
    )

    store.clear_codex_thread_id(sid)
    check(
        'provider switch: the stale Codex thread is dropped',
        store.get_session(sid).get('codex_thread_id') is None,
    )
    store._conn.close()
    return store


def check_resume_flags(cwd):
    cli = CodexCLI(cwd=cwd, model='gpt-test', instructions='Bạn là Naota.')
    cli.cli_path = 'codex'
    cli.profile = 'naota'
    fresh = cli._build_args()
    check(
        'argv: a first turn has no resume and reads stdin',
        'resume' not in fresh and fresh[-1] == '-',
    )

    cli.session_id = THREAD_ID
    resumed = cli._build_args()
    check('argv: a later turn resumes the right thread', resumed[-3:] == ['resume', THREAD_ID, '-'])
    check('argv: resuming keeps --json on', '--json' in resumed)


def replaying_cli(cwd):
    """A CodexCLI whose child process just prints TURN_EVENTS, one JSON object per line."""
    statements = ['import json']
    for event in TURN_EVENTS:
        literal = json.dumps(event, ensure_ascii=False)
        statements.append(f'print(json.dumps({literal}), flush=True)')
    cli = CodexCLI(cwd=cwd)
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', '\n'.join(statements)]
    return cli


def check_stream_parsing(cwd):
    cli = replaying_cli(cwd)

    async def gather():
        return [frame async for frame in cli.query('Câu hiện tại')]

    frames = asyncio.run(gather())
    session_frames = [f for f in frames if f.get('type') == 'session']
    check(
        'JSONL: a session frame goes out as soon as thread.started arrives',
        any(f.get('session_id') == JSONL_THREAD for f in session_frames),
    )
    final = next((f for f in frames if f.get('type') == 'final'), {})
    check('JSONL: the final frame carries the thread id', final.get('session_id') == JSONL_THREAD)
    check('JSONL: the assistant text is kept', final.get('content') == 'Đã nhớ.')
    # input_tokens from Codex already includes the cached part.
    check(
        'JSONL: cached_input_tokens is not added on top of input_tokens',
        final.get('tokens_in') == 378930 and final.get('tokens_out') == 3,
    )


def conversation(*pairs):
    return [{'role': role, 'content': content} for role, content in pairs]


def check_bootstrap():
    history = conversation(
        ('user', 'Tên dự án là Sao Mai.'),
        ('assistant', 'Tôi đã ghi nhớ tên Sao Mai.'),
    )
    prompt = compaction.codex_bootstrap_prompt(history, 'Tên dự án là gì?', max_chars=4000)
    check(
        'bootstrap: both speakers appear in the history', '<User>' in prompt and '<Naota>' in prompt
    )
    check('bootstrap: the current question closes the prompt', prompt.endswith('Tên dự án là gì?'))
    check('bootstrap: a short question stays under the cap', len(prompt) <= 4000)

    long_history = conversation(('user', 'cũ-' + 'x' * 5000), ('assistant', 'mới-' + 'y' * 1200))
    trimmed = compaction.codex_bootstrap_prompt(long_history, 'tiếp tục', max_chars=2200)
    check(
        'bootstrap: the oldest part is cut and the newest kept',
        'mới-' in trimmed and 'older history left out' in trimmed,
    )


def check_resume_errors():
    check(
        'fallback: a missing thread is recognised as a resume error',
        _looks_like_codex_resume_error('Failed to resume: thread not found'),
    )
    check(
        'fallback: an auth failure is not mistaken for one',
        not _looks_like_codex_resume_error('Authentication token expired'),
    )


with tempfile.TemporaryDirectory(prefix='naota-codex-context-') as tmp:
    # Holding on to the migrated store until the folder goes away matches the old behaviour,
    # including how the cleanup ends on Windows.
    migrated_store = check_migration(Path(tmp))
    check_resume_flags(tmp)
    check_stream_parsing(tmp)
    check_bootstrap()
    check_resume_errors()

if failures:
    print(f'\n{len(failures)} test(s) FAILED')
    raise SystemExit(1)
print('\nAll Codex context tests passed.')
