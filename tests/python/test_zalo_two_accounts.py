"""Two personal Zalo accounts on one Naota: signing in the second must not knock the first offline.

    python tests/run.py zalo_two_accounts      (no network; spawns a few sleeping dummy processes)

Field reports from 19-20/11/2026: two Zalo accounts, one bot each in two brains. As soon as the
second account signed in, the first bot's card said "another session of this account keeps
taking the Zalo connection" and never recovered. The QR sign-in saves its connection from a
worker thread, `mcp_hub.invalidate_cache` dropped every MCP session from there, and
`SessionPool._close_later` did nothing without a running loop. So the first account's
naota-zalo kept running outside the pool while the read loop started a second one on the same
HOME. Checks:
  1. a session dropped from a worker thread is closed on the loop that owns it;
  2. with no known loop, its process tree is killed immediately;
  3. invalidate_cache leaves an unchanged single-socket session (Zalo) running and still restarts
     everything else;
  4. scanning the QR with an already-connected account adds no second connection but renews that
     connection's session in place (a signed-out account used to be stuck: its card showed no QR
     and a fresh scan was refused as "already connected"), and Reconnect on a card renews only
     that card's own account.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo2-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import zalo_login  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


class FakeStdioSession:
    """Plays McpStdioSession: owns a real sleeping child process and has the same close/kill hooks."""

    def __init__(self):
        self.proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.closed_on_thread = None

    def _kill_tree(self):
        self.proc.kill()

    async def close(self):
        self.closed_on_thread = threading.get_ident()
        self._kill_tree()


def exited(process, wait=3.0):
    try:
        process.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        return False
    return True


def on_worker_thread(fn):
    worker = threading.Thread(target=fn)
    worker.start()
    worker.join()


def pool_entry(session, spec_hash=1):
    return {'obj': session, 'hash': spec_hash, 'last': time.time()}


# ---- 1 + 2. Dropping a session from a worker thread -------------------------------------------
async def drop_from_thread_with_loop():
    pool = mcp_client.SessionPool()
    # Any request teaches the pool which loop it runs on.
    pool._get({'key': 'warm', 'transport': 'http', 'url': 'http://127.0.0.1:9'})
    session = FakeStdioSession()
    pool._sessions['z1'] = pool_entry(session)
    on_worker_thread(lambda: pool.invalidate('z1', defer_if_starting=True))
    check('thread drop: the session left the pool', 'z1' not in pool._sessions)
    for _ in range(40):
        if session.closed_on_thread:
            break
        await asyncio.sleep(0.05)
    check(
        'thread drop: closed on the loop that runs the sessions',
        session.closed_on_thread == threading.get_ident(),
        session.closed_on_thread,
    )
    check('thread drop: its process is gone', exited(session.proc))


asyncio.run(drop_from_thread_with_loop())

loopless_pool = mcp_client.SessionPool()
orphan_session = FakeStdioSession()
loopless_pool._sessions['z1'] = pool_entry(orphan_session)
on_worker_thread(lambda: loopless_pool.invalidate('z1'))
check('no known loop: the process tree is killed at once', exited(orphan_session.proc))

# ---- 3. invalidate_cache spares an unchanged Zalo session -------------------------------------
ZALO_CONNECTOR = {'id': 'zalo', 'isolate_home': True}


def zalo_connection(conn_id, label):
    return {
        'id': conn_id,
        'connector_id': 'zalo',
        'transport': 'stdio',
        'command': 'npx',
        'args': ['mcp', 'start'],
        'env': {'HOME': f'/tmp/{conn_id}'},
        'connector': ZALO_CONNECTOR,
        'label': label,
    }


connections = [
    zalo_connection('z1', 'Zalo 1'),
    zalo_connection('z2', 'Zalo 2'),
    {
        'id': 'gs',
        'connector_id': 'sheets',
        'transport': 'stdio',
        'command': 'uvx',
        'args': ['gs'],
        'env': {},
        'connector': {'id': 'sheets'},
        'label': 'Sheets',
    },
]
real_resolved = mcp_store.resolved
real_list_connections = mcp_store.list_connections
real_pool = mcp_client.pool
mcp_store.resolved = lambda enabled_only=True: connections
mcp_store.list_connections = lambda *a, **k: [{'id': c['id']} for c in connections] + [
    {'id': 'off'}
]
test_pool = mcp_client.SessionPool()
mcp_client.pool = test_pool
sessions = {}
try:
    for conn in connections:
        sessions[conn['id']] = FakeStdioSession()
        spec_hash = mcp_client._spec_hash(mcp_client._conn_spec(conn))
        if conn['id'] == 'z2':
            spec_hash += 1  # z2's session was started from an older spec
        test_pool._sessions[conn['id']] = pool_entry(sessions[conn['id']], spec_hash)
    sessions['off'] = FakeStdioSession()
    test_pool._sessions['off'] = pool_entry(sessions['off'], 5)
    on_worker_thread(mcp_hub.invalidate_cache)

    def restarted(conn_id):
        return conn_id not in test_pool._sessions and exited(sessions[conn_id].proc)

    check(
        'invalidate_cache: the unchanged Zalo session keeps running',
        'z1' in test_pool._sessions and sessions['z1'].proc.poll() is None,
    )
    check(
        'invalidate_cache: a Zalo session started from another spec is restarted', restarted('z2')
    )
    check('invalidate_cache: other connectors restart as before', restarted('gs'))
    check("invalidate_cache: a disabled connection's session is closed", restarted('off'))
finally:
    for session in sessions.values():
        if session.proc.poll() is None:
            session.proc.kill()
    mcp_client.pool = real_pool
    mcp_store.resolved = real_resolved
    mcp_store.list_connections = real_list_connections

# ---- 4. The same account scanned twice --------------------------------------------------------
homes_root = tempfile.mkdtemp(prefix='zalo-homes-')
home_saved, home_scan_same, home_scan_other, home_empty_card = (
    os.path.join(homes_root, name) for name in ('one', 'two', 'three', 'four')
)


def cli_dir(home, *parts):
    return os.path.join(home, '.zalo-agent-cli', *parts)


def write_text(path, text):
    with open(path, 'w', encoding='utf-8') as handle:
        handle.write(text)


def write_registry(home, accounts):
    with open(cli_dir(home, 'accounts.json'), 'w', encoding='utf-8') as handle:
        json.dump(accounts, handle)


def credential(home, own_id):
    path = cli_dir(home, 'credentials', f'cred_{own_id}.json')
    if not os.path.isfile(path):
        return None
    with open(path, encoding='utf-8') as handle:
        return handle.read()


def registry(home):
    with open(cli_dir(home, 'accounts.json'), encoding='utf-8') as handle:
        return json.load(handle)


for home in (home_saved, home_scan_same, home_scan_other):
    os.makedirs(cli_dir(home, 'credentials'))
write_registry(home_saved, [{'ownId': '111', 'name': 'Shop A', 'active': True}])
write_text(cli_dir(home_scan_same, 'credentials', 'cred_111.json'), '')
write_text(cli_dir(home_scan_other, 'credentials', 'cred_222.json'), '')
check('account ids: read from the registry', zalo_login.account_ids(home_saved) == {'111'})
check('account ids: read from credential files', zalo_login.account_ids(home_scan_same) == {'111'})
check(
    'account ids: an empty folder has none',
    zalo_login.account_ids(os.path.join(homes_root, 'none')) == set(),
)

write_text(cli_dir(home_scan_same, 'credentials', 'cred_111.json'), '{"cookie": "fresh"}')
write_registry(home_scan_same, [{'ownId': '111', 'name': 'Shop A new', 'active': True}])
write_text(cli_dir(home_saved, 'history.jsonl'), '{}\n')
os.makedirs(home_empty_card)

added_connections = []
restart_requests = []
real_add_connection = mcp_store.add_connection
real_invalidate = mcp_client.pool.invalidate
SHOP_A_CONN = {'id': 'c1', 'connector_id': 'zalo', 'label': 'Shop A', 'env': {'HOME': home_saved}}
mcp_store.resolved = lambda enabled_only=True: [
    SHOP_A_CONN,
    {'id': 'c4', 'connector_id': 'zalo', 'label': 'Empty', 'env': {'HOME': home_empty_card}},
]


def record_add(connector_id, data):
    added_connections.append(data)
    return 'new', None


mcp_store.add_connection = record_add
mcp_client.pool.invalidate = lambda key, **kw: restart_requests.append((key, kw))


def finish_scan(home, event, target=None):
    sign_in = {'home': home, 'label': '', 'state': 'qr'}
    if target is not None:
        sign_in['target'] = target
    zalo_login._finish_ok(sign_in, event)
    return sign_in


SHOP_A_LOGIN = {'event': 'login_success', 'ownId': '111', 'name': 'Shop A'}
SHOP_B_LOGIN = {'event': 'login_success', 'ownId': '222', 'name': 'Shop B'}
try:
    sign_in = finish_scan(home_scan_same, SHOP_A_LOGIN)
    check('same account: no second connection', added_connections == [], added_connections)
    check(
        'same account: the scan renews the connection already saved',
        sign_in['state'] == 'done'
        and sign_in.get('renewed')
        and sign_in.get('conn_id') == 'c1'
        and sign_in.get('label') == 'Shop A',
        sign_in,
    )
    check(
        "renew: the fresh session lands in the connection's own folder",
        credential(home_saved, '111') == '{"cookie": "fresh"}',
    )
    check(
        'renew: that account is the active one there, under its new name',
        registry(home_saved) == [{'ownId': '111', 'name': 'Shop A new', 'active': True}],
        registry(home_saved),
    )
    check(
        'renew: the folder keeps its message history',
        os.path.isfile(cli_dir(home_saved, 'history.jsonl')),
    )
    check(
        'renew: naota-zalo restarts on it, never mid-send',
        restart_requests
        and restart_requests[-1][0] == 'c1'
        and restart_requests[-1][1].get('defer_if_busy'),
        restart_requests,
    )
    check(
        'renew: the sign-in folder is removed once the CLI exits', sign_in.get('drop_home') is True
    )

    sign_in = finish_scan(home_scan_same, {})
    check(
        'the same account is recognised from the new folder when the CLI printed no id',
        added_connections == [] and sign_in.get('renewed') and sign_in.get('conn_id') == 'c1',
        sign_in,
    )
    sign_in = finish_scan(home_scan_other, SHOP_B_LOGIN, target='c1')
    check(
        'Reconnect with a different account: refused, nothing changed',
        sign_in['state'] == 'error'
        and sign_in.get('wrong_account')
        and 'Shop A' in sign_in['error']
        and credential(home_saved, '222') is None
        and added_connections == [],
        sign_in,
    )
    sign_in = finish_scan(home_scan_same, {'event': 'login_success', 'ownId': '111'}, target='c4')
    check(
        'Reconnect on an empty card with an account connected elsewhere: refused as a duplicate',
        sign_in['state'] == 'error'
        and sign_in.get('duplicate')
        and 'Shop A' in sign_in['error']
        and credential(home_empty_card, '111') is None,
        sign_in,
    )
    sign_in = finish_scan(home_scan_other, SHOP_B_LOGIN, target='c4')
    check(
        'Reconnect on a card whose folder lost its session: renewed with the scanned account',
        sign_in['state'] == 'done'
        and sign_in.get('conn_id') == 'c4'
        and credential(home_empty_card, '222') == ''
        and registry(home_empty_card)[0]['ownId'] == '222'
        and added_connections == [],
        sign_in,
    )
    sign_in = finish_scan(
        home_scan_other, {'event': 'login_success', 'ownId': '222'}, target='gone'
    )
    check(
        'Reconnect on a connection deleted in the meantime: an error, no new connection',
        sign_in['state'] == 'error' and added_connections == [],
        sign_in,
    )
    shutil.rmtree(home_empty_card)
    mcp_store.resolved = lambda enabled_only=True: [SHOP_A_CONN]
    sign_in = finish_scan(home_scan_other, SHOP_B_LOGIN)
    check(
        'a different account: the connection is added',
        sign_in['state'] == 'done'
        and len(added_connections) == 1
        and added_connections[0]['config']['home_dir'] == home_scan_other
        and not sign_in.get('renewed'),
        (sign_in, added_connections),
    )
finally:
    mcp_store.resolved = real_resolved
    mcp_store.add_connection = real_add_connection
    mcp_client.pool.invalidate = real_invalidate

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
