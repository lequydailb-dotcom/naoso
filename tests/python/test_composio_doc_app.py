"""Composio at the Read-only level must be able to READ the data of the apps linked to it.

    python tests/run.py composio_doc_app

The real case: a user linked Composio (Read-only by default) and asked Naota to read and edit
their calendar. Naota was left with COMPOSIO_SEARCH_TOOLS alone, because the action gateway
COMPOSIO_MULTI_EXECUTE_TOOL was classed "danger" and COMPOSIO_MANAGE_CONNECTIONS was classed
"write" by NAME, so both were hidden from the list. Calendar could not be read, linked apps
could not be listed. On top of that, tool search trimmed descriptions to 400 characters and
dropped Composio's line "User has manually connected the apps: ...".

Guarded here: (1) each sub-command is classed through `call_rules`, failing closed; (2) at
Read-only the hub lists both gateway tools yet still blocks writes at call time, naming the
exact sub-command; (3) tool search keeps the full description for the top results.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-composio-doc-'))

import config  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402

misses = []


def check(label, passed, got=None):
    note = f'  [{got}]' if not passed and got is not None else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        misses.append(label)


composio = mcp_catalog.get('composio')
check('catalog có connector composio', bool(composio))
GATEWAY = 'COMPOSIO_MULTI_EXECUTE_TOOL'
LINKS = 'COMPOSIO_MANAGE_CONNECTIONS'
SHELL = 'COMPOSIO_REMOTE_BASH_TOOL'
EMPTY_SCHEMA = {'type': 'object', 'properties': {}}


def run_args(*slugs):
    """Arguments for one gateway call that runs the given sub-commands."""
    steps = [{'tool_slug': slug, 'arguments': {}} for slug in slugs]
    return {'tools': steps, 'sync_response_to_workbench': False}


def classed(tool, args):
    return mcp_catalog.classify(composio, tool, args)


def gateway_class(*slugs):
    return classed(GATEWAY, run_args(*slugs))


def links_args(**toolkit):
    return {'toolkits': [toolkit]}


# Part 1: classing each sub-command.
READS = [
    'GOOGLECALENDAR_EVENTS_LIST',
    'GOOGLECALENDAR_FIND_EVENT',
    'GOOGLECALENDAR_LIST_CALENDARS',
    'GOOGLECALENDAR_EVENTS_GET',
    'GMAIL_FETCH_EMAILS',
    'GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID',
    'GOOGLEDRIVE_FIND_FILE',
    'GOOGLESHEETS_BATCH_GET',
    'YOUTUBE_LIST_USER_PLAYLISTS',
]
NOT_SURELY_READS = [
    'GOOGLECALENDAR_PATCH_EVENT',
    'GOOGLECALENDAR_UPDATE_EVENT',
    'GMAIL_SEND_EMAIL',
    'GOOGLECALENDAR_DELETE_EVENT',
    'GMAIL_LIST_AND_DELETE',
    'GOOGLECALENDAR_EVENTS_INSTANCES',
    'FACEBOOK_CREATE_POST',
    'LAMGI_KHONG_RO',
]
for slug in READS:
    check(f'{slug} là lệnh đọc, xếp read', gateway_class(slug) == 'read', gateway_class(slug))
for slug in NOT_SURELY_READS:
    check(
        f'{slug} không chắc là đọc, nên không xếp read',
        gateway_class(slug) != 'read',
        gateway_class(slug),
    )
check(
    'lẫn đọc với ghi thì lấy mức nặng nhất',
    gateway_class('GOOGLECALENDAR_EVENTS_LIST', 'GMAIL_SEND_EMAIL') == 'danger',
)
check('danh sách lệnh trống thì fail-closed', classed(GATEWAY, {'tools': []}) == 'danger')
check('không có danh sách lệnh thì fail-closed', classed(GATEWAY, {}) == 'danger')
check(
    'lệnh không có tool_slug thì fail-closed',
    classed(GATEWAY, {'tools': [{'arguments': {}}]}) == 'danger',
)
check(
    'khi liệt kê (args=None) cổng được tính là đọc để còn hiện ra', classed(GATEWAY, None) == 'read'
)

check(
    'MANAGE_CONNECTIONS với list là read',
    classed(LINKS, links_args(name='gmail', action='list')) == 'read',
)
check(
    'MANAGE_CONNECTIONS không ghi action (mặc định là add) thì write',
    classed(LINKS, links_args(name='gmail')) == 'write',
)
check(
    'MANAGE_CONNECTIONS với remove là write',
    classed(LINKS, links_args(name='gmail', action='remove', account_id='x')) == 'write',
)
check('REMOTE_BASH vẫn là danger', classed(SHELL, {'command': 'ls'}) == 'danger')
check('SEARCH_TOOLS vẫn là read', classed('COMPOSIO_SEARCH_TOOLS', {'queries': []}) == 'read')


def allowed(conn_level, job_level, tool, args):
    return mcp_catalog.allowed(composio, conn_level, job_level, tool, args)


passed, _why = allowed('readonly', 'full', GATEWAY, run_args('GOOGLECALENDAR_EVENTS_LIST'))
check('Chỉ đọc cho qua lệnh đọc lịch', passed)
mixed = run_args('GOOGLECALENDAR_EVENTS_GET', 'GOOGLECALENDAR_PATCH_EVENT')
passed, why = allowed('readonly', 'full', GATEWAY, mixed)
check('Chỉ đọc chặn lệnh sửa lịch', not passed)
check(
    'câu báo chỉ tên lệnh con bị chặn, không kể lệnh đọc',
    'GOOGLECALENDAR_PATCH_EVENT' in why and 'GOOGLECALENDAR_EVENTS_GET' not in why,
    why,
)
passed, _why = allowed('safe', 'full', LINKS, links_args(name='notion'))
check('Ghi nháp nối thêm app mới được', passed)
passed, _why = allowed('full', 'full', GATEWAY, run_args('GMAIL_SEND_EMAIL'))
check('Toàn quyền chạy được mọi lệnh', passed)
passed, _why = allowed('full', 'suggest', GATEWAY, run_args('GMAIL_SEND_EMAIL'))
check('loop mức suggest vẫn không gửi được dù kết nối Toàn quyền', not passed)
passed, _why = allowed('full', 'suggest', GATEWAY, run_args('GMAIL_FETCH_EMAILS'))
check('loop mức suggest đọc mail được', passed)


# Part 2: at Read-only the hub SHOWS both gateway tools and still blocks writes when called.
calls_made = []


class RecordingPool:
    async def call_tool(self, spec, tool, args):
        calls_made.append((tool, args))
        return 'OK'


SERVER_TOOLS = {
    'COMPOSIO_SEARCH_TOOLS': 'Tìm tool. User has manually connected the apps: gmail, googlecalendar.',
    GATEWAY: 'Chạy tool',
    LINKS: 'Quản lý kết nối',
    SHELL: 'Chạy shell',
}
LINK_INFO = {'id': 'cp1', 'namespace': 'composio', 'label': 'Composio', 'connector_id': 'composio'}
STORED = {
    **LINK_INFO,
    'slug': 'composio',
    'perm': 'readonly',
    'transport': 'http',
    'url': 'https://connect.composio.dev/mcp',
    'headers': {},
    'env': {},
    'deny_tools': [],
}


async def fake_discover(conns, bo_qua=None):
    spec = {'transport': 'http', 'url': STORED['url'], 'headers': {}}
    tools, route = [], {}
    for name, description in SERVER_TOOLS.items():
        fn = f'composio__{name}'
        route[fn] = {
            'spec': spec,
            'tool': name,
            'conn': {**LINK_INFO, 'perm': 'readonly', 'deny_tools': []},
        }
        tools.append(
            {
                'fn': fn,
                'server': 'composio',
                'name': name,
                'description': description,
                'schema': EMPTY_SCHEMA,
                'conn_id': 'cp1',
                'connector_id': 'composio',
                'namespace': 'composio',
                'label': 'Composio',
            }
        )
    return tools, route


mcp_store.resolved = lambda enabled_only=True: [STORED]
mcp_client.discover_resolved = fake_discover
mcp_client.pool = RecordingPool()
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
config.read_settings = lambda: {'mcp': {'lazy_tools': 'off'}}
mcp_hub._cache.clear()

tools, route = asyncio.run(mcp_hub.discover_all('full', include_plugins=False, force_refresh=True))
listed = {tool['name'] for tool in tools}
check('Chỉ đọc vẫn hiện cổng chạy lệnh', GATEWAY in listed, sorted(listed))
check('Chỉ đọc vẫn hiện quản lý kết nối (để kể tài khoản)', LINKS in listed)
check('shell từ xa vẫn bị giấu ở Chỉ đọc', SHELL not in listed)


def call(tool, args):
    return asyncio.run(mcp_client.call_route(route, f'composio__{tool}', args))


reply = call(GATEWAY, run_args('GOOGLECALENDAR_EVENTS_LIST'))
check(
    'lệnh đọc lịch đi tới Composio',
    reply == 'OK' and calls_made and calls_made[-1][0] == GATEWAY,
    reply,
)
seen_before = len(calls_made)
reply = call(GATEWAY, run_args('GOOGLECALENDAR_PATCH_EVENT'))
check(
    'lệnh sửa lịch bị chặn, không tới Composio',
    reply.startswith('ERROR:') and len(calls_made) == seen_before,
    reply,
)
reply = call(LINKS, links_args(name='gmail', action='list'))
check('kể tài khoản gmail đi tới Composio', reply == 'OK', reply)


# Part 3: lazy tool search keeps the whole description for the top results.
def pool_entry(name, description):
    return {
        'fn': f'composio__{name}',
        'name': name,
        'namespace': 'composio',
        'label': 'Composio',
        'description': description,
        'schema': EMPTY_SCHEMA,
    }


search_blurb = (
    'Tool Server Info: Composio connects 500+ apps. '
    + 'x' * 1100
    + ' User has manually connected the apps: gmail, googlecalendar.'
)
candidates = [pool_entry('COMPOSIO_SEARCH_TOOLS', search_blurb)]
candidates += [pool_entry(f'KHAC_{i}', 'composio khác ' + 'y' * 900) for i in range(6)]
config.read_settings = lambda: {'mcp': {'lazy_tools': 'on', 'lazy_top_k': 8}}
_lazy_tools, lazy_route = mcp_hub._lazy_tools_and_route([], {}, candidates, {}, 8)
search = lazy_route[mcp_hub._LAZY_SEARCH]['call']
found = json.loads(asyncio.run(search({'query': 'composio connected apps'})))
descriptions = {hit['name']: hit['description'] for hit in found['tools']}
check(
    'kết quả đầu còn giữ dòng app đã nối',
    'manually connected the apps: gmail' in descriptions.get('composio__COMPOSIO_SEARCH_TOOLS', ''),
)
later = list(descriptions.values())[mcp_hub._SO_KQ_DAY_DU :]
check('các kết quả sau vẫn bị cắt gọn', all(len(text) <= mcp_hub._MO_TA_GON for text in later))

if misses:
    raise SystemExit(f'{len(misses)} FAIL')
print('Tất cả xanh')
