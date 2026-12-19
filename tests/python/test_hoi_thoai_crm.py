"""Các hàm CRM của kho hội thoại khách, chỗ gói naota.crm gọi vào.

    python tests/run.py hoi_thoai_crm      (KHÔNG mạng)

Gói cài từ Kho dùng thẳng các hàm này thay vì tự viết SQL, nên phải giữ đúng hợp đồng: danh sách
khách (lọc kênh, tag, chữ, số ngày), hồ sơ một khách cùng mọi hội thoại có mặt họ (kể cả nhóm), tag
được chuẩn hoá và khớp trọn từ, ghi chú, tìm tin, danh sách chờ trả lời, thống kê khách mới từng
ngày. Thêm nữa: hai hàm ghi không được xáo thứ tự "ai hoạt động gần nhất đứng trước".
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sys
import tempfile
import time

STATE_DIR = tempfile.mkdtemp(prefix='naota-crm-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import conversations as cs  # noqa: E402

failed = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed.append(label)


# Refuse to run against anything but the throwaway store.
if STATE_DIR not in str(cs.DB_PATH):
    print(f'FAIL kho không nằm trong thư mục tạm: {cs.DB_PATH}. DỪNG.')
    sys.exit(1)

TELEGRAM_DEFAULTS = {
    'channel': 'telegram',
    'account_id': 'bot_1',
    'account_name': 'Bot Giày',
    'bot_id': 'bot_1',
    'chat_type': 'private',
    'sender_type': 'customer',
}


def telegram_event(**fields):
    return cs.ghi_su_kien({**TELEGRAM_DEFAULTS, **fields})


def names(customers):
    return [customer['name'] for customer in customers]


def ids(customers):
    return [customer['id'] for customer in customers]


three_days_ago = time.time() - 3 * 86400
lan_private = telegram_event(
    external_chat_id='11',
    sender_id='11',
    sender_name='Nguyễn Lan',
    text='còn màu be không?',
    external_message_id='a1',
    created_at=three_days_ago,
)
telegram_event(
    external_chat_id='11',
    sender_type='ai',
    sender_name='Bot Giày',
    text='Dạ còn ạ',
    created_at=three_days_ago + 60,
)
nam_private = telegram_event(
    external_chat_id='22',
    sender_id='22',
    sender_name='Trần Nam',
    text='giá sỉ bao nhiêu',
    external_message_id='b1',
    created_at=time.time() - 3 * 3600,
)
# Lan also writes in a group; there the customer is whoever sent the message.
telegram_event(
    external_chat_id='-9',
    chat_type='supergroup',
    chat_title='Nhóm khách sỉ',
    sender_id='11',
    sender_name='Nguyễn Lan',
    text='cho em hỏi size 42',
    external_message_id='g1',
)
cs.ghi_su_kien(
    {
        'channel': 'zalo_personal',
        'account_id': 'conn1',
        'account_name': 'Zalo Vương',
        'external_chat_id': 'u5',
        'sender_type': 'customer',
        'sender_id': 'u5',
        'sender_name': 'Phạm Hoa',
        'text': 'alo shop',
        'external_message_id': 'z1',
    }
)

# Listing and filtering.
everyone = cs.danh_sach_khach()
expect('3 khách, mới hoạt động trước', names(everyone) == ['Phạm Hoa', 'Nguyễn Lan', 'Trần Nam'])
lan = next(customer for customer in everyone if customer['name'] == 'Nguyễn Lan')
expect(
    'mỗi khách kèm kênh, tài khoản, số tin khách (Lan: 2 tin), first/last seen',
    lan['channel_label'] == 'Telegram'
    and lan['account_name'] == 'Bot Giày'
    and lan['so_tin'] == 2
    and lan['first_seen_at']
    and lan['last_seen_at'] >= lan['first_seen_at'],
)
expect(
    'lọc theo kênh zalo_personal -> 1',
    names(cs.danh_sach_khach(channel='zalo_personal')) == ['Phạm Hoa'],
)
expect('lọc chữ theo tên -> Nam', names(cs.danh_sach_khach(q='nam')) == ['Trần Nam'])
expect(
    'lọc N ngày: Lan mới nhắn nhóm (hôm nay) nên vẫn còn; days=1 -> 3',
    len(cs.danh_sach_khach(days=1)) == 3,
)

# One customer's profile and the conversations they appear in.
profile = cs.khach(lan['id'])
expect(
    'hồ sơ một khách',
    profile and profile['name'] == 'Nguyễn Lan' and profile['tags'] == [] and profile['note'] == '',
)
expect('khách không có -> None', cs.khach(99999) is None)
lan_threads = cs.hoi_thoai_cua_khach(lan['id'])
expect(
    'hội thoại của Lan gồm chat riêng VÀ nhóm',
    len(lan_threads) == 2
    and {thread['chat_type'] for thread in lan_threads} == {'private', 'group'},
)
expect(
    'hội thoại của Nam chỉ có chat riêng',
    len(cs.hoi_thoai_cua_khach(nam_private['customer_id'])) == 1,
)

# Tags and notes.
saved_tags = cs.dat_tag_khach(lan['id'], ['VIP', 'vip', ' Đã hỏi giá ', 'VIP', ''])
expect(
    'tag chuẩn hoá: bỏ trùng, cắt khoảng trắng, giữ hoa thường',
    saved_tags == ['VIP', 'vip', 'Đã hỏi giá'],
)
expect('khách không có -> None khi gắn tag', cs.dat_tag_khach(99999, ['x']) is None)
expect(
    'lọc tag khớp nguyên từ',
    ids(cs.danh_sach_khach(tag='VIP')) == [lan['id']] and cs.danh_sach_khach(tag='VI') == [],
)
expect(
    'ghi chú lưu được và không đổi thứ tự hoạt động',
    cs.dat_ghi_chu_khach(lan['id'], 'thích màu be, hẹn gọi chiều')
    and 'màu be' in cs.khach(lan['id'])['note']
    and names(cs.danh_sach_khach())[0] == 'Phạm Hoa',
)
expect('lọc chữ theo ghi chú', ids(cs.danh_sach_khach(q='hẹn gọi')) == [lan['id']])
expect(
    'chi_tiet hội thoại mang tag của khách',
    cs.chi_tiet(lan_private['conversation_id'])['customer_tags'] == saved_tags,
)
expect(
    'chuan_hoa_tag cắt trần 30 tag',
    len(cs.chuan_hoa_tag(['t' + str(n) for n in range(50)])) == 30,
)

# Message search.
hits = cs.tim_tin('size 42')
expect(
    'tìm tin: ra tin trong nhóm kèm kênh và tiêu đề',
    len(hits) == 1 and hits[0]['title'] == 'Nhóm khách sỉ' and hits[0]['channel'] == 'telegram',
)
expect(
    'tìm tin theo kênh khác -> rỗng; chuỗi rỗng -> rỗng',
    cs.tim_tin('size 42', channel='zalo') == [] and cs.tim_tin('') == [],
)


# Conversations still waiting for an answer.
expect(
    'chờ trả lời > 2 giờ: Nam (3 giờ) có, Lan chat riêng (bot đã đáp) không, '
    'Lan nhóm và Hoa (vừa nhắn) không',
    [row['customer_name'] for row in cs.cho_tra_loi(2)] == ['Trần Nam'],
)
expect(
    'ngưỡng 0 giờ -> cả 3 hội thoại chưa được đáp, cũ nhất trước',
    [row['external_chat_id'] for row in cs.cho_tra_loi(0)] == ['22', '-9', 'u5'],
)
cs.dat_che_do(nam_private['conversation_id'], 'closed')
expect(
    'hội thoại đã đóng không còn trong chờ trả lời',
    'Trần Nam' not in [row['customer_name'] for row in cs.cho_tra_loi(0)],
)

# Weekly statistics.
stats = cs.thong_ke_khach(7)
expect(
    'thống kê: 3 khách, khách mới theo ngày có hôm nay (tất cả tạo hôm nay), tag VIP=1, chờ 2',
    stats['khach'] == 3
    and sum(stats['khach_moi_theo_ngay'].values()) == 3
    and stats['theo_tag'].get('VIP') == 1
    and stats['cho_tra_loi'] == 2,
)
expect('thống kê theo kênh', cs.thong_ke_khach(7, channel='telegram')['khach'] == 2)

print()
if failed:
    print(f'ĐỎ: {len(failed)}: ' + ', '.join(failed))
    sys.exit(1)
print('Tất cả xanh.')
