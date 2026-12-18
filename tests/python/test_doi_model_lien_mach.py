# -*- coding: utf-8 -*-
"""Switching brains mid-conversation must keep the conversation CONTINUOUS.

    python tests/run.py doi_model

Real bug (reported): mid-chat, the user switched to another model and Naota forgot what was being
discussed, answering something unrelated.

Two bugs stacked, both where NATIVE threads get invalidated:

  1. Three engines keep their own thread (Claude Code `cli_session_id`, Codex `codex_thread_id`,
     Grok Build `grok_session_id`), but the engine switch on the dashboard cleared ONLY Codex's.
     So Claude Code -> another model -> back to Claude Code ran `--resume` on a thread that
     lacked the turns in between, and answered as if they never happened.

  2. The fast path called `set_cli_session_id(sid, "")` meaning to CLEAR the Claude thread, with
     a comment saying why. But that function returns at once on an empty value, so the call was a
     silent NO-OP and the Claude thread was never cleared there.

INVARIANT pinned here: a native thread is only valid while it holds the WHOLE conversation. As
soon as another engine handles a turn, every other engine's thread must be invalidated.

No network and no real engine: checked on the session store itself (SQLite) plus a few
structural invariants of main.py.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-mach-test-'))

from sessions import SessionStore  # noqa: E402

_failures = []


def expect(label, cond, detail=''):
    note = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + label + note)
    if not cond:
        _failures.append(label)


def fresh_store():
    return SessionStore(os.path.join(tempfile.mkdtemp(), 'c.db'))


def new_session(engine='cli'):
    store = fresh_store()
    return store, store.get_or_create(None, brain='brain', engine=engine, model='m')


def set_all_three(store, sid):
    store.set_cli_session_id(sid, 'claude-mach')
    store.set_codex_thread_id(sid, 'codex-thread')
    store.set_grok_session_id(sid, 'grok-mach')


def threads(store, sid):
    """(claude, codex, grok) thread ids of the session, '' when unset."""
    row = store.get_session(sid) or {}
    return (
        row.get('cli_session_id') or '',
        row.get('codex_thread_id') or '',
        row.get('grok_session_id') or '',
    )


# -- 1. Session store: keep the running engine's thread, clear the others --
for engine, kept_slot in (('cli', 0), ('codex', 1), ('grok-cli', 2)):
    store, sid = new_session(engine)
    set_all_three(store, sid)
    cleared = store.clear_native_threads(sid, keep=engine)
    after = threads(store, sid)
    others_left = [value for slot, value in enumerate(after) if value and slot != kept_slot]
    expect(f'engine {engine}: giữ mạch của chính nó', bool(after[kept_slot]), after)
    expect(f'engine {engine}: dọn mạch hai engine kia', len(others_left) == 0, after)
    expect(f'engine {engine}: báo lại đúng thứ đã dọn', len(cleared) == 2, cleared)

# Engines WITHOUT a thread of their own (Antigravity, every API engine) clear all three. This is
# the very case the user hit: on Claude Code, then a switch to an API model.
for engine in ('antigravity-cli', 'openrouter', 'gemini', 'groq', 'ollama', ''):
    store, sid = new_session()
    set_all_three(store, sid)
    store.clear_native_threads(sid, keep=engine)
    expect(
        f"engine {engine or '(trống)'}: dọn sạch cả ba mạch", threads(store, sid) == ('', '', '')
    )

# Nothing to clear: no crash, and nothing reported as cleared.
store, sid = new_session()
expect('phiên mới: không có gì để dọn', store.clear_native_threads(sid, keep='cli') == [])

# -- 2. The NO-OP bug: clearing the Claude Code thread must really clear it --
store, sid = new_session()
store.set_cli_session_id(sid, 'claude-mach')
store.clear_cli_session_id(sid)
expect('clear_cli_session_id xoá thật', threads(store, sid)[0] == '')

# The old trap must stay a DELIBERATE no-op, so an empty write never wipes a live thread.
store.set_cli_session_id(sid, 'mach-moi')
store.set_cli_session_id(sid, '')
expect("set_cli_session_id('') không đè mất mạch đang chạy", threads(store, sid)[0] == 'mach-moi')

# -- 3. STRUCTURAL invariants in main.py: no going back to clearing one engine at a time --
source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
# Drop comment lines before looking for REAL calls: a few spots carry history notes quoting the
# old call word for word, and a raw search would match the explanation of why it was removed.
code = '\n'.join(line for line in source.split('\n') if not line.lstrip().startswith('#'))

expect(
    'dashboard dọn mạch qua clear_native_threads(keep=engine_label)',
    'store.clear_native_threads(conv_sid, keep=engine_label)' in code,
)
expect(
    'đường tắt dọn CẢ BA mạch bằng một lệnh',
    # The turn may hand the call to a worker thread (performance stage 3): same call, same args.
    'store.clear_native_threads(conv_sid)' in code
    or 'asyncio.to_thread(store.clear_native_threads, conv_sid)' in code,
)
expect(
    'không còn ai gọi set_cli_session_id với chuỗi rỗng để XOÁ',
    'set_cli_session_id(conv_sid, "")' not in code,
)

# Telegram too: ONE place clears threads for every engine. The old loop became `_tg_ngat_mach`
# plus the `_TG_ENGINE_MACH` table, because the same engine list must be right in THREE places
# (provider switch, /reset, brain switch); listing it by hand three times eventually missed one
# (`cli` was missing from the provider switch, `antigravity` from all three).
table_at = code.find('_TG_ENGINE_MACH = (')
expect('telegram: có BẢNG engine giữ mạch dùng chung', table_at > 0)
if table_at > 0:
    table_zone = code[table_at : table_at + 400]
    for engine in ('"cli"', '"codex"', '"grok-cli"', '"antigravity-cli"'):
        expect(f'telegram: bảng có phủ {engine}', engine in table_zone)
expect(
    'telegram: đổi provider thì tha engine ĐANG chạy, dọn phần còn lại',
    '_tg_ngat_mach(sess, tru=engine_label)' in code,
)
full_clears = code.count('_tg_ngat_mach(sess)')
expect('telegram: /reset và đổi brain dọn SẠCH (không tha ai)', full_clears >= 2, full_clears)

# Every dashboard branch goes through the one clearing call; no branch clears on its own.
expect(
    'dashboard không còn nhánh dọn lẻ chỉ mỗi Codex khi đổi engine',
    'if engine_label != "codex":' not in code,
)

print()
if _failures:
    print(f'THẤT BẠI {len(_failures)}: {_failures}')
    sys.exit(1)
print('OK - test_doi_model_lien_mach: tất cả assertion pass')
