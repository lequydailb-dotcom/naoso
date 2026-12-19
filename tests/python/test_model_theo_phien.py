"""Models pinned PER chat session: a session remembers the last model the user
switched to inside it.

    python tests/run.py model_theo_phien     (NO network)

The request (two rounds): the model used to be strictly GLOBAL; switching it in
another tab or session changed the open session's model too, because every
session read the same settings.json. Round 1: switching the model INSIDE a session
pins it to that session only (columns pinned_provider/pinned_model in the sessions
table). Round 2 (stamped from the first message): EVERY dashboard session is
stamped with the running model on its very first turn, so an old chat is never
dragged along by the shared default again, even if nobody ever switched by hand.
Only sessions with no turn yet (and Telegram sessions) still follow the default.

Traps avoided that the test has to pin down:
- Do NOT reuse the existing engine/model columns: they log the last turn and get_or_create
  overwrites them EVERY turn. Mixing the two would make a session "pin itself" right after
  its first message.
- A broken pin (provider key removed / provider gone) must fall back to the shared default,
  never kill the chat turn."""

from _paths import ROOT, SERVER  # noqa: E402,F401
import re
import sys
import tempfile
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


from sessions import SessionStore  # noqa: E402
import main  # noqa: E402


def pin_of(row):
    return row['pinned_provider'], row['pinned_model']


GROQ_PIN = ('groq', 'qwen3-32b')
DEFAULT = ('anthropic-cli', 'opus')

with tempfile.TemporaryDirectory() as tmp_dir:
    store = SessionStore(db_path=Path(tmp_dir) / 'conv.db')

    # ---- 1. Pinning and unpinning in storage ----
    session_id = store.create_session(brain='brain-a')
    expect(
        'phiên mới KHÔNG có ghim (theo mặc định chung)',
        not (store.get_session(session_id) or {}).get('pinned_provider'),
    )

    expect('ghim được model cho phiên', store.set_pinned_model(session_id, *GROQ_PIN))
    expect('CANARY: ghim nằm trong row phiên', pin_of(store.get_session(session_id)) == GROQ_PIN)

    # get_or_create runs EVERY chat turn and must not wipe the pin; that is exactly why the
    # engine/model columns are not reused.
    store.get_or_create(session_id, brain='brain-a', engine='cli', model='opus')
    row = store.get_session(session_id)
    expect('CANARY: get_or_create mỗi lượt KHÔNG đè mất ghim', pin_of(row) == GROQ_PIN)
    expect(
        'cột engine/model vẫn là nhật ký lượt cuối như cũ',
        (row['engine'], row['model']) == ('cli', 'opus'),
    )

    expect('gỡ ghim bằng provider rỗng', store.set_pinned_model(session_id, '', 'gi-do'))
    expect(
        'gỡ là gỡ CẢ CẶP (model mồ côi không định tuyến được)',
        pin_of(store.get_session(session_id)) == (None, None),
    )

    # A session that does not exist yet: with a brain the row is created (the user switched
    # model before the first message).
    expect(
        'phiên chưa tồn tại + không brain → False',
        not store.set_pinned_model('chua-co', 'groq', 'm'),
    )
    expect(
        'phiên chưa tồn tại + có brain → tự tạo hàng rồi ghim',
        store.set_pinned_model('chua-co', 'groq', 'm', brain='brain-a'),
    )
    expect(
        'hàng tự tạo mang đúng brain',
        (store.get_session('chua-co') or {}).get('brain') == 'brain-a',
    )

    expect(
        'list_sessions trả kèm cột ghim (UI vẽ badge được)',
        any('pinned_provider' in listed for listed in store.list_sessions(limit=10)),
    )

    # ---- 2. Routing by session ----
    MODEL_CONFIG = {
        'main': {'provider': DEFAULT[0], 'model': DEFAULT[1]},
        'groq_api_key': 'gsk_test',
        'openrouter_key': '',
    }

    def route(pinned_provider=None, pinned_model=None):
        pin = {}
        if pinned_provider:
            pin = {'pinned_provider': pinned_provider, 'pinned_model': pinned_model}
        return main._chat_provider_for_session(MODEL_CONFIG, pin)

    provider, kind, key, model = route()
    expect('không ghim → y hệt mặc định chung', (provider, model) == DEFAULT)

    provider, kind, key, model = route(*GROQ_PIN)
    expect(
        'CANARY: phiên ghim groq thì lượt chat đi groq, mặc định chung kệ nó',
        (provider, kind, key, model) == ('groq', 'api', 'gsk_test', 'qwen3-32b'),
    )

    provider, _, _, model = route('openrouter', 'x/y')
    expect(
        'ghim provider api mà key ĐÃ BỊ GỠ → rơi về mặc định chung, không chết lượt',
        (provider, model) == DEFAULT,
    )

    provider, _, _, _ = route('provider-ma', 'm')
    expect('ghim provider không tồn tại → rơi về mặc định chung', provider == DEFAULT[0])

# ---- 3. Wiring checked against the source ----
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
expect(
    'CANARY: _do_turn định tuyến theo phiên (chỗ thật sự quyết định engine)',
    '_chat_provider_for_session(t.mcfg, t.row)' in main_src,
)
expect(
    'vòng nhận WS suy engine_label từ provider hiệu lực của phiên',
    '_chat_provider_for_session(mcfg, session_row)' in main_src,
)
expect('có endpoint ghim model theo phiên', '/sessions/{session_id}/model' in main_src)
expect('endpoint meta nhẹ cho model bar', '/sessions/{session_id}/meta' in main_src)

# A broken pin must be REPORTED honestly: meta hands the UI a pin_ok flag, while during a chat
# turn the stamping below replaces a broken pin with the model really running.
expect('meta trả cờ pin_ok (ghim còn chạy được không)', '"pin_ok"' in main_src)

# STAMPING from the first message (round 2): every dashboard turn makes sure the session pin
# equals the model really running. New or unpinned sessions get stamped on their first turn,
# so changing the shared default NEVER flips a chat in progress; a broken pin is replaced by
# the real model; a healthy pin is a no-op (no DB write every turn). The decision moved into
# `_pin_to_stamp`, which also keeps a resting pin (test_pin_survives_fallback).
expect(
    'CANARY: vòng WS đóng dấu model đang chạy cho phiên',
    'pin_stamp = _pin_to_stamp(mcfg, session_row, prov, api_model)' in main_src
    and 'store.set_pinned_model(conv_sid, *pin_stamp)' in main_src,
)
healthy_pin_stamp = main._pin_to_stamp(
    {'main': {'provider': 'groq', 'model': 'm'}, 'groq_api_key': 'k'},
    {'pinned_provider': 'groq', 'pinned_model': 'm'},
    'groq',
    'm',
)
expect(
    'đóng dấu chỉ ghi khi LỆCH (ghim lành không bị ghi lại mỗi lượt)',
    healthy_pin_stamp is None,
)

picker_js = (ROOT / 'dashboard' / 'model-picker.js').read_text(encoding='utf-8')
expect(
    'model bar: đổi model trong phiên là ghim cho phiên',
    "await postForm(chatUrl(chatId, '/model'), {" in picker_js and picker_js.count('postChatModel(') >= 2,
)
expect('model bar: vẽ lại khi đổi phiên', 'naota:sessions-changed' in picker_js)
expect('model bar: chat trống chọn model xong mint id là ghim theo', 'claimPending' in picker_js)
expect(
    'model bar: ghim hỏng hiện đúng trạng thái, không nói dối',
    'pin_ok === false' in picker_js and 'ghim hỏng' in picker_js,
)
expect(
    'model bar: gửi tin là biết phiên vừa được đóng dấu (noteStamped)',
    'noteStamped' in picker_js,
)

app_js = (ROOT / 'dashboard' / 'app.js').read_text(encoding='utf-8')
# Called with the chat id of the turn being sent, right after the turn is marked running.
_sent = re.search(r'turns\[(\w+)\] = \{[^}]*running: true[\s\S]{0,800}?noteStamped\(\1\)', app_js)
expect('app.js gọi noteStamped lúc gửi tin', _sent is not None)

if failed_labels:
    print(f'\nFAIL {len(failed_labels)} muc: ' + ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_model_theo_phien: tat ca pass')
