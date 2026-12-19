"""Phiên chat gắn với kênh của trang Cộng sự: agent:<slug> và workflow:<slug>.

Chạy riêng: python tests/run.py sessions_kenh_cong_su

Gồm: danh sách phiên lọc theo kênh, mốc nhắn gần nhất theo kênh, kênh "owner" của vòng tự học,
route POST /sessions/new (kể cả slug có dấu tiếng Việt), và các kênh sai dạng hay toàn dấu chấm
không được dẫn ra ngoài thư mục agents/ hoặc workflows/.
"""

from _paths import ROOT  # noqa: E402
import os
import sys
from pathlib import Path
from tempfile import mkdtemp
from unittest.mock import patch

STATE = mkdtemp(prefix='naota-kenh-')
DB_PATH = Path(STATE) / 'conv.db'
os.environ['NAOTA_STATE_DIR'] = STATE
os.environ['NAOTA_SESSIONS_DB'] = str(DB_PATH)
# main.py tìm brain mặc định tên "brain" qua biến BRAINS_DIR (biến này không có tiền tố NAOTA_).
# Phải trỏ nó sang thư mục tạm trước khi import main để không chạm vào brains/ thật.
os.environ['BRAINS_DIR'] = mkdtemp(prefix='naota-kenh-brains-')
# TestClient gửi Host là "testserver", tên này không có sẵn trong danh sách của web_security.py.
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'

import sessions  # noqa: E402

failed = []


def check(label, passed):
    print(f'{"ok  " if passed else "FAIL"} {label}')
    if not passed:
        failed.append(label)


store = sessions.SessionStore(DB_PATH)


def open_chat(channel, brain='/b'):
    return store.create_session(brain=brain, engine='cli', channel=channel)


def listed(brain='/b', **kw):
    return [row['id'] for row in store.list_sessions(brain=brain, **kw)]


web, agent_chat, workflow_chat, telegram = (
    open_chat(ch) for ch in ('web', 'agent:nguoi-viet', 'workflow:viet-bai', 'telegram')
)
for sid in (web, agent_chat, workflow_chat, telegram):
    store.append_message(sid, 'user', 'xin chào')

check('mac dinh loai kenh cong su, giu web + telegram', set(listed()) == {web, telegram})
check('loc dung kenh agent', listed(channel='agent:nguoi-viet') == [agent_chat])
check('loc dung kenh workflow', listed(channel='workflow:viet-bai') == [workflow_chat])
latest = store.moc_cap_nhat_theo_kenh(['/b'], 'agent:')
check(
    'moc_cap_nhat_theo_kenh', set(latest) == {'agent:nguoi-viet'} and latest['agent:nguoi-viet'] > 0
)
# Trang Cộng sự tạo sẵn một phiên rỗng khi bấm vào trợ lý. Phiên đó chưa có tin nên không được
# tính là vừa nhắn (giờ hiện trên thẻ, thứ tự sắp xếp).
open_chat('agent:chua-nhan', brain='/b-trong')
check(
    'phien trong khong tinh gio nhan gan nhat',
    store.moc_cap_nhat_theo_kenh(['/b-trong'], 'agent:') == {},
)
check(
    'channel=* tra ve moi kenh',
    set(listed(channel='*')) == {web, agent_chat, workflow_chat, telegram},
)

# learn.py, khi không có phiên nào được chỉ định, lấy phiên mới nhất của brain với channel "owner".
# Hội thoại với cộng sự cũng là hội thoại của chủ nên vòng tự học phải thấy chúng; chỉ cuộc chat
# giữa chatbot và khách là bị loại.
learn_text = (ROOT / 'server' / 'learn.py').read_text(encoding='utf-8')
check(
    'learn.py fallback dung channel="owner"',
    any(form in learn_text for form in ('channel="owner"', "channel='owner'")),
)
customer_chat = open_chat('bot:shop')
store.append_message(customer_chat, 'user', 'xin chào')
check(
    'channel=owner giu moi kenh cua chu, ca cong su, chi bo chatbot cua khach',
    set(listed(channel='owner')) == {web, agent_chat, workflow_chat, telegram},
)

# Route POST /sessions/new
import main  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

http = TestClient(main.app)


def new_session(channel):
    return http.post('/sessions/new', data={'brain': 'brain', 'channel': channel})


check(
    'POST /sessions/new agent khong co -> 404',
    new_session('agent:khong-ton-tai').status_code == 404,
)
check('POST /sessions/new kenh sai dang -> 400', new_session('gi-do').status_code == 400)

# Một agent có thật trong brain thử, rồi mở phiên với nó.
agents_dir = main._agents_dir('brain')
agents_dir.mkdir(parents=True, exist_ok=True)
(agents_dir / 'nguoi-viet.md').write_text(
    '---\nname: Người viết\nrole: viết\nmodel: gpt-5\nmodel_provider: openai-oauth\n---\nViết hay.\n',
    encoding='utf-8',
)
resp = new_session('agent:nguoi-viet')
check('POST /sessions/new agent that -> id', resp.status_code == 200 and resp.json().get('id'))
saved = main.get_store().get_session(resp.json()['id'])
check(
    'phien ghi dung kenh va ghim model cua agent',
    (saved['channel'], saved.get('pinned_model'), saved.get('pinned_provider'))
    == ('agent:nguoi-viet', 'gpt-5', 'openai-oauth'),
)
found = http.get('/sessions', params={'brain': 'brain', 'channel': 'agent:nguoi-viet'}).json()
check(
    'GET /sessions?channel= tra dung phien',
    [row['id'] for row in found['sessions']] == [saved['id']],
)

# Slug có dấu tiếng Việt. _slugify để nguyên chữ có dấu, nên brain thật có những file như
# "kiem-chung-vien" viết đủ dấu. Khuôn cũ ^[a-z0-9][a-z0-9-]*$ từ chối chúng, và bấm vào trang
# Cộng sự là nhận 400 cùng câu lỗi thô của server hiện ngay lên màn hình. Mục này giữ cho lỗi
# đó không quay lại.
VN_SLUG = 'kiểm-chứng-viên'
(agents_dir / f'{VN_SLUG}.md').write_text(
    '---\nname: Kiểm chứng viên\nrole: soi\n---\nSoi ky.\n', encoding='utf-8'
)
resp = new_session('agent:' + VN_SLUG)
check(
    'POST /sessions/new nhan slug co dau tieng Viet',
    resp.status_code == 200 and resp.json().get('id'),
)
check(
    'phien ghi dung kenh co dau',
    main.get_store().get_session(resp.json()['id'])['channel'] == 'agent:' + VN_SLUG,
)
# Kênh có thể trèo ra khỏi thư mục hoặc tách sai phần vẫn phải bị chặn.
for channel in ('agent:a/b', 'agent:a\\b', 'workflow:x y', 'agent:', 'agent:a:b', 'tro-ly:x'):
    check(
        'POST /sessions/new chan kenh sai dang: ' + channel, new_session(channel).status_code == 400
    )

# Slug chỉ toàn dấu chấm: mặt an toàn của việc nới khuôn. Khuôn mới cho qua mọi ký tự trừ gạch
# chéo, dấu hai chấm và khoảng trắng, nên "." và ".." lọt được. Chúng không được trỏ ra ngoài
# agents/, và quan trọng hơn là không được đọc bất kỳ file nào nằm ngoài đó.
paths_read = []
real_read_md = main._read_md


def recording_read_md(path, *args, **kwargs):
    paths_read.append(Path(str(path)).resolve())
    return real_read_md(path, *args, **kwargs)


# Đặt một file ngay trên thư mục agents: nếu ".." thoát ra được thì đây chính là file bị đọc.
(Path(main._brain_root('brain')) / 'bi-mat.md').write_text(
    '---\nname: bí mật\n---\nkhông được đọc\n', encoding='utf-8'
)
with patch.object(main, '_read_md', recording_read_md):
    for channel in ('agent:..', 'agent:.', 'workflow:..', 'agent:...', 'agent:..md'):
        check(
            'POST /sessions/new tu choi slug toan dau cham: ' + channel,
            new_session(channel).status_code in (400, 404),
        )
allowed_roots = tuple(str(d('brain').resolve()) for d in (main._agents_dir, main._workflows_dir))
check(
    'khong doc file nao ngoai agents/ va workflows/',
    all(str(p).startswith(allowed_roots) for p in paths_read),
)

if failed:
    print('\nFAIL:', failed)
    sys.exit(1)
print('\nOK - sessions_kenh_cong_su', '')
