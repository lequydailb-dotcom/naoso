"""History column: the "..." menu on a chat row, archiving, and "mark as unread".

Run with `python tests/run.py luu_tru_hoi_thoai` (offline).

What the owner approved from an HTML mock-up: the four icons on each row collapse into one
"..." menu, which also gains share, export as .md, mark as unread and archive. An archived chat
drops out of the list but keeps all its messages (Naota still remembers it and search still
finds it); an "Archived" row pinned to the bottom of the column lists them; a new message from
a person brings one back. The "Xem thêm" button is gone because the list loads more on its own.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

STATE_DIR = tempfile.mkdtemp(prefix='naota-luutru-')
os.environ['NAOTA_STATE_DIR'] = STATE_DIR
os.environ['BRAINS_DIR'] = str(Path(STATE_DIR) / 'brains')
os.environ['NAOTA_ALLOWED_HOSTS'] = 'testserver'
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

from fastapi.testclient import TestClient  # noqa: E402

import main  # noqa: E402

failures = []


def check(name, cond, detail=''):
    note = ('  [' + str(detail) + ']') if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + note)
    if not cond:
        failures.append(name)


client = TestClient(main.app)
store = main.get_store()
DASHBOARD_DIR = ROOT / 'dashboard'
SESSIONS_JS = (DASHBOARD_DIR / 'sessions-ui.js').read_text(encoding='utf-8')
STYLE_CSS = (DASHBOARD_DIR / 'style.css').read_text(encoding='utf-8')


def seed_chats(count=5):
    """`count` read web chats in the default brain, each with one question and one answer."""
    brain = main._brain_key('brain')
    created = []
    for number in range(count):
        chat_id = store.create_session(
            brain=brain, engine='cli', channel='web', title=f'Chat {number}'
        )
        store.append_message(chat_id, 'user', f'hỏi về nước mắm {number}')
        store.append_message(chat_id, 'assistant', f'trả lời {number}')
        store.mark_read(chat_id, time.time() + 5)
        created.append(chat_id)
    return created


CHATS = seed_chats()


def listed(**query):
    """(ids in the history list, archived_count) for the default brain."""
    params = {'brain': 'brain', 'limit': 50, **query}
    body = client.get('/sessions', params=params).json()
    return [row['id'] for row in body['sessions']], body.get('archived_count')


def set_archived(chat_id, archived):
    return client.post(f'/sessions/{chat_id}/archive', data={'archived': archived}).json()


def rows_by_id():
    body = client.get('/sessions', params={'brain': 'brain'}).json()
    return {row['id']: row for row in body['sessions']}


def archiving():
    target = CHATS[1]
    updated_before = store.get_session(target)['updated_at']
    reply = set_archived(target, '1')
    check('lưu trữ: ok', reply.get('ok') and reply.get('archived') is True, reply)
    visible, archived_count = listed()
    check(
        'hội thoại đã lưu trữ rời khỏi danh sách',
        target not in visible and len(visible) == 4,
        visible,
    )
    check('danh sách báo số hội thoại đã lưu trữ', archived_count == 1, archived_count)
    archive_view, archive_count = listed(archived=1)
    check('xem mục Đã lưu trữ: chỉ ra hội thoại đã lưu trữ', archive_view == [target], archive_view)
    check('hai câu trả lời cùng một con số', archive_count == 1, archive_count)
    if hasattr(store, 'get_messages'):
        messages_kept = len(store.get_messages(target)) == 2
    else:
        messages_kept = store.get_session(target)['msg_count'] == 2
    check('nội dung còn nguyên', messages_kept)
    check(
        'lưu trữ không đổi giờ cập nhật (đưa trở lại thì nằm đúng chỗ cũ)',
        store.get_session(target)['updated_at'] == updated_before,
    )
    search = client.get('/sessions/search', params={'q': 'nước mắm 1', 'brain': 'brain'})
    hits = search.json()['results']
    check(
        'tìm kiếm vẫn tìm thấy hội thoại đã lưu trữ, có cờ archived',
        any(hit['session_id'] == target and hit['archived'] == 1 for hit in hits),
        hits,
    )
    check('kết quả tìm mang project_id để vẽ nhãn', all('project_id' in hit for hit in hits))
    flag = client.get(f'/sessions/{target}/meta').json().get('archived')
    check('meta của hội thoại báo archived (thanh tiêu đề hiện nhãn)', flag == 1, flag)

    reply = set_archived(target, '0')
    visible, archived_count = listed()
    check('đưa trở lại danh sách', reply.get('ok') and target in visible and archived_count == 0)


def new_message_unarchives():
    # A person writing again brings the chat back; a reply from Naota does not.
    target = CHATS[2]
    set_archived(target, '1')
    store.append_message(target, 'assistant', 'báo cáo nền')
    check('tin của Naota không kéo hội thoại đã lưu trữ ra lại', target not in listed()[0])
    store.append_message(target, 'user', 'nhắn tiếp')
    check('người nhắn tiếp thì hội thoại tự trở lại danh sách', target in listed()[0])


def mark_unread():
    target = CHATS[3]
    check('trước đó: đã đọc', rows_by_id()[target]['unread'] is False)
    reply = client.post(f'/sessions/{target}/unread').json()
    check(
        'đánh dấu chưa đọc: chấm đỏ quay lại',
        reply.get('ok') and reply.get('unread') is True,
        reply,
    )
    check('danh sách thấy hội thoại đó chưa đọc', rows_by_id()[target]['unread'] is True)
    client.post(f'/sessions/{target}/read')
    check('mở ra đọc thì hết chưa đọc', rows_by_id()[target]['unread'] is False)


ROW_MENU_ACTIONS = (
    'pin',
    'proj',
    'rename',
    'share',
    'export',
    'unread',
    'archive',
    'restore',
    'delete',
    'del_yes',
)


def css_rule(css, selector):
    """The declarations between `selector {` and the next closing brace."""
    return css.split(selector + ' {')[1].split('}')[0]


def history_column_source():
    js = SESSIONS_JS
    check(
        'menu của hàng có đủ mục',
        all(
            re.search(rf"(?:'{action}'|\b{action}): ", js) is not None
            for action in ROW_MENU_ACTIONS
        ),
    )
    check(
        'xoá hỏi lại ngay trong menu, không dùng confirm()',
        "delete: ['del', false]," in js
        and 'rowMenu.view = view[0];' in js
        and "confirm(window.t('sess.del_q'" not in js,
    )
    check(
        'đổi tên ngay tại hàng', 'function renameInline(chat)' in js and 'class="ci-ren-in"' in js
    )
    commands_js = (DASHBOARD_DIR / 'chat-lenh.js').read_text(encoding='utf-8')
    check(
        'xuất .md dùng chung với lệnh /export',
        'window.NaotaLenh.xuatHoiThoai(chat.id)' in js
        and re.search(r'\n\s*xuatHoiThoai(: xuatHoiThoai)?,', commands_js) is not None,
    )
    check(
        'chia sẻ link mở đúng hội thoại của hàng',
        'share: (chat, trigger) => openSharePopup(trigger, chat.id),' in js
        and "const trigger = (menuRowEl && menuRowEl.querySelector('.ci-more')) || document.body;"
        in js,
    )
    check(
        'mục Đã lưu trữ ghim ở đáy cột, có số đếm',
        'function attachArchivedFooter()' in js
        and "'&archived=1'" in js
        and 'archived_count' in js,
    )
    check(
        'bỏ nút Xem thêm: tự tải khi cuộn tới cuối',
        'IntersectionObserver' in js and 'class="cside-more" type="button"' not in js,
    )
    check(
        'hội thoại đang mở đã lưu trữ: thanh tiêu đề có nhãn và nút đưa trở lại',
        'class="cs-arch-chip"' in js and 'setArchived({ id: sidOpen }, false)' in js,
    )
    check(
        'menu dùng chung kiểu với hòm thư bot (ht-rmenu, tấm trượt trên điện thoại)',
        "menu.className = `ht-rmenu cs-rmenu${narrow ? ' ht-rsheet' : ''}`" in js,
    )
    project_label = '.ci-meta > .ci-proj'
    has_rule = project_label + ' {' in STYLE_CSS
    check(
        'CSS: nhãn project chữ thường, không viền',
        has_rule
        and 'font-weight: 400' in css_rule(STYLE_CSS, project_label)
        and 'border:' not in css_rule(STYLE_CSS, project_label),
    )


def column_strings_translated():
    used_keys = set(re.findall(r"'(sess\.[a-z_]+)'", SESSIONS_JS))
    for lang in ('vi', 'en'):
        strings = json.loads((DASHBOARD_DIR / 'i18n' / f'{lang}.json').read_text(encoding='utf-8'))
        missing = [key for key in used_keys if not strings.get(key)]
        check(f'{lang}: đủ chữ cho cột hội thoại', not missing, missing)


archiving()
new_message_unarchives()
mark_unread()
history_column_source()
column_strings_translated()

if failures:
    print(f'\nFAIL {len(failures)}: ' + ', '.join(failures))
    sys.exit(1)
print('\nOK - test_luu_tru_hoi_thoai: all pass')
