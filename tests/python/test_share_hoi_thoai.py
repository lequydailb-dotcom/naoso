"""Chia sẻ cả một hội thoại bằng link.

Chạy riêng: python tests/run.py share_hoi_thoai

Người dùng gửi cho người khác đọc đoạn chat đang mở, giống cách chia sẻ một file, và quản lý
link đó cùng chỗ ở trang Link chia sẻ. Vì đây là lối công khai thứ hai chạm vào dữ liệu riêng,
phần lớn các mục dưới đây kiểm độ an toàn:

  1. Chỉ có câu hỏi và câu trả lời đi ra ngoài. Kết quả tool, các khối ngữ cảnh do máy chèn
     (file đính kèm kèm đường dẫn trên máy chủ, file đang ghim, ngữ cảnh giao diện) và các khối
     điều khiển ẩn NAOTA_* đều bị bỏ.
  2. Link giữ nội dung tới đúng lúc bấm chia sẻ; tin gõ sau đó không tự hiện ra. Bấm lại thì mốc
     dời tới hiện tại, token giữ nguyên.
  3. Ảnh chỉ xem được khi nằm trong attachments và là loại tệp dùng để trình bày.
  4. Thu hồi là mất hẳn; trang không chạy script và có header cách ly.
"""

from _paths import SERVER  # noqa: E402
import contextlib
import os
import sys
from pathlib import Path
from tempfile import mkdtemp

os.environ['NAOTA_STATE_DIR'] = mkdtemp(prefix='naota-share-ht-')
BRAINS = mkdtemp(prefix='naota-share-ht-brains-')
os.environ['BRAINS_DIR'] = BRAINS

BRAIN = os.path.join(BRAINS, 'brain')
attachments = Path(BRAIN) / 'attachments'
attachments.mkdir(parents=True, exist_ok=True)
PNG_HEAD = b'\x89PNG\r\n\x1a\n'
(attachments / 'anh.png').write_bytes(PNG_HEAD + b'0' * 40)
(attachments / 'ghi.md').write_text('khong phai anh', encoding='utf-8')
(Path(BRAIN) / 'bi-mat.png').write_bytes(PNG_HEAD + b'1' * 40)

from fastapi.testclient import TestClient  # noqa: E402
import share_store  # noqa: E402
import main  # noqa: E402

with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

failed = []


def check(label, passed, detail=None):
    note = '' if passed or detail is None else f'  [{detail}]'
    print(f'{"ok  " if passed else "FAIL"} {label}{note}')
    if not passed:
        failed.append(label)


http = TestClient(main.app, base_url='http://localhost')
store = main.get_store()
TITLE = 'Kế hoạch bán nước mắm'
SID = store.create_session(brain=BRAIN, title=TITLE)
for role, text in (
    (
        'user',
        '[File đính kèm để ĐỌC (đường dẫn):\n- /data/stage/bao-gia.pdf\n'
        'Mặc định: chỉ đọc file]\n\nGiá sỉ bao nhiêu?',
    ),
    ('tool', 'ket qua tool noi bo'),
    (
        'assistant',
        'Giá sỉ là **45k** một chai.\n\n![chai](attachments/anh.png)<!-- NAOTA_ASK: {"question":"x"} -->',
    ),
    ('user', '> Giá sỉ là 45k một chai.\n\nVậy lấy 100 chai thì sao?'),
    ('assistant', '100 chai được giảm 5%.'),
):
    store.append_message(SID, role, text)


def share_of():
    return http.get('/share/chat/of', params={'session_id': SID}).json().get('share')


def share_chat(session_id=SID):
    return http.post('/share/chat', json={'session_id': session_id})


def asset_status(path):
    return http.get(f'/s/{TOKEN}/asset', params={'p': path}).status_code


# Phần 1: tạo link
check('chưa chia sẻ thì /share/chat/of trả rỗng', share_of() is None)
made = share_chat().json()
TOKEN = made.get('token', '')
PAGE = '/s/' + TOKEN
check('tạo được link hội thoại', made.get('ok') is True and len(TOKEN) >= 20, made)
check('trả đường dẫn tương đối /s/<token>', made.get('path') == PAGE, made.get('path'))
check('/share/chat/of biết hội thoại đã có link', (share_of() or {}).get('token') == TOKEN)
check('hội thoại không tồn tại: báo lỗi, không tạo link', share_chat('khong-co').status_code == 400)

# Phần 2: trang công khai người nhận link nhìn thấy
page = http.get(PAGE)
html = page.text
check('mở được trang hội thoại', page.status_code == 200, page.status_code)
check('có tiêu đề hội thoại', TITLE in html)
check('có câu hỏi và câu trả lời', 'Giá sỉ bao nhiêu?' in html and '<strong>45k</strong>' in html)
check('trích dẫn trong câu hỏi hiện thành khối trích dẫn', '<blockquote>' in html)
check(
    'CANARY: khối file đính kèm (đường dẫn máy chủ) KHÔNG lộ ra',
    '/data/stage' not in html and 'File đính kèm' not in html,
)
check('CANARY: kết quả tool KHÔNG lộ ra', 'ket qua tool noi bo' not in html)
check('CANARY: khối điều khiển ẩn NAOTA_* KHÔNG lộ ra', 'NAOTA_ASK' not in html)
check('trang không có script', '<script' not in html.lower())
check('header cách ly sandbox', page.headers.get('content-security-policy') == 'sandbox')
check('ảnh trỏ qua chính token', f'{PAGE}/asset?p=attachments%2Fanh.png' in html)
check(
    '/s/<token>/ (gạch cuối) chuyển về trang hội thoại',
    http.get(PAGE + '/', follow_redirects=False).status_code == 307,
)

# Phần 3: chỉ ảnh trong attachments mới xem được
check('ảnh trong attachments xem được', asset_status('attachments/anh.png') == 200)
for label, path in (
    ('CANARY: ảnh NGOÀI attachments không xem được', 'bi-mat.png'),
    ('CANARY: ghi chú trong attachments không xem được', 'attachments/ghi.md'),
    ('CANARY: leo thư mục không được', '../../etc/passwd'),
):
    check(label, asset_status(path) == 404)
check('/raw của link hội thoại là 404', http.get(f'{PAGE}/raw').status_code == 404)

# Phần 4: link giữ nội dung tới lúc bấm chia sẻ
store.append_message(SID, 'user', 'Câu riêng tư gõ sau khi gửi link')
store.append_message(SID, 'assistant', 'Trả lời riêng tư')
check('CANARY: tin gõ SAU khi chia sẻ không tự lọt ra', 'riêng tư' not in http.get(PAGE).text)
again = share_chat().json()
check('bấm Chia sẻ lại: GIỮ đúng token cũ', again.get('token') == TOKEN, again)
check(
    'bấm Chia sẻ lại: dời mốc, người cầm link thấy phần mới', 'Câu riêng tư' in http.get(PAGE).text
)

# Phần 5: quản lý ở trang Link chia sẻ
items = http.get('/share/list').json().get('items') or []
entry = next((item for item in items if item.get('token') == TOKEN), {})
check('link hội thoại có trong danh sách chia sẻ', bool(entry))
check(
    'đánh dấu loại hội thoại và tên theo tiêu đề',
    (entry.get('loai'), entry.get('ten')) == ('hoi_thoai', TITLE),
    entry,
)
renamed = http.post('/share/rename', json={'token': TOKEN, 'nhan': 'Báo giá cho anh Linh'}).json()
check('đổi tên được', renamed.get('ok') and 'Báo giá cho anh Linh' in http.get(PAGE).text)
check('link file vẫn tạo riêng, không đụng link hội thoại', share_store.for_file(BRAIN, '') is None)
check('thu hồi được', http.post('/share/revoke', json={'token': TOKEN}).json().get('ok') is True)
check('thu hồi xong là 404', http.get(PAGE).status_code == 404)
check('thu hồi xong /share/chat/of trả rỗng', share_of() is None)

print()
if not failed:
    print('Tất cả xanh.')
else:
    print(f'ĐỎ {len(failed)} mục: ' + ', '.join(failed))
    sys.exit(1)
