"""A connector that needs a browser on the Naota machine must not strand a public-domain user.

    python tests/run.py can_trinh_duyet_local

The google-workspace connector runs workspace-mcp, a library that does its own OAuth with the
callback FIXED at http://localhost:8000/oauth2callback. When Naota is reached through a public
domain, Google sends the USER's browser back to their own localhost, where nothing listens:
ERR_CONNECTION_REFUSED, with not a word about why. /connect/add now stops that case with an
explanation (the can_force pattern of POST /reminders), while LAN and localhost go through,
because a machine running Naota there is usually a desktop with a screen.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import inspect
import json
import sys

wrong = []


def check(label, passed, got=''):
    note = f'  [{got}]' if got and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        wrong.append(label)


def load_json(*parts):
    return json.loads(ROOT.joinpath(*parts).read_text(encoding='utf-8'))


# Part 1: the catalog sets the flag on the right connectors.
catalog = load_json('system', 'mcp-catalog.json')
entries = catalog if isinstance(catalog, list) else catalog.get('connectors') or []
connectors = {entry.get('id'): entry for entry in entries if isinstance(entry, dict)}
for connector_id in ('google-workspace', 'google-tasks'):
    flag = connectors.get(connector_id, {}).get('needs_local_browser')
    check(
        f'{connector_id} có needs_local_browser (cùng workspace-mcp, cùng callback localhost)',
        flag is True,
    )

# Part 2: host_kieu_local tells public from local.
import web_security  # noqa: E402

HOSTS = {
    'localhost': True,
    '127.0.0.1:7777': True,
    '[::1]:7777': True,
    '192.168.1.5:7777': True,
    '10.0.0.2': True,
    'mymac.local': True,
    'naota.example.com': False,
    'https://naota.shop-mau.vn': False,
    '8.8.8.8:7777': False,
}
for host, is_local in HOSTS.items():
    check(
        f'host_kieu_local({host!r}) == {is_local}', web_security.host_kieu_local(host) is is_local
    )

# Part 3: /connect/add blocks the right case, using the can_force pattern.
import main  # noqa: E402

handler_src = ''.join(
    inspect.getsource(fn) for fn in (main.connect_add, main._local_browser_blocker)
)
check('connect_add lấy cờ needs_local_browser từ catalog', 'needs_local_browser' in handler_src)
check(
    'chặn theo host NGƯỜI DÙNG THẤY (external_base, sau reverse proxy)',
    'external_base' in handler_src and 'x-forwarded-host' in handler_src,
)
check('trả can_force như POST /reminders, không chặn hẳn', '"can_force": True' in handler_src)
check(
    'force=true thì cho qua (desktop có màn hình vào qua LAN hay tên miền)',
    'data.get("force")' in handler_src,
)
check('lời chặn chỉ lối khác (thẻ Lịch/Gmail riêng cho VPS)', 'Gmail riêng' in handler_src)

# Part 4: the frontend sends force and turns the button into a confirmation.
console = ROOT.joinpath('dashboard', 'console.js').read_text(encoding='utf-8')
check(
    'console.js gửi force khi người dùng xác nhận lần hai',
    'force: !!modal._forceAdd' in console and 'modal._forceAdd = true' in console,
)
# The wording now lives in the i18n dictionary: console.js uses the key and the Vietnamese
# sentence sits in vi.json, so both halves are checked, the key in the UI and its text.
vi = load_json('dashboard', 'i18n', 'vi.json')
check(
    'console.js đổi nút thành lời xác nhận khi có can_force',
    'cs.cn_force_add' in console and 'Tôi hiểu, vẫn kết nối' in vi.get('cs.cn_force_add', ''),
)

print()
if wrong:
    print(f'{len(wrong)} test HỎNG: ' + ', '.join(wrong))
    sys.exit(1)
print('Tất cả test can_trinh_duyet_local đã qua.')
