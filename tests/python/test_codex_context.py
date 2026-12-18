"""Codex (ChatGPT sign-in) must carry the conversation from one turn to the next.

Run:
    python tests/run.py codex_context

Works offline; no ChatGPT or Codex account is involved.
"""

import _paths  # noqa: F401
import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path


import compaction  # noqa: E402
from claude_cli import CodexCLI, _looks_like_codex_resume_error  # noqa: E402
from sessions import SessionStore  # noqa: E402


_fails = []

THREAD_UUID = '0199a213-81c0-7800-8aa1-bbab2a035a53'

# Schema of a sessions database written before the Codex thread column existed.
PRE_CODEX_SCHEMA = """
    CREATE TABLE sessions (
        id TEXT PRIMARY KEY, title TEXT, brain TEXT NOT NULL DEFAULT 'brain',
        engine TEXT, model TEXT, cli_session_id TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        msg_count INTEGER NOT NULL DEFAULT 0, parent_session_id TEXT,
        archived INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        role TEXT NOT NULL, content TEXT, ts REAL NOT NULL, tool_calls_json TEXT
    );
    """

# What `codex exec --json` would print for one short turn.
CODEX_JSONL = [
    {'type': 'thread.started', 'thread_id': 'thread-from-jsonl'},
    {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'Đã nhớ.'}},
    {
        'type': 'turn.completed',
        'usage': {'input_tokens': 378930, 'cached_input_tokens': 308480, 'output_tokens': 3},
    },
]


def check(name, cond) -> None:
    print(('ok  ' if cond else 'FAIL ') + name)
    if not cond:
        _fails.append(name)


def check_old_database_upgrade(workdir):
    legacy_db = workdir / 'old.db'
    raw = sqlite3.connect(str(legacy_db))
    raw.executescript(PRE_CODEX_SCHEMA)
    raw.close()

    store = SessionStore(db_path=legacy_db)
    session_id = store.create_session(brain='brain', engine='codex', model='gpt-test')
    store.set_cli_session_id(session_id, 'claude-session')
    store.set_codex_thread_id(session_id, 'codex-thread')
    row = store.get_session(session_id)
    check('migration: thêm codex_thread_id cho DB cũ', row.get('codex_thread_id') == 'codex-thread')
    check('schema: Codex/Claude giữ id riêng', row.get('cli_session_id') == 'claude-session')

    store.clear_codex_thread_id(session_id)
    check(
        'đổi provider: vô hiệu hóa thread Codex stale',
        store.get_session(session_id).get('codex_thread_id') is None,
    )
    store._conn.close()
    return store


def check_command_line(workdir):
    cli = CodexCLI(cwd=workdir, model='gpt-test', instructions='Bạn là Naota.')
    cli.cli_path = 'codex'
    cli.profile = 'naota'
    new_turn_argv = cli._build_args()
    check(
        'argv: lượt mới không có resume',
        'resume' not in new_turn_argv and new_turn_argv[-1] == '-',
    )

    cli.session_id = THREAD_UUID
    resumed_argv = cli._build_args()
    check('argv: resume đúng thread id', resumed_argv[-3:] == ['resume', THREAD_UUID, '-'])
    check('argv: resume vẫn bật JSONL', '--json' in resumed_argv)


def check_jsonl_parsing(workdir):
    print_lines = [
        f'print(json.dumps({json.dumps(event, ensure_ascii=False)}), flush=True)'
        for event in CODEX_JSONL
    ]
    emitter = 'import json\n' + '\n'.join(print_lines)
    cli = CodexCLI(cwd=workdir)
    cli.cli_path = sys.executable
    cli._build_args = lambda: [sys.executable, '-c', emitter]

    async def run_turn():
        return [frame async for frame in cli.query('Câu hiện tại')]

    frames = asyncio.run(run_turn())
    announced = any(
        frame.get('type') == 'session' and frame.get('session_id') == 'thread-from-jsonl'
        for frame in frames
    )
    check('JSONL: phát session ngay khi thread.started', announced)

    final = next((frame for frame in frames if frame.get('type') == 'final'), {})
    check('JSONL: final giữ thread id', final.get('session_id') == 'thread-from-jsonl')
    check('JSONL: giữ nội dung assistant', final.get('content') == 'Đã nhớ.')
    # Codex already counts cached tokens inside input_tokens.
    check(
        'JSONL: input_tokens đã gồm cache, không cộng cached_input_tokens lần nữa',
        final.get('tokens_in') == 378930 and final.get('tokens_out') == 3,
    )


def check_bootstrap_prompt():
    short_history = [
        {'role': 'user', 'content': 'Tên dự án là Sao Mai.'},
        {'role': 'assistant', 'content': 'Tôi đã ghi nhớ tên Sao Mai.'},
    ]
    prompt = compaction.codex_bootstrap_prompt(short_history, 'Tên dự án là gì?', max_chars=4000)
    check('bootstrap: có lịch sử hai vai', '<User>' in prompt and '<Naota>' in prompt)
    check('bootstrap: giữ yêu cầu hiện tại', prompt.endswith('Tên dự án là gì?'))
    check('bootstrap: không vượt trần khi current ngắn', len(prompt) <= 4000)

    oversized_history = [
        {'role': 'user', 'content': 'cũ-' + ('x' * 5000)},
        {'role': 'assistant', 'content': 'mới-' + ('y' * 1200)},
    ]
    trimmed = compaction.codex_bootstrap_prompt(oversized_history, 'tiếp tục', max_chars=2200)
    check(
        'bootstrap: cắt phần cũ, giữ phần mới',
        'mới-' in trimmed and 'older history left out' in trimmed,
    )


def check_resume_error_detection():
    check(
        'fallback: nhận diện thread không tồn tại',
        _looks_like_codex_resume_error('Failed to resume: thread not found'),
    )
    check(
        'fallback: không nuốt lỗi auth',
        not _looks_like_codex_resume_error('Authentication token expired'),
    )


with tempfile.TemporaryDirectory(prefix='naota-codex-context-') as tmp:
    workdir = Path(tmp)
    # The upgraded store stays referenced until the folder is removed, exactly as before.
    upgraded_store = check_old_database_upgrade(workdir)
    check_command_line(tmp)
    check_jsonl_parsing(tmp)
    check_bootstrap_prompt()
    check_resume_error_detection()


if _fails:
    print(f'\n{len(_fails)} test(s) FAILED')
    raise SystemExit(1)
print('\nAll Codex context tests passed.')
