"""The NotebookLM entry in the connector catalog.

Run alone, offline:  python tests/run.py notebooklm_connector

The work item said "write an MCP server wrapper for notebooklm-py", but that library already
ships one (console script `notebooklm-mcp`, stdio transport). Naota's share is a single catalog
entry, i.e. plain data, and a typo in data breaks silently. These points are guarded:

  1. The launch line. Package name (notebooklm-py) and command name (notebooklm-mcp) differ,
     so `--from` is required, and the [mcp] extra must be there because fastmcp is not a core
     dependency. Without it the command starts, dies on import, and the user only sees a failed
     connection, the same trap the google-keep connector fell into.
  2. Permission classes. Tools that share a notebook with other people belong to the danger
     group. The library labels them non-destructive, which is true for the data, but a wrong
     share has already exposed the notebook; revoking it cannot undo the reading.
  3. Not in the Google group. That group shares one OAuth client key, while NotebookLM borrows
     a browser session cookie: a different sign-in and a different risk.
  4. No profile field (NOTEBOOKLM_PROFILE). When that variable is present the library ignores
     NOTEBOOKLM_AUTH_JSON, looks for the profile's storage_state.json in the isolated HOME
     (empty, because of isolate_home) and dies with FileNotFoundError; the user only sees the
     process close stdout. Separate accounts are already kept apart by isolate_home, one HOME
     per connection slug, so the field was both useless and a trap.
  5. The session lives in a file the library itself refreshes. Handed over through the
     environment, Google's rotated cookies were never stored and the link died within hours.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import sys

import mcp_catalog as mc

failures = []


def check(label, passed, detail=''):
    tail = '  [' + str(detail) + ']' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failures.append(label)


entry = mc.get('notebooklm')
check('catalog có connector notebooklm', bool(entry))
if not entry:
    print('\nFAIL - test_notebooklm_connector: thiếu hẳn connector')
    sys.exit(1)

# Point 1: how the server is launched.
launch_args = entry.get('args') or []
check('chạy qua uvx', entry.get('command') == 'uvx')
check('transport stdio', entry.get('transport') == 'stdio')
check('CANARY: có --from (tên package khác tên lệnh)', '--from' in launch_args, launch_args)
check(
    'CANARY: kèm extra [mcp] (thiếu là chết ở import fastmcp)',
    'notebooklm-py[mcp]@latest' in launch_args,
    launch_args,
)
check('gọi đúng console script notebooklm-mcp', 'notebooklm-mcp' in launch_args, launch_args)
check('khai là cần uv', bool((entry.get('requires') or {}).get('uv')))
# The session is kept under ~/.notebooklm. With a shared HOME two accounts would overwrite each
# other, and deleting then re-adding a connection would silently reuse the old session.
check('mỗi kết nối một HOME riêng', entry.get('isolate_home') is True)

# Sign-in fields.
auth = entry.get('auth') or {}
fields_by_key = {field['key']: field for field in auth.get('fields') or []}
check('có ô dán phiên đăng nhập', 'auth_json' in fields_by_key)
check(
    'ô đó map sang đúng biến môi trường thư viện đọc',
    fields_by_key.get('auth_json', {}).get('env') == 'NOTEBOOKLM_AUTH_JSON',
)
check(
    'CANARY: không có ô hồ sơ (NOTEBOOKLM_PROFILE đè chết phiên dán, xem docstring mục 4)',
    'profile' not in fields_by_key,
)
check(
    'CANARY: không field nào map sang NOTEBOOKLM_PROFILE',
    all(field.get('env') != 'NOTEBOOKLM_PROFILE' for field in fields_by_key.values()),
)
# Go through build_env itself: an older connection may still hold a 'profile' secret in the
# store, and only fields still declared in the catalog may turn into environment variables.
built_env = mc.build_env(entry, {'auth_json': '{"cookies":[]}', 'profile': 'cong-viec'})
check(
    'build_env phát NOTEBOOKLM_AUTH_JSON từ phiên dán',
    built_env.get('NOTEBOOKLM_AUTH_JSON') == '{"cookies":[]}',
)
check(
    'CANARY: build_env không phát NOTEBOOKLM_PROFILE kể cả khi store còn secret cũ',
    'NOTEBOOKLM_PROFILE' not in built_env,
    built_env,
)
guide = auth.get('guide', '')
check('hướng dẫn nêu rõ đây là cookie phiên, không phải OAuth', 'cookie phiên' in guide.lower())
check('hướng dẫn có lệnh login thật để chạy', 'notebooklm login' in guide)
check('hướng dẫn không còn bảo đặt tên hồ sơ', 'tên hồ sơ' not in guide.lower())

# Point 2: permission classes.
tool_meta = entry.get('tool_meta') or {}
read_tools = set(tool_meta.get('read') or [])
write_tools = set(tool_meta.get('write') or [])
danger_tools = set(tool_meta.get('danger') or [])
check('mặc định chỉ đọc', entry.get('default_perm') == 'readonly')
check('có phân loại đủ ba nhóm', bool(read_tools and write_tools and danger_tools))
check(
    'không tool nào bị xếp hai nhóm',
    not (read_tools & write_tools)
    and not (read_tools & danger_tools)
    and not (write_tools & danger_tools),
)
for tool in ('notebook_delete', 'source_delete', 'studio_delete'):
    check(f'{tool} nằm nhóm nguy hiểm', tool in danger_tools)
for tool in ('share_set_access', 'share_set_user', 'share_remove_user'):
    check(f'CANARY: {tool} (chia sẻ ra ngoài) nằm nhóm nguy hiểm', tool in danger_tools)
for tool in ('notebook_list', 'source_read'):
    check(f'{tool} là tool đọc', tool in read_tools)
for tool in ('chat_ask', 'source_add', 'note_save'):
    check(f'{tool} là tool ghi', tool in write_tools)

# The hub asks classify() when it blocks a call, so check the answer it gives, not just the table.
check('hub xếp notebook_list là đọc', mc.classify(entry, 'notebook_list') == 'read')
check('hub xếp share_set_access là nguy hiểm', mc.classify(entry, 'share_set_access') == 'danger')

# Point 3: kept out of the single-key Google group.
check('CANARY: không xếp vào nhóm google (đăng nhập khác hẳn)', not entry.get('group'))

# Risk wording and status shown to the user.
risk = entry.get('risk', '')
check('có mô tả rủi ro', len(risk) > 100)
check('rủi ro nêu rõ không phải OAuth giới hạn phạm vi', 'OAuth' in risk)
check('rủi ro nói rõ đây là thư viện không chính thức', 'không chính thức' in risk.lower())
check('đánh dấu beta (chưa test được đăng nhập thật)', entry.get('status') == 'beta')
check(
    'có tool để kiểm tra kết nối sau khi đấu',
    (entry.get('validate') or {}).get('tool') == 'notebook_list',
)
EM_DASH = chr(0x2014)
for text in (entry.get('description', ''), risk, guide):
    check('không dùng em dash', EM_DASH not in text, text[:60])

# Point 5: the pasted session goes into the library's own session file. notebooklm-py reads
# NOTEBOOKLM_AUTH_JSON ahead of any file and never writes back to it, so cookies Google rotated
# were lost and the connection signed itself out a few hours after every start.
import os  # noqa: E402
import stat  # noqa: E402
import tempfile  # noqa: E402
import mcp_store  # noqa: E402


def read_text(path):
    with open(path) as handle:
        return handle.read()


def write_text(path, text):
    with open(path, 'w') as handle:
        handle.write(text)


def session_env(paste, home):
    return {'NOTEBOOKLM_AUTH_JSON': paste, 'HOME': home}


fake_home = tempfile.mkdtemp(prefix='naota-nblm-home-')
paste = '{"cookies":[{"name":"SID","value":"a"}],"origins":[]}'
first_env = session_env(paste, fake_home)
check(
    'the paste is handed over as a file',
    mcp_store.notebooklm_session_file(first_env, fake_home) is True,
)
session_path = os.path.join(fake_home, '.notebooklm', 'profiles', 'default', 'storage_state.json')
check(
    'written where the library reads its default profile',
    os.path.isfile(session_path) and read_text(session_path) == paste,
)
if os.name == 'posix':
    mode = stat.S_IMODE(os.stat(session_path).st_mode)
    check('the session file is readable by its owner only', mode == 0o600, oct(mode))
check(
    'the env value is removed (the library would read it before the file)',
    'NOTEBOOKLM_AUTH_JSON' not in first_env,
    first_env,
)
check(
    'CANARY: no NOTEBOOKLM_PROFILE is set (rule 4)',
    'NOTEBOOKLM_PROFILE' not in first_env,
    first_env,
)
paste_tag = first_env.get('NAOTA_NOTEBOOKLM_PASTE')
check('a tag of the paste joins the spawn env', bool(paste_tag) and len(paste_tag) == 12, first_env)

# The library rewrites the file with fresh cookies; a restart with the same paste keeps them.
rotated = '{"cookies":[{"name":"SID","value":"rotated-by-google"}],"origins":[]}'
write_text(session_path, rotated)
restart_env = session_env(paste, fake_home)
mcp_store.notebooklm_session_file(restart_env, fake_home)
check(
    'a restart with the same paste keeps the cookies the library rotated',
    read_text(session_path) == rotated,
)
check(
    'the same paste keeps the same tag (the running server is not restarted)',
    restart_env.get('NAOTA_NOTEBOOKLM_PASTE') == paste_tag,
)

fresh_login = '{"cookies":[{"name":"SID","value":"new-login"}],"origins":[]}'
relogin_env = session_env(fresh_login, fake_home)
mcp_store.notebooklm_session_file(relogin_env, fake_home)
check('a new paste replaces the file', read_text(session_path) == fresh_login)
check(
    'a new paste changes the tag, so the server restarts on it',
    relogin_env.get('NAOTA_NOTEBOOKLM_PASTE') != paste_tag,
)

no_paste_env = {'HOME': fake_home}
check(
    'no paste: nothing happens',
    mcp_store.notebooklm_session_file(no_paste_env, fake_home) is False
    and no_paste_env == {'HOME': fake_home},
)
# A regular file where the HOME folder should be: the session folder cannot be created.
not_a_folder = os.path.join(tempfile.mkdtemp(prefix='naota-nblm-blocked-'), 'a-file')
write_text(not_a_folder, 'x')
blocked_env = {'NOTEBOOKLM_AUTH_JSON': paste}
check(
    'a folder that cannot be made leaves the env value as before',
    mcp_store.notebooklm_session_file(blocked_env, not_a_folder) is False
    and blocked_env.get('NOTEBOOKLM_AUTH_JSON') == paste,
)
store_source = open(os.path.join(SERVER, 'mcp_store.py'), encoding='utf-8').read()
check(
    'the spawn spec of an isolated NotebookLM connection goes through the file',
    "if 'notebooklm-mcp' in launch:" in store_source
    and "notebooklm_session_file(env, env.get('HOME') or home)" in store_source,
)

if failures:
    print(
        '\nFAIL - test_notebooklm_connector: ' + str(len(failures)) + ' lỗi: ' + ', '.join(failures)
    )
    sys.exit(1)
print('\nOK - test_notebooklm_connector: tất cả pass')
