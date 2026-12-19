"""Tìm hội thoại trong Hòm thư bot bằng số điện thoại.

    python tests/run.py hoi_thoai_tim_sdt      (KHÔNG mạng, Zalo giả)

Chủ shop muốn gõ số điện thoại là ra cuộc chat, giống ô tìm của Zalo. Tin Zalo lại không chứa số
của người bên kia, nên kho phải tự nhớ số và hỏi Zalo khi chưa biết:
  1. Số được đưa về một dạng (0912..., 84912..., +84 912 345 678); số gõ chưa hết không tính là đủ.
  2. Kho cũ được bổ sung cột `phone` mà không mất dữ liệu.
  3. Ô tìm khớp số đã lưu ở cả dạng 0 và 84, kể cả id chat của kênh dùng số làm id (WhatsApp).
  4. Gõ đủ một số kho chưa có: hỏi Zalo (`friend find`), gắn số cho khách, cuộc chat hiện ra;
     người chưa nhắn bao giờ thì báo "chưa có cuộc chat"; không có Zalo thì nói rõ. Kết quả được
     nhớ để khỏi hỏi lại, và số lần hỏi có giới hạn.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-htsdt-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations  # noqa: E402
import zalo_cli  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
import zalo_phone_lookup as zpl  # noqa: E402

failed = []


def expect(label, passed, shown=''):
    tail = '  [' + str(shown) + ']' if shown and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


if STATE_DIR not in str(conversations.DB_PATH):
    print(f'FAIL kho không nằm trong thư mục tạm: {conversations.DB_PATH}. DỪNG.')
    sys.exit(1)

# 1. Normalising a phone number.
normalise = conversations.chuan_hoa_sdt
expect('0912345678 giữ nguyên', normalise('0912345678') == '0912345678')
expect('84912345678 về dạng 0', normalise('84912345678') == '0912345678')
expect('+84 912 345 678 về dạng 0', normalise('+84 912 345 678') == '0912345678')
expect(
    '0912.345.678 và 0912-345-678 cũng nhận',
    normalise('0912.345.678') == normalise('0912-345-678') == '0912345678',
)
expect(
    'số gõ dở không phải số đầy đủ',
    all(normalise(partial) == '' for partial in ('091234567', '849123456', '8491234567')),
)
expect(
    'chữ, số bàn (02...), số thừa chữ số: không nhận',
    all(normalise(bad) == '' for bad in ('Lan 0912345678', '0243456789', '09123456789', '')),
)
expect('dạng 84 cho Zalo', conversations.sdt_84('0912 345 678') == '84912345678')
variants = conversations.bien_the_sdt
expect('biến thể tìm: dãy 0 thêm dạng 84', variants('0912 345') == ['0912345', '84912345'])
expect('biến thể tìm: dãy 84 thêm dạng 0', variants('+84912') == ['84912', '0912'])
expect(
    'chữ thường và dãy quá ngắn không tìm vào cột số',
    variants('Lan') == [] and variants('091') == [] and variants('a0912345') == [],
)

# 2. An older store gains the phone column.
legacy_path = Path(STATE_DIR) / 'kho-cu.db'
legacy = sqlite3.connect(str(legacy_path))
# The base schema has no phone column; only the upgrade step (_nang_cap) adds it.
legacy.executescript(conversations._SCHEMA)
legacy.execute(
    'INSERT INTO customers(channel_account_id, external_user_id, name, created_at, updated_at) '
    "VALUES('x:1','u','Cũ',1,1)"
)
legacy.commit()
legacy.close()
live_path = conversations.DB_PATH
conversations.DB_PATH = legacy_path
try:
    columns = {
        info[1] for info in conversations._conn().execute('PRAGMA table_info(customers)').fetchall()
    }
    old_row = conversations._conn().execute('SELECT name, phone FROM customers').fetchone()
    expect('kho cũ có thêm cột phone', 'phone' in columns, columns)
    expect(
        'dữ liệu cũ còn nguyên, số rỗng',
        old_row and old_row['name'] == 'Cũ' and old_row['phone'] == '',
        old_row and dict(old_row),
    )
finally:
    conversations.close()
    conversations.DB_PATH = live_path


# 3. Searching numbers that are already stored.
def private_message(channel, account, chat, sender, text, name=''):
    return conversations.ghi_su_kien(
        {
            'channel': channel,
            'account_id': account,
            'account_name': 'Nick ' + account,
            'external_chat_id': chat,
            'chat_type': 'private',
            'sender_type': sender,
            'sender_id': chat if sender == 'customer' else '',
            'sender_name': name,
            'text': text,
        }
    )


def found(query, **filters):
    return {row['id'] for row in conversations.danh_sach(q=query, **filters)}


lan = private_message('zalo_personal', 'zp1', 'uid_lan', 'customer', 'chị hỏi giá nước mắm', 'Lan')
lan_chat = lan['conversation_id']
lan_customer = lan['customer_id']
whatsapp = private_message('whatsapp', 'wa1', '84987654321', 'customer', 'hello', 'Mai')
expect('(chuẩn bị) hai cuộc chat', lan['ok'] and whatsapp['ok'])

expect('chưa có số thì tìm số không ra Lan', lan_chat not in found('0912345678'))
attached = conversations.gan_sdt_khach('zalo_personal', 'zp1', 'uid_lan', '84 912 345 678', 'Lan')
expect('gắn số cho khách đã có', attached == lan_customer)
expect('tìm đủ số dạng 0 ra Lan', lan_chat in found('0912345678'))
expect('tìm dạng 84 cũng ra', lan_chat in found('84912345678'))
expect('tìm một phần số (đuôi) cũng ra', lan_chat in found('345 678'))
expect(
    'hàng danh sách mang số của khách',
    conversations.danh_sach(q='0912345678')[0]['customer_phone'] == '0912345678',
)
expect(
    'WhatsApp lấy số làm id: gõ dạng 0 vẫn ra', whatsapp['conversation_id'] in found('0987654321')
)
expect('tìm chữ vẫn như cũ', found('nước mắm') == {lan_chat})
expect(
    'trang Khách cũng tìm theo số',
    [row['id'] for row in conversations.danh_sach_khach(q='0912 345 678')] == [lan_customer],
)

# The owner wrote first and the customer never answered, so there is no customer yet. Attaching
# a number creates one and links it to the chat.
owner_only = private_message('zalo_personal', 'zp1', 'uid_hoa', 'human', 'chào chị Hoa')
expect('(chuẩn bị) cuộc chat chưa có khách', owner_only['customer_id'] is None)
attached = conversations.gan_sdt_khach('zalo_personal', 'zp1', 'uid_hoa', '0901112223', 'Hoa')
expect(
    'gắn số tạo khách và nối vào cuộc chat',
    attached and conversations.chi_tiet(owner_only['conversation_id'])['customer_id'] == attached,
)
expect('rồi tìm số ra cuộc chat đó', owner_only['conversation_id'] in found('0901112223'))
expect(
    'không có khách lẫn cuộc chat thì không tạo gì',
    conversations.gan_sdt_khach('zalo_personal', 'zp1', 'uid_la', '0933333333') is None,
)
expect(
    'số không hợp lệ thì không gắn',
    conversations.gan_sdt_khach('zalo_personal', 'zp1', 'uid_lan', '123') is None,
)

# 4. Asking Zalo, through a fake CLI.
ZALO_ACCOUNTS = [{'id': 'zp1', 'label': 'Zalo Shop', 'env': {'HOME': STATE_DIR}}]
zc._ket_noi = lambda: ZALO_ACCOUNTS
cli_calls = []
cli_answers = {}


async def fake_run_cli(sess, command, positionals=None, options=None, timeout=0):
    cli_calls.append((sess.get('home'), list(command), list(positionals or [])))
    number = (positionals or [''])[0]
    missing = (False, None, f'No Zalo user found for "{number}". User may not exist')
    return cli_answers.get(number, missing)


zalo_cli.run_cli = fake_run_cli


def lookup(number, **kwargs):
    return asyncio.run(zpl.lookup(number, **kwargs))


# Someone who never wrote in: Zalo knows the number, the store has no chat for them.
cli_answers['84977777777'] = (True, {'uid': 'uid_moi', 'display_name': 'Chị Ngọc'}, '')
answer = lookup('0977777777')
expect(
    'hỏi Zalo đúng lệnh friend find, số dạng 84, trong phiên của tài khoản',
    cli_calls == [(STATE_DIR, ['friend', 'find'], ['84977777777'])],
    cli_calls,
)
hit = answer['results'][0]
expect(
    'biết số là Zalo của ai',
    answer['phone'] == '0977777777'
    and (hit['uid'], hit['name'], hit['account_id'], hit['account_label'])
    == ('uid_moi', 'Chị Ngọc', 'zalo_personal:zp1', 'Zalo Shop'),
    answer,
)
cli_calls.clear()
answer = lookup('0977 777 777')
expect(
    'hỏi lại cùng số: dùng kết quả đã nhớ, không gọi Zalo',
    cli_calls == [] and answer['results'][0]['cached'],
    cli_calls,
)
expect(
    'chữ không phải số đầy đủ thì không hỏi',
    lookup('09777') == {'phone': '', 'results': []} and not cli_calls,
)
expect(
    'lọc theo tài khoản kênh khác thì không hỏi Zalo',
    lookup('0977777777', account_id='whatsapp:wa1')['results'] == [],
)

# No Zalo account behind the number: the negative answer is remembered too.
cli_calls.clear()
answer = lookup('0966666666')
expect(
    'không có Zalo: không uid, không lỗi',
    answer['results'][0]['uid'] == '' and answer['results'][0]['error'] == '',
    answer,
)
lookup('0966666666')
expect('kết quả âm cũng được nhớ', len(cli_calls) == 1, cli_calls)
expect(
    'kết quả âm hết hạn sau một ngày',
    zpl._cached('zp1', '0966666666', time.time() + zpl.NEG_TTL + 5) is None,
)

# Any other failure (a broken Zalo session) is reported and only kept briefly.
cli_answers['84955555555'] = (False, None, 'Find user failed: Not logged in')
answer = lookup('0955555555')
expect('lỗi khác thì báo đúng lỗi', 'Not logged in' in answer['results'][0]['error'], answer)

# The hourly cap on live lookups.
zpl._live[:] = [time.time()] * zpl.MAX_LIVE_PER_HOUR
cli_calls.clear()
answer = lookup('0944444444')
expect(
    'quá trần mỗi giờ: không gọi Zalo, báo rõ',
    cli_calls == [] and 'giới hạn' in answer['results'][0]['error'],
    answer,
)
expect(
    'lỗi quá trần không bị nhớ (hết giờ là hỏi được)',
    zpl._cached('zp1', '0944444444', time.time()) is None,
)
zpl._live.clear()

# friend find sometimes wraps its answer as {data: {...}}.
expect(
    'đọc được kết quả bọc data',
    zpl.parse_find({'data': {'uid': 'u9', 'zaloName': 'Tú'}}) == ('u9', 'Tú'),
)
expect('không có uid thì rỗng', zpl.parse_find({'error': 1}) == ('', ''))

# 5. The /conversations endpoint.
from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402

client = TestClient(main.app)


def search(**query):
    return client.get('/conversations', params=query).json()


def row_ids(body):
    return [row['id'] for row in body['items']]


# Lan has written before, but the store does not know her new number: Zalo returns her uid, the
# number is attached and her chat shows up.
cli_answers['84922222222'] = (True, {'uid': 'uid_lan', 'display_name': 'Lan'}, '')
cli_calls.clear()
body = search(q='0922 222 222')
expect(
    'gõ đủ số chưa biết: hỏi Zalo rồi hiện cuộc chat của Lan',
    row_ids(body) == [lan_chat] and len(cli_calls) == 1,
    (body.get('items'), cli_calls),
)
hint = body['phone_lookup']['results'][0]
expect('phone_lookup báo có cuộc chat và đang hiện', hint['has_chat'] and hint['shown'], hint)
cli_calls.clear()
body = search(q='0922222222')
expect(
    'lần sau khớp ngay trong kho, không hỏi Zalo',
    body['phone_lookup'] is None and cli_calls == [] and row_ids(body) == [lan_chat],
    (body.get('phone_lookup'), cli_calls),
)
body = search(q='0977777777')
hint = body['phone_lookup']['results'][0]
expect(
    'người chưa từng nhắn: danh sách trống, báo tên và chưa có chat',
    body['items'] == [] and hint['name'] == 'Chị Ngọc' and not hint['has_chat'],
    body,
)
body = search(q='0912345678', account_id='whatsapp:wa1')
expect('lọc theo tài khoản WhatsApp: không hỏi Zalo', body['phone_lookup'] is None)
cli_calls.clear()
body = search(q='nước mắm')
expect('tìm chữ không đụng tới Zalo', body['phone_lookup'] is None and cli_calls == [])

# 6. The page.
page_js = (ROOT / 'dashboard' / 'conversations.js').read_text(encoding='utf-8')
expect(
    'ô tìm có dòng báo kết quả hỏi Zalo',
    'class="ht-sdt"' in page_js and 'function drawPhoneHint(' in page_js,
)
expect('kết quả cũ không đè kết quả mới khi gõ tiếp', 'if (askedQuery !== _q) return;' in page_js)
expect('luật nhận số của giao diện khớp server', '84[35789]\\d{8}|0[35789]\\d{8}' in page_js)
import json  # noqa: E402

HINT_KEYS = ('sdt_dang_tim', 'sdt_chua_chat', 'sdt_bi_loc', 'sdt_khong_co', 'sdt_loi', 'sdt_nguoi')
SEARCH_WORD = {'vi': 'số điện thoại', 'en': 'phone'}
for lang, word in SEARCH_WORD.items():
    strings = json.loads((ROOT / 'dashboard' / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
    expect(f'{lang}: đủ chữ', all(strings.get('ht.' + key) for key in HINT_KEYS))
    expect(f'{lang}: ô tìm nhắc tìm được theo số', word in strings['ht.tim_ph'])
stylesheet = (ROOT / 'dashboard' / 'console.css').read_text(encoding='utf-8')
HINT_RULE = (
    '.ht-sdt { margin: 0 4px 6px; padding: 8px 10px; border-radius: 9px; '
    'background: var(--accent-wash); color: var(--text);\n  font-size: 16px;'
)
expect('dòng báo chữ 16px', HINT_RULE in stylesheet)

if failed:
    print(f'\nFAIL {len(failed)}: ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_hoi_thoai_tim_sdt: all pass')
