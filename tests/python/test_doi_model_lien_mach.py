"""Switching brain mid-conversation must keep the conversation CONTINUOUS.

Run with: python tests/run.py doi_model

The real bug (reported): mid-chat the owner switched to another model, and Naota had lost the
thread of the talk and answered with something unrelated.

Cause: two bugs stacked on each other, both where the NATIVE THREAD gets invalidated.

  1. Three engines keep a thread of their own (Claude Code `cli_session_id`, Codex
     `codex_thread_id`, Grok Build `grok_session_id`), yet the dashboard's engine switch cleared
     ONLY ONE of them, Codex. So Claude Code -> another model -> back to Claude Code ran
     `--resume` on a thread WITHOUT the turns in between, and talked as if they never happened.

  2. The fast path called `set_cli_session_id(sid, "")` meaning to CLEAR the Claude thread, with
     a comment explaining why it had to. But that function returns early on an empty value, so
     the call silently DID NOTHING and the Claude thread was never cleared in that case.

The INVARIANT locked here: a native thread is only valid while it holds the WHOLE conversation.
The moment a turn is handled by a different engine, the thread of every other engine must go.

No network and no real engine: the checks run against the session store (SQLite) plus a few
structural invariants of main.py.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mach-test-'))

from sessions import SessionStore  # noqa: E402

failed_checks = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failed_checks.append(label)


def fresh_store():
    return SessionStore(os.path.join(tempfile.mkdtemp(), 'c.db'))


def new_session(store, engine='cli'):
    return store.get_or_create(None, brain='brain', engine=engine, model='m')


def set_all_threads(store, session_id):
    store.set_cli_session_id(session_id, 'claude-mach')
    store.set_codex_thread_id(session_id, 'codex-thread')
    store.set_grok_session_id(session_id, 'grok-mach')


def threads_of(store, session_id):
    """(claude, codex, grok) thread ids of a session, '' where none is stored."""
    row = store.get_session(session_id) or {}
    keys = ('cli_session_id', 'codex_thread_id', 'grok_session_id')
    return tuple(row.get(key) or '' for key in keys)


# Part 1: the store keeps the running engine's thread and clears the rest.
THREAD_OWNERS = (('cli', 0), ('codex', 1), ('grok-cli', 2))  # engine label, its slot in threads_of
for engine, own_slot in THREAD_OWNERS:
    store = fresh_store()
    session_id = new_session(store, engine)
    set_all_threads(store, session_id)
    cleared = store.clear_native_threads(session_id, keep=engine)
    after = threads_of(store, session_id)
    leftovers = [thread for slot, thread in enumerate(after) if thread and slot != own_slot]
    check(f'engine {engine}: keeps its own thread', bool(after[own_slot]), after)
    check(f'engine {engine}: clears the other two engines', len(leftovers) == 0, after)
    check(f'engine {engine}: reports exactly what it cleared', len(cleared) == 2, cleared)

# Engines WITHOUT a thread of their own (Antigravity and every API engine) clear all three.
# This is precisely the owner's case: on Claude Code, then switching to an API model.
for engine in ('antigravity-cli', 'openrouter', 'gemini', 'groq', 'ollama', ''):
    store = fresh_store()
    session_id = new_session(store)
    set_all_threads(store, session_id)
    store.clear_native_threads(session_id, keep=engine)
    check(
        f"engine {engine or '(empty)'}: all three threads cleared",
        threads_of(store, session_id) == ('', '', ''),
    )

# No threads at all: no crash and nothing reported as cleared.
store = fresh_store()
session_id = new_session(store)
check('new session: nothing to clear', store.clear_native_threads(session_id, keep='cli') == [])

# Part 2, the DO-NOTHING bug: clearing the Claude Code thread must REALLY clear it.
store = fresh_store()
session_id = new_session(store)
store.set_cli_session_id(session_id, 'claude-mach')
store.clear_cli_session_id(session_id)
check('clear_cli_session_id really clears', threads_of(store, session_id)[0] == '')

# The old trap stays a DELIBERATE no-op, so an empty write cannot wipe a live thread by accident.
store.set_cli_session_id(session_id, 'mach-moi')
store.set_cli_session_id(session_id, '')
check(
    "set_cli_session_id('') does not wipe a live thread",
    threads_of(store, session_id)[0] == 'mach-moi',
)

# Part 3: STRUCTURAL invariants in main.py, no going back to per-engine clearing.
main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
# Comment lines are dropped before looking for REAL statements: some historical notes quote the
# old statement word for word, and a raw search would flag the very explanation of its removal.
code = '\n'.join(row for row in main_source.split('\n') if not row.lstrip().startswith('#'))

check(
    'the dashboard clears threads through clear_native_threads(keep=engine_label)',
    'store.clear_native_threads(conv_sid, keep=engine_label)' in code,
)
check(
    'the fast path clears ALL THREE threads with one call',
    # The turn hands this call to a worker thread (performance stage 3); same call and arguments.
    't.store.clear_native_threads(t.sid)' in code
    or 'asyncio.to_thread(t.store.clear_native_threads, t.sid)' in code,
)
check(
    'nobody calls set_cli_session_id with an empty string to CLEAR any more',
    not any(
        f'set_cli_session_id({sid_name}, {empty})' in code
        for sid_name in ('conv_sid', 't.sid')
        for empty in ('""', "''")
    ),
)

# Telegram too: ONE clearing point for every engine, not statements scattered per branch.
#
# The old loop became `_tg_ngat_mach` plus the `_TG_ENGINE_MACH` table, because that same engine
# list has to be right in THREE places (provider switch, /reset, brain switch), and writing it out
# three times eventually misses one: `cli` was once missing from the provider switch, and
# `antigravity` from all three.
table_at = code.find('_TG_ENGINE_MACH = (')
check('telegram: a shared TABLE of thread-keeping engines exists', table_at > 0)
if table_at > 0:
    table_text = code[table_at : table_at + 400]
    for engine in ('"cli"', '"codex"', '"grok-cli"', '"antigravity-cli"'):
        check(f'telegram: the table covers {engine}', engine in table_text)
check(
    'telegram: a provider switch spares the RUNNING engine and clears the rest',
    '_tg_ngat_mach(sess, tru=engine_label)' in code,
)
full_clears = code.count('_tg_ngat_mach(sess)')
check(
    'telegram: /reset and a brain switch clear EVERYTHING (nobody spared)',
    full_clears >= 2,
    full_clears,
)

# Every dashboard branch goes through one clearing call; no branch clears on its own.
check(
    'the dashboard has no leftover branch clearing only Codex on an engine switch',
    'if engine_label != "codex":' not in code,
)

print()
if failed_checks:
    print(f'THẤT BẠI {len(failed_checks)}: {failed_checks}')
    sys.exit(1)
print('OK - test_doi_model_lien_mach: tất cả assertion pass')
