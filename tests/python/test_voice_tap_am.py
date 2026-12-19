"""Old noise-skip markers still parse, the prompt stays cautious, and the focus wiring holds."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tapam-'))

import voice_brain as vb  # noqa: E402
import sessions  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def read_repo(*parts):
    return ROOT.joinpath(*parts).read_text(encoding='utf-8')


def speakable(text, final):
    """The pieces split_speakable would send to the speaker from the start of `text`."""
    return vb.split_speakable(text, 0, final)[0]


# ---- the NAOTA_BO_QUA marker parser ----
check(
    'skip marker: the reason after the colon comes back',
    vb.parse_bo_qua('NAOTA_BO_QUA: tiếng TV trong phòng') == 'tiếng TV trong phòng',
)
check(
    'a reply with no skip marker gives None',
    vb.parse_bo_qua('NAOTA_NGHE: xin chào\nChào anh, em nghe đây.') is None,
)
# An empty reason is still a skip: the line itself is the decision. It comes back as "" rather
# than None, so callers must test `is not None`; a truthiness test lets the noise into the chat.
check(
    'an empty reason still means skip ("" rather than None)', vb.parse_bo_qua('NAOTA_BO_QUA:') == ''
)
check(
    'the marker is found on a later line too',
    vb.parse_bo_qua('NAOTA_NGHE: abc\nNAOTA_BO_QUA: hai người nói chuyện')
    == 'hai người nói chuyện',
)
check(
    'the marker in the middle of a sentence does not count',
    vb.parse_bo_qua('anh bảo NAOTA_BO_QUA: gì cơ') is None,
)
check('BO_QUA_MARKER is listed in MARKERS', vb.BO_QUA_MARKER in vb.MARKERS)

# ---- the skip line never reaches the speaker ----
check('final text: the skip line is not spoken', speakable('NAOTA_BO_QUA: tiếng TV', True) == [])
check('streaming: a half marker is held back, not spoken', speakable('NAOTA_BO', False) == [])
check(
    'a normal line before the skip line is the only thing spoken',
    speakable('Ừ.\nNAOTA_BO_QUA: tiếng TV\n', True) == ['Ừ.\n'],
)

# Text by itself cannot tell who is talking. Old markers are still parsed and silenced, but the
# model is no longer allowed to throw away speech the user really said.
check('the prompt tells the model not to guess at noise', 'Không đoán tiếng TV' in vb.SYSTEM_PROMPT)
check(
    'the per-turn note guards brains still on the old prompt',
    vb.BO_QUA_MARKER in vb.GHI_CHU_TAT_LOC and 'không cắt bỏ' in vb.GHI_CHU_TAT_LOC,
)
for old_value in (None, False, True):
    loaded = vb.config_from_settings({'voice': {'loc_tap_am': old_value}})
    check(
        f'old loc_tap_am={old_value} never turns model noise deletion on',
        loaded['loc_tap_am'] is False,
    )

# ---- removing the last message from the session store ----
db_path = os.path.join(tempfile.mkdtemp(prefix='naota-tapam-db-'), 'sessions.db')
store = sessions.SessionStore(db_path)
session_id = store.get_or_create(None, brain='brain', engine='cli', model='')
for role, text in (('user', 'câu thật'), ('assistant', 'trả lời'), ('user', 'tiếng TV lải nhải')):
    store.append_message(session_id, role, text)
check(
    'the last message is removed when the role matches',
    store.pop_last_message(session_id, 'user') is True,
)
remaining = [(item['role'], item['content']) for item in store.get_messages(session_id)]
check(
    'only the noise message is gone', remaining == [('user', 'câu thật'), ('assistant', 'trả lời')]
)
# msg_count has to drop as well; otherwise History shows more messages than exist, and a call
# made of one noise turn would list "1 tin" while being empty.
check('msg_count goes down with it', store.get_session(session_id)['msg_count'] == 2)
# When the assistant already answered, the last message is its reply and must survive.
check('a role mismatch removes nothing', store.pop_last_message(session_id, 'user') is False)
check('the store is untouched after the miss', len(store.get_messages(session_id)) == 2)
check(
    'an unknown session does not raise',
    store.pop_last_message('khong-co-phien-nay', 'user') is False,
)

# ---- wiring in main.py ----
MAIN = (SERVER / 'main.py').read_text(encoding='utf-8')
# This trap bit twice (locale, Voice V2): POST /settings allows keys one by one, so a new switch
# missing from this list shows "saved" and is gone after a reload.
SETTINGS_SWITCHES = 'for switch in ("live_proactive", "loc_tap_am", "focus_mode"):'
check('POST /settings accepts loc_tap_am', SETTINGS_SWITCHES in MAIN)
check('POST /settings accepts focus_mode', SETTINGS_SWITCHES in MAIN)
check(
    'focus is on by default, apart from the retired text filter',
    'focus_mode=voice_cfg.get("focus_mode") is not False' in MAIN,
)
# The ban on deleting speech is run against the real handler and SQLite in test_voice_turn_integrity.
check('the guard note goes out on every turn', 'voice_brain.GHI_CHU_TAT_LOC' in MAIN)

# ---- per-turn length cap and the browser side ----
VOICE_JS = read_repo('dashboard', 'voice.js')
check('voice.js caps how long one turn may run', 'TRAN_LUOT_MS' in VOICE_JS)
check(
    'over the cap the turn ends right away instead of re-arming',
    'if (Date.now() - this._batDauLuot >= NaotaVoice.TRAN_LUOT_MS) return this.stopListening();'
    in VOICE_JS,
)
APP_JS = read_repo('dashboard', 'app.js')
# Removing the bubble and the stale raw-text guard are covered by test_voice_app_session.js.
check(
    'app.js shows a short passing note for a skipped turn',
    "flashNote(window.t('app.tap_am_bo_qua'))" in APP_JS,
)
CONSOLE_JS = read_repo('dashboard', 'console.js')
INDEX_HTML = read_repo('dashboard', 'index.html')
# The Focus switch is gone: 30 seconds of silence drops Live and speaking reconnects. The server
# still accepts the old focus_mode key from old clients, but Settings no longer sends it.
check(
    'Settings has no Focus toggle any more',
    'id="vcFocus"' not in INDEX_HTML and 'vcFocus' not in CONSOLE_JS,
)
check('Settings no longer saves focus_mode', 'focus_mode' not in CONSOLE_JS)

print()
if failures:
    print(f'{len(failures)} phép thử đỏ: ' + ', '.join(failures))
    raise SystemExit(1)
print('Tất cả xanh.')
