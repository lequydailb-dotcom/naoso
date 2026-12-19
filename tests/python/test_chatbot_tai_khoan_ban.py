"""The New bot form also shows channels another bot already covers: GET /chatbots -> `tai_khoan_ban`.

    python tests/run.py chatbot_tai_khoan_ban      (offline)

Requirement: picking a channel for a chatbot has to make sense. The form used to hide channels
that already had a bot on duty, so a channel seemed to "vanish" with no explanation. Now they show
greyed out, with the name of the bot holding them (and its brain when it differs from the open
one). The server supplies that list, and two things can go wrong:
  1. `tai_khoan` (free channels, can be ticked) and `tai_khoan_ban` (channels with a bot) must not
     overlap, and together must cover every channel; otherwise one channel appears both tickable
     and locked, or disappears.
  2. There is no brain filter any more (the edit form must see every connected channel): whichever
     brain opens the form sees all connected channels. A free channel of another brain can be
     ticked; a channel with a bot shows locked, carrying `bot_brain` so the UI can name the brain
     that holds it.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile

STATE_DIR = tempfile.mkdtemp(prefix='naota-tkban-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts  # noqa: E402
import chatbot_store  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

failed = []


def check(name, cond, more=''):
    shown = ('  [' + str(more) + ']') if more and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + shown)
    if not cond:
        failed.append(name)


def new_channel(label, external_id, brain='A'):
    account_id, problem = channel_accounts.create_account(
        {
            'channel': 'telegram',
            'token': '1:' + external_id,
            'label': label,
            'external_id': external_id,
            'brain': brain,
        }
    )
    assert account_id, problem
    return account_id


def new_bot(name, brain, account_ids):
    bot_id, problem = chatbot_store.create_bot(
        {
            'name': name,
            'agent_slug': 'tro-ly',
            'brain': brain,
            'agent_brain': brain,
            'account_ids': account_ids,
            'muc_quyen': 'suggest',
        }
    )
    assert bot_id, problem
    return bot_id


FREE = new_channel('Kênh rảnh', 'ranh_bot')
NHI_CHANNEL = new_channel('Kênh của Nhi', 'nhi_bot')
OTHER_BRAIN = new_channel('Kênh brain B', 'khac_bot', brain='B')
UNASSIGNED = new_channel('Kênh chưa gán brain', 'chung_bot', brain='')
HELD_ACROSS = new_channel('Kênh brain A do bot B giữ', 'lan_bot', brain='A')
NHI_BOT = new_bot('Nhi Mai', 'A', NHI_CHANNEL)
# A bot in brain B holding a channel that lives in brain A: mismatched data that really occurs
# (see routes/channels.py).
new_bot('Lan', 'B', HELD_ACROSS)

client = TestClient(main.app)


def form_lists(brain):
    data = client.get('/chatbots', params={'brain': brain}).json()
    return (
        data,
        {row['id'] for row in data['tai_khoan']},
        {row['id']: row for row in data['tai_khoan_ban']},
    )


data_a, tickable, locked = form_lists('A')

check('kênh rảnh của brain A tick được', FREE in tickable, tickable)
check('kênh chưa gán brain hiện ở mọi brain và tick được', UNASSIGNED in tickable)
check(
    'kênh rảnh của brain B cũng hiện ở brain A và tick được',
    OTHER_BRAIN in tickable and OTHER_BRAIN not in locked,
    tickable,
)
check(
    'kênh có bot KHÔNG còn nằm trong danh sách tick được',
    NHI_CHANNEL not in tickable and HELD_ACROSS not in tickable,
)
check(
    'kênh có bot nằm trong danh sách khoá',
    NHI_CHANNEL in locked and HELD_ACROSS in locked,
    list(locked),
)
overlap = tickable & set(locked)
check(
    'CANARY: hai danh sách không giao nhau (không kênh nào vừa tick được vừa khoá)',
    not overlap,
    overlap,
)
nhi_row = locked[NHI_CHANNEL]
check(
    'khoá ghi đúng bot đang giữ',
    (nhi_row['bot_id'], nhi_row['bot_name'], nhi_row['bot_brain']) == (NHI_BOT, 'Nhi Mai', 'A'),
    nhi_row,
)
across_row = locked[HELD_ACROSS]
check(
    'bot giữ kênh nằm ở brain KHÁC thì `bot_brain` nói ra (giao diện ghi tên brain đó)',
    across_row['bot_name'] == 'Lan' and across_row['bot_brain'] == 'B',
    across_row,
)
check(
    'mỗi dòng khoá có đủ trường để vẽ (kênh, nhãn, tên phía nền tảng)',
    all(
        key in nhi_row
        for key in ('id', 'channel', 'label', 'external_id', 'bot_id', 'bot_name', 'bot_brain')
    ),
)
check(
    'TUYỆT ĐỐI không lộ token ra giao diện',
    all(
        'token' not in str(row).lower().replace('token_set', '') for row in data_a['tai_khoan_ban']
    ),
)

_, tickable_b, locked_b = form_lists('B')
check(
    'đứng ở brain B: thấy đúng cùng các kênh như ở brain A (mọi brain thấy mọi kênh)',
    tickable_b == tickable and set(locked_b) == set(locked),
    (tickable_b, set(locked_b)),
)

with open(__file__, encoding='utf-8') as handle:
    check('không dùng em dash trong file này', chr(0x2014) not in handle.read())

if failed:
    print('\nFAIL - test_chatbot_tai_khoan_ban: ' + str(len(failed)) + ' lỗi: ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_chatbot_tai_khoan_ban: tất cả pass')
