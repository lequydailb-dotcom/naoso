"""Telegram must not FORGET everything every time the server restarts.

    python tests/run.py tg_ngu_canh_restart      (NO network, no Telegram needed)

Why this file exists. What the user ran into:

  mỗi lần update bản mới bấm nút update thì bên telegram nó mất hết ký ức, quên sạch mọi
   thứ, từ cách xưng hô tới quy trình đặt tên file. Còn ở localhost:7777 thì bình thường.
   Trí nhớ với lưu trữ thì vẫn còn, nhưng đoạn chat liên tục thì như là không nhớ gì.

Reproduced on a machine before the fix, exactly as described. The reason is WHERE the live data
was kept:

  - Dashboard: the browser holds `session_id` and sends it with EVERY request, so a restart
    loses nothing.
  - Telegram: NOBODY held it. `sess["sid"]` (chat to conversation) and `sess["or"]` (the API
    engine history) both sat in `_TG_SESS`, the process memory. A restart wiped them, and the
    next turn opened an EMPTY session while the old record was still intact in SQLite, just no
    longer attached to anything.

Both halves have to be fixed to cure it, so both are guarded:

  1. Reattach to the SAME old session after a restart (`_TG_SID_MAP` is written to disk).
  2. Rebuild WHAT was said (`_tg_lich_su_kho` reads the SQLite transcript).

Fixing the first half alone makes the dashboard sidebar look continuous while Naota still asks
"who are you" on the next message, which is precisely the complaint.

The OPPOSITE direction is guarded too: /reset, a brain switch, a session idle for over 12 hours
or longer than 200 messages must still move to a new session. Restoring while ignoring those
rules would trade one bug for a worse one (stuck for good in a conversation with no way out).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-tgsid-test-')

import main  # noqa: E402
from sessions import get_store  # noqa: E402

failures = []


def check(name, cond, detail=''):
    shown = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failures.append(name)


BRAIN = tempfile.mkdtemp(prefix='naota-tgsid-brain-')
OTHER_BRAIN = tempfile.mkdtemp(prefix='naota-tgsid-brain2-')
CHAT = '999000111'
NATIVE_ENGINES = ('cli', 'codex', 'grok', 'antigravity')
store = get_store()


def restart():
    """Act out a server restart: a fresh process has an empty `_TG_SESS` and reloads the durable
    map from disk.

    Deliberately nothing beyond these lines, because this is exactly what re-importing the module
    does: `_TG_SESS = {}` and `_TG_SID_MAP = _tg_load_sid_map()`.
    """
    main._TG_SESS.clear()
    main._TG_SID_MAP.clear()
    main._TG_SID_MAP.update(main._tg_load_sid_map())


def session_for(chat, brain=BRAIN, engine='cli'):
    return main._tg_conv_sid(store, main._tg_session(chat), brain, engine, 'm')


def exchange(chat, brain, question, reply, engine='cli'):
    """One Telegram turn in the order `_tg_answer` uses: match session, store question, store reply."""
    sid = session_for(chat, brain, engine)
    store.append_message(sid, 'user', question)
    store.append_message(sid, 'assistant', reply)
    return sid


def edit_session_row(sql, *params):
    store._write(lambda c: c.execute(sql, params))


# ------------------------------------------------------------------
# 1. Within ONE process: one chat is one session
# ------------------------------------------------------------------
original_sid = exchange(CHAT, BRAIN, 'gọi tôi là anh nhé', 'Vâng, em nhớ rồi.')
second_turn_sid = exchange(CHAT, BRAIN, 'file dự án đặt tên kiểu YYYY-MM-DD', 'Đã ghi nhận.')
check(
    'two turns in a row share one session',
    original_sid == second_turn_sid,
    (original_sid, second_turn_sid),
)
transcript_length = len(store.get_messages(original_sid))
check('the transcript holds all 4 messages', transcript_length == 4, transcript_length)

# ------------------------------------------------------------------
# 2. RESTART: the same old session must be reattached (first half)
# ------------------------------------------------------------------
restart()
check(
    'CANARY: after the restart `_TG_SESS` really is empty (otherwise this test proves nothing)',
    main._TG_SESS.get(CHAT) is None,
)
check('the durable map was written to disk', main._TG_SID_PATH.exists(), main._TG_SID_PATH)

rebuilt = main._tg_session(CHAT)
check(
    'CANARY: the rebuilt in-memory session has no sid of its own (it must come from the durable map)',
    rebuilt.get('sid') in (None, ''),
)
reattached_sid = main._tg_conv_sid(store, rebuilt, BRAIN, 'cli', 'm')
check(
    'after the restart it is the SAME old session, the bug the user reported',
    reattached_sid == original_sid,
    (original_sid, reattached_sid),
)

# ------------------------------------------------------------------
# 3. RESTART: what was said must be rebuilt (second half)
# ------------------------------------------------------------------
new_question = 'tạo giúp file dự án mới'
# `_tg_answer` stores the question BEFORE calling the engine.
store.append_message(reattached_sid, 'user', new_question)
history, _summary = main._tg_lich_su_kho(store, reattached_sid, new_question)
joined = ' | '.join(m['content'] for m in history)
check(
    'the rebuilt history has the form-of-address request', 'gọi tôi là anh' in joined, joined[:200]
)
check('the rebuilt history has the file naming rule', 'YYYY-MM-DD' in joined, joined[:200])
check(
    'CANARY: the question being asked is NOT included (or the engine would get it twice)',
    new_question not in joined,
    joined[-120:],
)
check(
    'order is kept, the first message is from the user',
    history and history[0]['role'] == 'user',
    history[:1],
)

# If storing the question failed (that append sits in a try/except) no real message may be cut.
unmatched_history, _ = main._tg_lich_su_kho(
    store, reattached_sid, 'một câu chưa hề được ghi vào kho'
)
check(
    'CANARY: when no message matches the current question the last one is not cut blindly',
    len(unmatched_history) == len(history) + 1,
    (len(history), len(unmatched_history)),
)

# The replay window needs a CEILING, or a thousand-message session bloats the first turn after
# a restart.
check(
    'the replay has a message ceiling',
    isinstance(main._TG_MOI_LAI_MAX, int) and 0 < main._TG_MOI_LAI_MAX <= 100,
    main._TG_MOI_LAI_MAX,
)
check(
    'an empty session or missing store gives empty, without raising',
    main._tg_lich_su_kho(None, '', 'x') == ([], '')
    and main._tg_lich_su_kho(store, 'khong-co-that', 'x') == ([], ''),
)

# ------------------------------------------------------------------
# 4. /reset and a brain switch still cut through, even across a restart
# ------------------------------------------------------------------
main._tg_quen_sid(main._tg_session(CHAT))  # exactly what /reset calls
restart()
after_reset_sid = session_for(CHAT)
check(
    'after /reset and a restart it is a NEW session (the old chat is not revived)',
    after_reset_sid != original_sid,
    (original_sid, after_reset_sid),
)
check(
    'CANARY: the old record is NOT deleted, only detached',
    len(store.get_messages(original_sid)) >= 4,
    len(store.get_messages(original_sid)),
)

other_brain_sid = session_for(CHAT, OTHER_BRAIN)
check(
    'a changed brain (even while the server was down) moves to another session, no mixing',
    other_brain_sid != after_reset_sid,
    (after_reset_sid, other_brain_sid),
)

# ...but the brain comparison has to be LENIENT, or the cure is worse than the disease. Each
# channel once wrote the `sessions.brain` column its own way for the SAME brain (see
# `_brain_keys`), and a session created elsewhere may leave it blank. A strict equality would
# treat every such record as "another brain" and drop it, spawning a new session EVERY turn.
BLANK_BRAIN_CHAT = '999000555'
blank_brain_sid = exchange(BLANK_BRAIN_CHAT, BRAIN, 'chào', 'chào bạn')
edit_session_row("UPDATE sessions SET brain='' WHERE id=?", blank_brain_sid)
restart()
first_lookup = session_for(BLANK_BRAIN_CHAT)
check(
    'CANARY: a blank brain column is FORGIVEN, not taken as a different brain',
    first_lookup == blank_brain_sid,
    (blank_brain_sid, first_lookup),
)
restart()
check(
    'CANARY: and it stays stable over several turns (not one session per turn)',
    session_for(BLANK_BRAIN_CHAT) == blank_brain_sid,
)

# ------------------------------------------------------------------
# 5. The roll-over rules must survive the restore
# ------------------------------------------------------------------
IDLE_CHAT = '999000222'
idle_sid = exchange(IDLE_CHAT, BRAIN, 'chào', 'chào bạn')
# Push the session past the 12 hour idle limit.
edit_session_row(
    'UPDATE sessions SET updated_at=? WHERE id=?', time.time() - main._TG_CONV_IDLE_S - 60, idle_sid
)
restart()
after_idle_sid = session_for(IDLE_CHAT)
check(
    'a session idle for over 12 hours still rolls to a new stretch after the restore',
    after_idle_sid != idle_sid,
    (idle_sid, after_idle_sid),
)

LONG_CHAT = '999000333'
long_sid = exchange(LONG_CHAT, BRAIN, 'chào', 'chào bạn')
# Push the session past the 200 message limit.
edit_session_row('UPDATE sessions SET msg_count=? WHERE id=?', main._TG_CONV_MAX_MSGS + 1, long_sid)
restart()
check(
    'a session over 200 messages still rolls to a new stretch after the restore',
    session_for(LONG_CHAT) != long_sid,
)

# A conversation deleted on the dashboard must not have its old id revived.
DELETED_CHAT = '999000444'
deleted_sid = exchange(DELETED_CHAT, BRAIN, 'chào', 'chào bạn')
edit_session_row('DELETE FROM sessions WHERE id=?', deleted_sid)
restart()
check(
    'a deleted conversation leads to a new session, the dead id is not revived',
    session_for(DELETED_CHAT) != deleted_sid,
)

# ------------------------------------------------------------------
# 6. Two different chats never stick together
# ------------------------------------------------------------------
restart()
first_person = session_for('111')
second_person = session_for('222')
check(
    'two chat ids give two different sessions',
    first_person != second_person,
    (first_person, second_person),
)
restart()
check(
    'and after a restart each person is back in their own session',
    session_for('111') == first_person and session_for('222') == second_person,
)


# ------------------------------------------------------------------
# 7. Cutting the native thread has to cover all FOUR engines
# ------------------------------------------------------------------
# Replaying from the transcript only happens while an engine has NO native thread. If the cut
# misses an engine, that engine is neither cut nor replayed: the silent kind of break this repo
# watches for.
class EngineWithThread:
    def __init__(self):
        self.session_id = 'mach-cu'


class EngineWithReset(EngineWithThread):
    def reset_session(self):
        self.session_id = None


check(
    'the table of thread-keeping engines lists all four',
    {k for _, k in main._TG_ENGINE_MACH} == set(NATIVE_ENGINES),
    main._TG_ENGINE_MACH,
)

every_cut = main._tg_session('777')
every_cut['cli'] = EngineWithReset()
for engine_key in ('codex', 'grok', 'antigravity'):
    every_cut[engine_key] = EngineWithThread()
main._tg_ngat_mach(every_cut)
check(
    'a full cut: every engine loses its native thread',
    all(every_cut[k].session_id is None for k in NATIVE_ENGINES),
    {k: every_cut[k].session_id for k in NATIVE_ENGINES},
)

spared = main._tg_session('888')
for engine_key in NATIVE_ENGINES:
    spared[engine_key] = EngineWithThread()
main._tg_ngat_mach(spared, tru='grok-cli')
check(
    'CANARY: the engine CURRENTLY running is spared, or it would cut its own thread every turn',
    spared['grok'].session_id == 'mach-cu',
    spared['grok'].session_id,
)
check(
    'the other engines are still cut',
    all(spared[k].session_id is None for k in ('cli', 'codex', 'antigravity')),
)

# ------------------------------------------------------------------
# A FAILED turn must also leave a trace in the session store
# ------------------------------------------------------------------
# Symptom: a run of Telegram messages ended up as a single message. Indeed, and this was the
# break: the core returns a STRING when a turn fails, the `_tg_answer` wrapper only saved when it
# got a DICT, so the error went out to Telegram and then vanished. History kept a nameless
# one-message conversation with no answer, which explained nothing when opened.
main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
error_branch_at = main_source.index('if isinstance(out, str):')
error_branch = main_source[error_branch_at : error_branch_at + 1200]
check(
    'a failed turn is written to the session store',
    '_persist_limit_notice(store, conv_sid, text' in error_branch,
)
check(
    'CANARY: the error does NOT go through _persist_turn (no junk in Memory or the learning loop)',
    'await _persist_turn' not in error_branch,
)

failed_question = 'Mở tệp Markdown theo dõi lỗi giao diện'
failed_sid = session_for('654321', engine='antigravity-cli')
store.append_message(failed_sid, 'user', failed_question)
main._persist_limit_notice(
    store, failed_sid, failed_question, '⚠ Antigravity CLI không trả lời được.'
)
failed_row = store.get_session(failed_sid) or {}
failed_messages = store.get_messages(failed_sid)
check(
    'the failed turn conversation has BOTH messages, not a lone one',
    int(failed_row.get('msg_count') or 0) == 2,
    failed_row.get('msg_count'),
)
check(
    'the second message is a readable error',
    len(failed_messages) == 2
    and failed_messages[1]['role'] == 'assistant'
    and '⚠' in failed_messages[1]['content'],
)
check(
    'the session has a TITLE, not a blank one',
    (failed_row.get('title') or '').startswith('Mở tệp'),
    failed_row.get('title'),
)

# ------------------------------------------------------------------
# Opening a new session has to SAY WHY
# ------------------------------------------------------------------
# From the UI there is no telling whether a string of short conversations was split by the 12
# hour idle rule, a brain mismatch, or a durable link that failed to write. The log states it.
main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
lookup_start = main_source.index('def _tg_conv_sid(')
lookup_body = main_source[lookup_start : main_source.index('_TG_MOI_LAI_MAX')]
# The prefix is the REAL channel rather than a hard-coded "telegram": the shared wrapper also
# serves Zalo, the CLI and dedicated bots, so the log must name the channel that opened the
# session (see test_viec_nen_giong_dung_khung_chat).
check(
    'every new session logs its reason',
    'mở phiên mới' in lookup_body
    and '{reason}' in lookup_body
    and 'where = channel or "telegram"' in lookup_body
    and '[{where}] mở phiên mới' in lookup_body,
)
REASON_MARKERS = (
    ('the old session was deleted', 'không còn trong kho'),
    ('brain mismatch (with both values)', 'brain của bản ghi'),
    ('long pause or too long', 'nghỉ {idle / 3600:.1f} tiếng'),
)
for case, marker in REASON_MARKERS:
    check('the reason covers the case: ' + case, marker in lookup_body)

print()
if failures:
    print(f'ĐỎ {len(failures)} mục: ' + '; '.join(failures))
else:
    print('XANH: tất cả đều đạt')
sys.exit(1 if failures else 0)
