"""Editing a self-added MCP: change the URL, swap a key, and DELETE headers/env no longer wanted.

    python tests/run.py sua_mcp_tu_them

`update_connection` used to only merge headers in: a header typed under the wrong name (say a
Composio key pasted into `Authorization` instead of `x-consumer-api-key`) stuck to the
connection, and the only way out was deleting the whole connection and starting over. The new
Edit form sends `prune: true` together with the full list of names to keep.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import tempfile
from pathlib import Path

import mcp_store  # noqa: E402
import secrets_store  # noqa: E402

_fails = []


def check(name, cond):
    mark = 'ok  ' if cond else 'FAIL'
    print(f'{mark} {name}')
    if not cond:
        _fails.append(name)


# Point the store at a throwaway folder so nothing touches the real connection list.
_tmp = Path(tempfile.mkdtemp(prefix='naota-mcp-sua-'))
mcp_store.STORE = _tmp / 'mcp_servers.json'
mcp_store._LEGACY_STORE = _tmp / 'khong-co.json'
mcp_store.CONFIG = _tmp / '.mcp_config.json'


def stored(cid):
    """(decrypted headers, decrypted env, raw row) of one saved connection."""
    row = next(conn for conn in mcp_store._load()['connections'] if conn['id'] == cid)
    plain = secrets_store.decrypt_map
    return plain(row.get('headers') or {}), plain(row.get('env') or {}), row


def edit(cid, **changes):
    mcp_store.update_server(cid, changes)
    return stored(cid)


sid = mcp_store.add_server(
    {
        'name': 'composio',
        'transport': 'http',
        'url': 'https://a.example/mcp',
        'auth': 'header',
        'headers': {'Authorization': 'ck_sai', 'x-trace': '1'},
    }
)
check('thêm được', bool(sid))

# The old style of edit (no prune) only merges, so every other caller keeps its behaviour.
hdrs = edit(sid, headers={'x-consumer-api-key': 'ck_dung'})[0]
check(
    'không prune thì chỉ gộp thêm',
    hdrs == {'Authorization': 'ck_sai', 'x-trace': '1', 'x-consumer-api-key': 'ck_dung'},
)

# The Edit form: drop Authorization, keep x-trace (an empty value keeps the old one), new URL.
hdrs, _, row = edit(
    sid, url='https://b.example/mcp', prune=True, headers={'x-consumer-api-key': '', 'x-trace': ''}
)
check(
    'prune xoá header đã bỏ, giữ giá trị cũ khi để trống',
    hdrs == {'x-trace': '1', 'x-consumer-api-key': 'ck_dung'},
)
check('đổi được URL', row['url'] == 'https://b.example/mcp')

# Switching to a local command: the old headers must all go and the new env comes in.
hdrs, env, row = edit(
    sid,
    transport='stdio',
    url='',
    command='npx',
    args=['-y', 'pkg'],
    prune=True,
    headers={},
    env={'TOKEN': 't1'},
)
check('đổi sang stdio: header cũ bị dọn', not hdrs)
check('đổi sang stdio: env mới được lưu', env == {'TOKEN': 't1'})
check(
    'đổi sang stdio: lệnh và tham số',
    (row['transport'], row['command'], row['args']) == ('stdio', 'npx', ['-y', 'pkg']),
)
public = mcp_store.get_connection(sid)
check(
    '_public chỉ lộ tên key, không lộ giá trị',
    public['env_keys'] == ['TOKEN'] and 't1' not in str(public),
)

if _fails:
    raise SystemExit(f'{len(_fails)} FAIL')
print('Tất cả xanh')
