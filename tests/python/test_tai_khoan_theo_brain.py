"""Mỗi tài khoản bot gắn với một brain: mở brain nào thì chỉ thấy tài khoản của brain ấy.

    python tests/run.py tai_khoan_theo_brain      (KHÔNG mạng)

Nhu cầu: đang ở brain nào thì tab Tài khoản bot chỉ liệt kê các kênh brain đó đã nối. Đây là
nấc đầu của việc lớn hơn: chia quyền giữ tài khoản theo brain / agent / skill / workflow /
chatbot, làm nền cho bản nhiều người dùng sau này.

Ngày trước tài khoản kênh dùng chung cho cả máy (bản ghi không có trường brain), tab vì thế
trộn tài khoản của mọi brain. Nay bản ghi có thêm trường `brain`. Bốn luật dưới đây mà sai thì
hỏng không báo lỗi gì:

  1. Tạo ở brain nào thì tài khoản thuộc brain đó.
  2. Tài khoản chưa có brain thì hiện ở MỌI brain; nếu giấu đi, token thật vẫn sống mà không
     còn màn hình nào để xoá hay gắn lại.
  3. Bot giữ tài khoản nào thì tài khoản theo brain của bot. Form bot liệt kê kênh của mọi brain
     (form sửa phải thấy hết kênh đã nối), nên tick kênh của brain khác chính là chuyển kênh
     sang brain của bot: hộp thư và tab Tài khoản bot đi theo bot đang trả lời. Sửa bot mà không
     thêm kênh mới thì brain của các kênh cũ giữ nguyên.
  4. Gọi không kèm brain (mã nội bộ, poller) thì vẫn nhận đủ mọi tài khoản như trước.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tkbrain-'))
os.environ.setdefault('BRAINS_DIR', tempfile.mkdtemp(prefix='naota-tkbrains-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import channel_accounts as accounts  # noqa: E402
import chatbot_store as bots  # noqa: E402

failed = []

SHOP, DISCIPLINE, SHOP_BOT_BRAIN = '/n/Shop', '/n/Kyluat', '/n/Brain-Khac'


def check(label, passed, extra=''):
    shown = f'  [{extra}]' if extra and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failed.append(label)


def labels(brain=None):
    """Sorted labels of the accounts visible from `brain` (None means no brain filter at all)."""
    found = accounts.list_accounts() if brain is None else accounts.list_accounts(brain=brain)
    return sorted(entry['label'] for entry in found)


def brain_of(account_id):
    return accounts.get_account(account_id).get('brain')


def telegram(token, label, brain=None):
    payload = dict(channel='telegram', token=token, label=label)
    if brain is not None:
        payload['brain'] = brain
    return accounts.create_account(payload)


# 1. An account belongs to the brain it was created in.
shop_id, error = telegram('1:shop', 'Shop', SHOP)
check('tạo tài khoản kèm brain', bool(shop_id) and not error, error)
discipline_id = telegram('2:kl', 'Kỷ luật', DISCIPLINE)[0]
floating_id = telegram('3:ll', 'Lơ lửng')[0]

record = accounts.get_account(shop_id)
check('brain lưu đúng vào bản ghi', record.get('brain') == SHOP, record)
record = accounts.get_account(floating_id)
check(
    'không truyền brain thì để RỖNG, không đoán đại một brain nào',
    record.get('brain') == '',
    record,
)

# 2. Filtering: the brain's own accounts plus the ones nobody owns.
seen = labels(SHOP)
check(
    'ở brain Shop thấy tài khoản của Shop, KHÔNG thấy của Kỷ luật',
    seen == ['Lơ lửng', 'Shop'],
    seen,
)
seen = labels(DISCIPLINE)
check('ở brain Kỷ luật thấy của Kỷ luật, KHÔNG thấy của Shop', seen == ['Kỷ luật', 'Lơ lửng'], seen)
everywhere = all('Lơ lửng' in labels(brain) for brain in (SHOP, '/n/Brain-La'))
check('tài khoản chưa gán brain hiện ở MỌI brain (không có token nào tàng hình)', everywhere)
seen = labels()
check(
    'không truyền brain thì trả HẾT (mã nội bộ, poller dựa vào đó)',
    seen == ['Kỷ luật', 'Lơ lửng', 'Shop'],
    seen,
)
check('lọc brain vẫn cộng dồn với lọc kênh', accounts.list_accounts('zalo-bot', brain=SHOP) == [])

# 3. A bot that takes an account hands it the bot's brain.
first_bot, error = bots.create_bot(
    dict(name='Bot Lơ Lửng', agent_slug='ag', brain=DISCIPLINE, account_ids=floating_id)
)
check('tạo bot ôm tài khoản chưa có chủ', bool(first_bot) and not error, error)
check(
    'tài khoản nhận brain của bot vừa ôm nó',
    brain_of(floating_id) == DISCIPLINE,
    accounts.get_account(floating_id),
)
seen = labels(SHOP)
check('nhận chủ xong thì brain khác KHÔNG còn thấy nó nữa', 'Lơ lửng' not in seen, seen)

# Ticking another brain's channel in the bot form moves that channel to the bot's brain;
# otherwise the bot's inbox would hide the chats it answers (keys_of_other_brains filters by
# the channel's brain).
shop_bot, error = bots.create_bot(
    dict(name='Bot Shop', agent_slug='ag', brain=SHOP_BOT_BRAIN, account_ids=shop_id)
)
check('tạo bot thứ hai', bool(shop_bot) and not error, error)
check(
    'tick kênh của brain khác vào bot thì kênh sang brain của bot',
    brain_of(shop_id) == SHOP_BOT_BRAIN,
    accounts.get_account(shop_id),
)
accounts.update_account(shop_id, {'brain': SHOP})


def edit_bot(changes):
    """Update the second bot and report (saved, error, Shop account untouched)."""
    saved, problem = bots.update_bot(shop_bot, changes)
    return saved, problem, brain_of(shop_id) == SHOP


saved, error, untouched = edit_bot({'name': 'Bot Shop 2'})
check(
    'sửa bot mà không thêm kênh mới thì KHÔNG đụng tới brain của kênh đã có',
    saved and untouched,
    (error, accounts.get_account(shop_id)),
)
saved, error, untouched = edit_bot({'account_ids': [shop_id]})
check(
    'lưu lại đúng danh sách kênh cũ cũng KHÔNG đụng tới brain của kênh',
    saved and untouched,
    (error, accounts.get_account(shop_id)),
)
fresh_id = telegram('999:moi', 'Kênh mới', SHOP)[0]
saved, error, untouched = edit_bot({'account_ids': [shop_id, fresh_id]})
check(
    'sửa bot thêm một kênh của brain khác thì chỉ kênh MỚI sang brain của bot',
    saved and brain_of(fresh_id) == SHOP_BOT_BRAIN and untouched,
    (error, accounts.get_account(fresh_id), accounts.get_account(shop_id)),
)
bots.update_bot(shop_bot, {'account_ids': [shop_id]})
accounts.delete_account(fresh_id)
bots.delete_bot(shop_bot)

# 4. Moving an account by hand, then releasing it.
moved, error = accounts.update_account(shop_id, {'brain': DISCIPLINE})
check('chuyển tài khoản sang brain khác', moved and brain_of(shop_id) == DISCIPLINE, error)
released = accounts.update_account(shop_id, {'brain': ''})[0]
check('gỡ chủ thì quay lại hiện ở mọi brain', released and 'Shop' in labels('/n/Mot-Brain-Bat-Ky'))
renamed = accounts.update_account(shop_id, {'label': 'Shop 2'})[0]
check('sửa nhãn mà KHÔNG gửi brain thì không đụng tới brain', renamed and brain_of(shop_id) == '')

# 5. Migrating records written before the brain field existed.
stored = json.loads(accounts.STORE_PATH.read_text(encoding='utf-8'))
for entry in stored['accounts']:
    entry.pop('brain', None)
accounts.STORE_PATH.write_text(json.dumps(stored, ensure_ascii=False), encoding='utf-8')


def guess_from_bots(account_id):
    return '/n/Suy-Ra' if account_id == discipline_id else ''


filled = accounts.dien_brain_con_thieu(guess_from_bots)
check('di trú điền brain cho mọi bản ghi cũ', filled == 3, filled)
check('suy được từ bot thì lấy đúng brain đó', brain_of(discipline_id) == '/n/Suy-Ra')
check('không suy được thì để RỖNG chứ không đoán vào brain mặc định', brain_of(shop_id) == '')
second_pass = accounts.dien_brain_con_thieu(lambda _id: '/n/X')
check('chạy lại di trú lần hai thì không còn gì để điền', second_pass == 0)

# 6. Architecture canaries: the wiring in the routes and in main.py.
channels_src = (SERVER / 'routes' / 'channels.py').read_text(encoding='utf-8')
main_src = (SERVER / 'main.py').read_text(encoding='utf-8')
for label, passed in (
    (
        'CANARY: route /channels/accounts nhận brain và cờ tat_ca',
        "async def channels_accounts(channel: str = '', brain: str = '', tat_ca: str = '')"
        in channels_src,
    ),
    (
        'CANARY: Zalo cá nhân (kind=account) KHÔNG bị lọc mất theo brain',
        "'brain': '',  # a Connections-page sign-in belongs to no brain" in channels_src,
    ),
    (
        'CANARY: form bot cho chọn kênh của MỌI brain, không lọc theo brain đang mở',
        'channel_accounts.list_accounts(brain=loc)' not in main_src,
    ),
    ('CANARY: di trú chạy lúc khởi động', 'channel_accounts.dien_brain_con_thieu(' in main_src),
):
    check(label, passed)

if failed:
    print('\nTHAT BAI ' + str(len(failed)) + ': ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_tai_khoan_theo_brain: tat ca pass')
