"""Team chat T1, task 3: messages with an author, stored in the session store.

    python tests/run.py team_messages

Follows section 5.3 of the team-chat-design spec. Checks the author columns, how a repeated
`client_msg_id` is absorbed, cursor paging, that team channels stay out of the main chat history
and search, and that ordinary chat looks exactly as before. No model is involved.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import os
import sqlite3
import tempfile
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-team-msg-')

import sessions  # noqa: E402

failures = []


def check(name, cond, extra=''):
    detail = f'  {extra}' if extra and not cond else ''
    print(f"{'ok   ' if cond else 'FAIL '}{name}{detail}")
    if not cond:
        failures.append(name)


DB_PATH = Path(os.environ['NAOTA_STATE_DIR']) / 's.db'
NEW_COLUMNS = {
    'author_kind',
    'author_ref',
    'client_msg_id',
    'reply_to',
    'task_id',
    'step_id',
    'meta_json',
}

store = sessions.SessionStore(db_path=DB_PATH)
main_chat = store.create_session(brain='B', channel='web')
team_chat = store.create_session(brain='B', channel='team:tm_1', title='Ra mắt')
member_thread = store.create_session(brain='B', channel='teammate:tm_1:ag_lan')


def owner_brief(**extra):
    return store.append_team_message(
        team_chat,
        'user',
        'Giao việc: kế hoạch',
        author_kind='owner',
        author_ref='',
        client_msg_id='c-1',
        **extra,
    )


def message_ids(page):
    return {m['id'] for m in page['messages']}


# Writing, and a repeat send being absorbed.
brief_id, brief_created = owner_brief(meta={'mentions': ['ag_minh'], 'as_job': True})
check('ghi tin của chủ có mã client', brief_created and brief_id > 0)
check(
    'gửi lại cùng client_msg_id: trả đúng tin cũ, không tạo dòng mới',
    owner_brief() == (brief_id, False) and len(store.get_messages(team_chat)) == 1,
)
store.append_team_message(
    team_chat,
    'assistant',
    'Đã chia việc',
    author_kind='agent',
    author_ref='ag_lan',
    reply_to=brief_id,
    task_id='t_1',
    step_id='st_1',
    meta={'role': 'plan'},
)
page = store.get_team_messages_page(team_chat, limit=10)
from_owner, from_agent = page['messages']
check(
    'trang tin nhóm mang đủ người gửi, việc, bước, meta',
    from_agent['author_kind'] == 'agent'
    and from_agent['author_ref'] == 'ag_lan'
    and from_agent['task_id'] == 't_1'
    and from_agent['step_id'] == 'st_1'
    and from_agent['reply_to'] == brief_id
    and from_agent['meta']['role'] == 'plan'
    and from_owner['author_kind'] == 'owner'
    and from_owner['meta']['mentions'] == ['ag_minh'],
    str(page),
)
check(
    'tra tin theo client_msg_id',
    store.message_by_client_id(team_chat, 'c-1')['id'] == brief_id
    and store.message_by_client_id(team_chat, 'khong-co') is None,
)
_, created_elsewhere = store.append_team_message(
    member_thread, 'user', 'x', author_kind='owner', client_msg_id='c-1'
)
check('cùng client_msg_id ở phiên KHÁC là tin khác', created_elsewhere is True)

# Paging backwards with a (ts, id) cursor.
for n in range(35):
    store.append_team_message(
        team_chat, 'assistant', f'tin {n}', author_kind='agent', author_ref='ag_minh'
    )
newest_page = store.get_team_messages_page(team_chat, limit=30)
cursor_row = newest_page['messages'][0]
older_page = store.get_team_messages_page(
    team_chat, limit=30, before=(cursor_row['ts'], cursor_row['id'])
)
check(
    'phân trang theo con trỏ: không trùng, không sót',
    newest_page['has_more']
    and not older_page['has_more']
    and len(newest_page['messages']) + len(older_page['messages']) == 37
    and not (message_ids(newest_page) & message_ids(older_page)),
)

# Team channels are invisible to the main chat, which itself is unchanged.
listed = {row['id'] for row in store.list_sessions(limit=50)}
check(
    'lịch sử chat chính không hiện phiên nhóm hay mạch thành viên',
    main_chat in listed and team_chat not in listed and member_thread not in listed,
)
store.append_message(main_chat, 'user', 'chat thường')
plain = store.get_messages_page(main_chat, limit=5)['messages'][0]
check(
    'chat thường không đổi hình dạng',
    plain['content'] == 'chat thường' and 'author_kind' not in plain,
)
store.append_message(main_chat, 'user', 'từ khoá chung xyzzy')
store.append_team_message(
    team_chat, 'user', 'từ khoá chung xyzzy trong nhóm', author_kind='owner', client_msg_id='s-1'
)
search_sessions = {hit['session_id'] for hit in store.search('xyzzy', brain='B')}
check(
    'tìm kiếm chung không trả phiên nhóm (mở ra là chat vào nhóm bằng bộ não chính)',
    main_chat in search_sessions and team_chat not in search_sessions,
    str(search_sessions),
)

with sqlite3.connect(DB_PATH) as conn:
    columns = {row[1] for row in conn.execute('PRAGMA table_info(messages)')}
check('cột mới cho phép null', NEW_COLUMNS <= columns)
raise SystemExit(1 if failures else 0)
