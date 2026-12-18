"""Telegram conversations SHOW in the dashboard sidebar instead of sitting unseen in the DB.

    python tests/run.py phien_telegram_hien        (offline)

The symptom: new Telegram chats seemed not to be saved. They were saved (`_tg_answer` calls
`append_message` every turn), but the sidebar never listed them.

The cause: `sessions.brain` stores the brain string exactly as the creating code passed it,
and each channel spelled the SAME brain differently:

  - the dashboard sends the short name "brain" for the default brain
    (app.js::currentBrainPath);
  - Telegram's `/brain` stores an ABSOLUTE PATH (`_tg_set_brain` takes `hit["path"]` from
    /brains, which returns absolute paths for EVERY brain, the default one included);
  - loop configs store a third spelling, whatever the user typed.

`/sessions` filtered with `WHERE s.brain = ?` on one string, so the two never met.

The fix has two halves, and this file pins both:
  1. WRITE the canonical key (`main._brain_key`), so NEW sessions from every channel share it.
  2. READ by alias (`main._brain_keys` + `sessions.loc_brain`), so OLD mismatched sessions
     still show, with no migration needed.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import os
import sys
import tempfile

TMP_DIR = tempfile.mkdtemp(prefix='naota-tgside-')
os.environ.setdefault('NAOTA_STATE_DIR', TMP_DIR)
os.environ.setdefault('BRAINS_DIR', os.path.join(TMP_DIR, 'brains'))

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from sessions import SessionStore  # noqa: E402
from sessions import loc_brain  # noqa: E402
import main  # noqa: E402

_failures = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        _failures.append(label)


# ============================================================
# 1) loc_brain: one string, a list of aliases, or "no filter"
# ============================================================
LOC_BRAIN_CASES = [
    ('không truyền brain thì KHÔNG lọc', loc_brain(None), ('', [])),
    ('chuỗi rỗng cũng KHÔNG lọc', loc_brain(''), ('', [])),
    ('một chuỗi → so bằng', loc_brain('brain'), ('s.brain = ?', ['brain'])),
]
for label, actual, wanted in LOC_BRAIN_CASES:
    expect(label, actual == wanted)

condition, params = loc_brain(['brain', '/brains/Brain Default'])
expect('danh sách → IN (...)', condition == 's.brain IN (?,?)')
expect('danh sách giữ đủ tham số', params == ['brain', '/brains/Brain Default'])
expect(
    'danh sách bỏ trùng và bỏ rỗng',
    loc_brain(['brain', 'brain', '', None]) == ('s.brain = ?', ['brain']),
)
expect('đổi được tên cột', loc_brain('brain', cot='x.brain')[0] == 'x.brain = ?')


# ============================================================
# 2) _brain_key / _brain_keys
# ============================================================
default_key = main._brain_key('brain')
expect('khoá chuẩn của brain mặc định là đường dẫn tuyệt đối', os.path.isabs(default_key))
expect('tên gọi tắt và đường dẫn cho ra CÙNG một khoá', main._brain_key(default_key) == default_key)

aliases_from_name = main._brain_keys('brain')
expect("bí danh của 'brain' có cả tên gọi tắt", 'brain' in aliases_from_name)
expect("bí danh của 'brain' có cả đường dẫn tuyệt đối", default_key in aliases_from_name)

aliases_from_path = main._brain_keys(default_key)
expect(
    'đi từ ĐƯỜNG DẪN cũng ra đủ bí danh (chiều ngược lại)',
    'brain' in aliases_from_path and default_key in aliases_from_path,
)
expect('không truyền gì thì không lọc', main._brain_keys('') == [])

# Another brain must NOT pick up the "brain" alias: filtering brain A and getting brain B's
# chats would mix two brains, which is far worse than the bug being fixed.
other_brain = os.path.join(TMP_DIR, 'brains', 'Brain Khac')
os.makedirs(other_brain, exist_ok=True)
expect("brain khác KHÔNG mang bí danh 'brain'", 'brain' not in main._brain_keys(other_brain))


# ============================================================
# 3) The real case: Telegram stored a path, the dashboard asks for "brain"
# ============================================================
store = SessionStore(os.path.join(TMP_DIR, 'side.db'))


def sidebar_ids(brain_filter):
    return {session['id'] for session in store.list_sessions(brain=brain_filter)}


# A session from before the fix: Telegram wrote the absolute path.
old_telegram = store.create_session(
    brain=default_key, engine='cli', model='opus', channel='telegram'
)
store.append_message(old_telegram, 'user', 'doanh thu hom nay the nao')

# A new session, created through the real Telegram path.
telegram_state = {
    'cli': None,
    'codex': None,
    'or': None,
    'last': None,
    'sent': set(),
    'brain': None,
}
new_telegram = main._tg_conv_sid(store, telegram_state, default_key, 'cli', 'opus')
store.append_message(new_telegram, 'user', 'chot don gium anh')

# And an ordinary web session.
web_session = store.get_or_create(None, brain=main._brain_key('brain'), engine='cli', model='opus')
store.append_message(web_session, 'user', 'chao Naota')

visible = sidebar_ids(main._brain_keys('brain'))
expect("thanh bên (brain='brain') thấy phiên Telegram CŨ", old_telegram in visible)
expect("thanh bên (brain='brain') thấy phiên Telegram MỚI", new_telegram in visible)
expect('thanh bên vẫn thấy phiên web', web_session in visible)

expect('phiên Telegram mới ghi khoá chuẩn', store.get_session(new_telegram)['brain'] == default_key)
expect(
    'phiên web ghi CÙNG khoá với phiên Telegram',
    store.get_session(web_session)['brain'] == store.get_session(new_telegram)['brain'],
)

# Filtering by one exact string (the old behaviour) still misses them: proof the bug was real.
single_string = sidebar_ids('brain')
expect(
    'bằng chứng lỗi cũ: lọc bằng ĐÚNG một chuỗi thì mất sạch phiên Telegram',
    old_telegram not in single_string and new_telegram not in single_string,
)

# Search follows the same rule; otherwise "not in the sidebar but found by search" would be
# another equally confusing mismatch.
search_hits = {
    row['session_id'] for row in store.search('doanh thu', brain=main._brain_keys('brain'))
}
expect('ô tìm kiếm cũng thấy phiên Telegram cũ', old_telegram in search_hits)

# The other brain stays separate in both directions.
other_session = store.create_session(
    brain=main._brain_key(other_brain), engine='cli', model='opus', channel='telegram'
)
store.append_message(other_session, 'user', 'viec cua brain khac')
expect(
    'lọc brain mặc định KHÔNG kéo theo hội thoại của brain khác',
    other_session not in sidebar_ids(main._brain_keys('brain')),
)
expect(
    'lọc brain khác thì thấy đúng hội thoại của nó',
    sidebar_ids(main._brain_keys(other_brain)) == {other_session},
)

print()
if _failures:
    print('FAILED (%d): %s' % (len(_failures), ', '.join(_failures)))
    sys.exit(1)
print('ALL PASS')
