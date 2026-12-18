"""Compaction of long conversations on the API engines. Run by hand or in CI:

    python tests/run.py compaction

Needs no API key and no network (api_stream is faked). Covers: trim_history keeping the leading
run of system messages, the compact-column migration for old databases, seed_messages inserting
the summary, and maybe_compact compacting at the right threshold, merging the previous summary,
and doing no harm when the provider fails.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import os
import sqlite3
import sys
import tempfile
from pathlib import Path


import compaction  # noqa: E402
from sessions import SessionStore  # noqa: E402

failures = []


def check(label, passed):
    print(('ok  ' if passed else 'FAIL ') + label)
    if not passed:
        failures.append(label)


def role_for(index):
    return 'user' if index % 2 == 0 else 'assistant'


def chat_messages(indexes, prefix):
    """Alternating user/assistant messages with contents like `<prefix><index>`."""
    return [{'role': role_for(i), 'content': f'{prefix}{i}'} for i in indexes]


def add_turns(store, sid, indexes, prefix):
    for i in indexes:
        store.append_message(sid, role_for(i), f'{prefix}{i}')


def history_before_last(store, sid):
    """What a turn passes as history: stored user/assistant messages minus the one just saved."""
    return [
        {'role': row['role'], 'content': row['content']}
        for row in store.get_messages(sid)[:-1]
        if row['role'] in ('user', 'assistant')
    ]


def scripted_stream(text, record):
    """A fake api_stream that records the prompt it got and answers `text`."""

    async def stream(prov, key, model, messages, reasoning):
        record.append(messages[0]['content'])
        yield {'type': 'meta', 'model': model}
        yield {'type': 'text', 'content': text}

    return stream


async def failing_stream(prov, key, model, messages, reasoning):
    yield {'type': 'error', 'content': 'provider chết'}


# 1. trim_history.
check('trim: empty input is safe', compaction.trim_history([]) == [])
short = [{'role': 'system', 'content': 's'}, {'role': 'user', 'content': 'u'}]
check('trim: a short history is returned as is', compaction.trim_history(short) is short)

leading_systems = [
    {'role': 'system', 'content': 'sys'},
    {'role': 'system', 'content': 'tóm tắt nén'},
]
long_history = leading_systems + chat_messages(range(20), 'm')
trimmed = compaction.trim_history(long_history, max_msgs=12)
check(
    'trim: BOTH leading system messages are kept (system prompt + summary)',
    [msg['content'] for msg in trimmed[:2]] == ['sys', 'tóm tắt nén'],
)
check('trim: the tail fits the window', len(trimmed) <= 2 + 12)
check('trim: the tail starts with a user message', trimmed[2]['role'] == 'user')
check('trim: the input is not mutated', len(long_history) == 22)

# 2. Migrating an old database (no compact columns yet).
scratch = Path(tempfile.mkdtemp(prefix='naota-compacttest-'))
old_db = scratch / 'old.db'
OLD_SCHEMA = """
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
connection = sqlite3.connect(str(old_db))
connection.executescript(OLD_SCHEMA)
connection.commit()
connection.close()
migrated = SessionStore(db_path=old_db)
migrated_sid = migrated.create_session(brain='brain')
migrated.set_compact(migrated_sid, 'tóm tắt thử', 4)
row = migrated.get_session(migrated_sid)
check(
    'migration: old DB gains the columns and set/get compact works',
    row.get('compact_summary') == 'tóm tắt thử' and row.get('compact_count') == 4,
)

# 3. seed_messages.
seed_store = SessionStore(db_path=scratch / 's2.db')
seed_sid = seed_store.create_session(brain='brain')
stored = chat_messages(range(10), 'm')
check(
    'seed: nothing compacted yet -> unchanged',
    compaction.seed_messages(seed_store, seed_sid, stored) is stored,
)
seed_store.set_compact(seed_sid, 'đã bàn về X, chốt Y', 6)
seeded = compaction.seed_messages(seed_store, seed_sid, stored)
check('seed: the 6 covered messages are dropped', len(seeded) == 1 + 4)
check(
    'seed: the summary is the first, system, message',
    seeded[0]['role'] == 'system' and 'đã bàn về X' in seeded[0]['content'],
)
check('seed: the message after the summary continues the thread', seeded[1]['content'] == 'm6')

# 4. maybe_compact with a fake api_stream.
prompts = []


async def check_maybe_compact():
    store = SessionStore(db_path=scratch / 's3.db')
    sid = store.create_session(brain='brain')

    async def compact(stream):
        return await compaction.maybe_compact(store, sid, 'openrouter', 'k', 'm', stream)

    add_turns(store, sid, range(10), 'nội dung ')  # 10 messages: cut = 10-12 < 0, nothing yet
    compacted = await compact(scripted_stream('TT1', prompts))
    check('compact: below the threshold -> no compaction', compacted is False and not prompts)

    add_turns(store, sid, range(10, 20), 'nội dung ')  # 20: cut = 8 >= min_chunk 6, compacts [0:8]
    compacted = await compact(scripted_stream('TT1', prompts))
    row = store.get_session(sid)
    check('compact: threshold reached -> compacts', compacted is True)
    check(
        'compact: summary and count=8 are stored',
        row.get('compact_summary') == 'TT1' and row.get('compact_count') == 8,
    )
    check(
        'compact: the prompt holds the content being compacted',
        'nội dung 0' in prompts[-1] and 'nội dung 7' in prompts[-1],
    )

    compacted = await compact(scripted_stream('TT-thừa', prompts))
    check('compact: right afterwards -> no second compaction (idempotent)', compacted is False)

    add_turns(
        store, sid, range(20, 26), 'nội dung '
    )  # 26: cut = 14, 14-8 = 6, merges the old summary
    compacted = await compact(scripted_stream('TT2', prompts))
    row = store.get_session(sid)
    check(
        'compact: round 2 continues to count=14',
        compacted is True and row.get('compact_count') == 14,
    )
    check('compact: the round 2 prompt carries the old summary to merge', 'TT1' in prompts[-1])

    add_turns(store, sid, range(26, 34), 'nội dung ')
    compacted = await compact(failing_stream)
    row = store.get_session(sid)
    check(
        'compact: provider error -> False, previous summary kept',
        compacted is False
        and row.get('compact_summary') == 'TT2'
        and row.get('compact_count') == 14,
    )


async def check_prepare_history():
    """prepare_history must NOT silently drop context (the bug: switching from Claude to an API
    engine lost the conversation's memory)."""
    folder = Path(tempfile.mkdtemp(prefix='naota-prep-'))
    head = [{'role': 'system', 'content': 'SYS'}]

    # (a) A session that just moved from the Claude CLI to an API engine: 30 stored messages and
    # NO summary (the CLI does not compact). trim used to cut down to 12, dropping the first 18
    # unsummarised, and the thread was lost.
    store = SessionStore(db_path=folder / 'switch.db')
    sid = store.create_session(brain='brain')
    add_turns(store, sid, range(30), 'm')
    store.append_message(
        sid, 'user', 'câu hỏi hiện tại'
    )  # the message just saved, dropped by [:-1]
    prepared = await compaction.prepare_history(
        head,
        store,
        sid,
        history_before_last(store, sid),
        'openrouter',
        'k',
        'm',
        scripted_stream('TÓM-TẮT', prompts),
    )
    joined = ' '.join(msg['content'] for msg in prepared)
    check(
        'prepare: long tail with no summary -> compacted IN LINE, the start is not lost',
        'TÓM-TẮT' in joined and prepared[0]['content'] == 'SYS',
    )
    # The oldest message (m0) is no longer verbatim BUT must live on in the summary.
    check(
        'prepare: a summary covering the start was created',
        (store.get_session(sid).get('compact_count') or 0) > 0,
    )
    check('prepare: payload is bounded (head + summary + recent tail)', len(prepared) <= 1 + 1 + 12)
    check(
        'prepare: the MOST recent messages stay verbatim',
        any(msg['content'] == 'm29' for msg in prepared),
    )

    # (b) A short session (10 messages, below the threshold): sent VERBATIM, nothing compacted or
    # dropped.
    short_store = SessionStore(db_path=folder / 'short.db')
    short_sid = short_store.create_session(brain='brain')
    add_turns(short_store, short_sid, range(10), 'n')
    short_store.append_message(short_sid, 'user', 'hỏi tiếp')
    prepared = await compaction.prepare_history(
        head,
        short_store,
        short_sid,
        history_before_last(short_store, short_sid),
        'openrouter',
        'k',
        'm',
        scripted_stream('KHÔNG-DÙNG', prompts),
    )
    contents = [msg['content'] for msg in prepared]
    check(
        'prepare: short session -> EVERYTHING kept verbatim, no compaction',
        prepared[0]['content'] == 'SYS'
        and contents.count('KHÔNG-DÙNG') == 0
        and all(f'n{i}' in contents for i in range(10)),
    )


async def check_compact_mem():
    """compact_mem compacts IN-MEMORY history (Telegram sessions): the old part goes into the
    summary and is NOT silently cut. The same context-loss bug fixed for the dashboard, here for
    the branch that keeps sess['or'] in RAM."""
    head = {'role': 'system', 'content': 'SYS+ident'}
    mem_prompts = []

    def compact(history, stream):
        return compaction.compact_mem(history, 'openrouter', 'k', 'm', stream)

    # (a) A long session: 20 messages, cut = 20-12 = 8 >= min_chunk 6, so the start is compacted.
    history = [head] + chat_messages(range(20), 't')
    result = await compact(history, scripted_stream('MEM-TT', mem_prompts))
    contents = [msg['content'] for msg in result]
    check(
        'compact_mem: the fixed leading system message is kept', result[0]['content'] == 'SYS+ident'
    )
    check(
        'compact_mem: one summary system message follows the head',
        result[1]['role'] == 'system'
        and result[1]['content'].startswith(compaction.SUMMARY_HEADER)
        and 'MEM-TT' in result[1]['content'],
    )
    check('compact_mem: the MOST recent message stays verbatim', 't19' in contents)
    check(
        'compact_mem: the OLD message (t0) leaves verbatim, having gone into the summary',
        't0' not in contents and 't0' in mem_prompts[-1] and 't7' in mem_prompts[-1],
    )
    check(
        'compact_mem: payload is bounded (head + summary + <=12 recent)', len(result) <= 1 + 1 + 12
    )
    check('compact_mem: the tail starts with a user message', result[2]['role'] == 'user')
    check('compact_mem: the input is NOT mutated', len(history) == 21)

    # (b) Round 2 (rolling): append new turns and compact again; the old summary is MERGED in.
    second_round = list(result) + chat_messages(range(20, 28), 't')
    result_two = await compact(second_round, scripted_stream('MEM-TT2', mem_prompts))
    check(
        'compact_mem: round 2 merges the old summary into the prompt', 'MEM-TT' in mem_prompts[-1]
    )
    check('compact_mem: round 2 produces a new summary', 'MEM-TT2' in result_two[1]['content'])
    check(
        'compact_mem: round 2 still keeps the newest message',
        any(msg['content'] == 't27' for msg in result_two),
    )

    # (c) A short session (8 messages, cut < min_chunk): kept AS IS, provider never called.
    calls_before = len(mem_prompts)
    short_history = [head] + chat_messages(range(8), 's')
    short_result = await compact(short_history, scripted_stream('NOPE', mem_prompts))
    short_contents = [msg['content'] for msg in short_result]
    check('compact_mem: short session -> no summary requested', len(mem_prompts) == calls_before)
    check(
        'compact_mem: short session -> everything kept verbatim',
        all(f's{i}' in short_contents for i in range(8)) and 'NOPE' not in ' '.join(short_contents),
    )

    # (d) The provider fails on a long session -> fall back to trim_history: bounded, no crash,
    # head intact.
    failing_history = [head] + chat_messages(range(20), 'e')
    fallback = await compact(failing_history, failing_stream)
    check(
        'compact_mem: provider error -> trim fallback, head kept and size bounded',
        fallback[0]['content'] == 'SYS+ident'
        and len(fallback) <= 1 + 1 + 12
        and any(msg['content'] == 'e19' for msg in fallback),
    )


asyncio.run(check_maybe_compact())
asyncio.run(check_prepare_history())
asyncio.run(check_compact_mem())

if failures:
    print(f'\nFAIL - {len(failures)} test: {failures}')
    sys.exit(1)
print('\nOK - test_compaction: tất cả pass')
