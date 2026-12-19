"""A personal Zalo account that Zalo signed out: say it plainly and let the card sign it in again.

    python tests/run.py zalo_signed_out      (offline)

From the field: the Test button said "Could not connect (RuntimeError: process closed stdout
([mcp] ... Failed to start MCP server: Not logged in. Run: naota-zalo login)). Check the key/URL
or try again." naota-zalo signs in with the session stored in its folder and, when Zalo rejects
that session, only prints "Not logged in". There is no key or URL to check; the card's Reconnect
opened a key form without any field, and scanning the same account again from Add was refused as
"already connected". This file checks that:
  1. the health check and the Test button name the real cause, depending on whether any session
     was ever saved;
  2. other connectors and other errors keep the class they had;
  3. a sign-in can aim at a saved Zalo connection, and an unknown one is refused before a CLI runs;
  4. the pool can restart a session after its running tool call instead of killing the call;
  5. Reconnect on the card (and "sign in again" in its menu) opens the QR for THAT connection.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-zalo-out-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import connect_health  # noqa: E402
import localefmt  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import zalo_login  # noqa: E402

failures = []


def check(label, passed, detail=''):
    suffix = ''
    if detail and not passed:
        suffix = '  [' + str(detail) + ']'
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


def read_repo(*parts):
    with open(os.path.join(*parts), encoding='utf-8') as handle:
        return handle.read()


def code_block(source, start_marker, end_marker):
    """The text from `start_marker` up to the next `end_marker`."""
    tail = source[source.index(start_marker) :]
    return tail[: tail.index(end_marker)]


# What the Test button used to show, word for word.
CLI_ERROR = (
    'RuntimeError: process đóng stdout ([mcp] Config loaded: {"maxMessagesPerPoll":20} | [mcp] '
    'Thread name cache init failed (non-fatal): Not logged in. Run: naota-zalo login | [mcp] '
    'Failed to start MCP server: Not logged in. Run: naota-zalo login)'
)

homes_root = tempfile.mkdtemp(prefix='zalo-out-homes-')
home_with_session = os.path.join(homes_root, 'saved')
home_without_session = os.path.join(homes_root, 'empty')
credentials_dir = os.path.join(home_with_session, '.zalo-agent-cli', 'credentials')
os.makedirs(credentials_dir)
open(os.path.join(credentials_dir, 'cred_111.json'), 'w').close()
os.makedirs(home_without_session)
# One connection names its folder through env HOME, the other through config.home_dir.
saved_conn = {
    'id': 'z1',
    'connector_id': 'zalo',
    'label': 'Shop',
    'env': {'HOME': home_with_session},
}
empty_conn = {
    'id': 'z2',
    'connector_id': 'zalo',
    'label': 'Shop 2',
    'config': {'home_dir': home_without_session},
}

# ---- 1. The cause, said in words ----
error_kind, error_text = connect_health.classify_error(CLI_ERROR, saved_conn)
check(
    'a rejected saved session is a sign-in problem, so the card offers Reconnect',
    error_kind == 'auth',
    error_kind,
)
check(
    'a rejected saved session: Zalo signed it out, scan again',
    error_text == connect_health.ZALO_SIGNED_OUT,
    error_text,
)
error_kind, error_text = connect_health.classify_error(CLI_ERROR, empty_conn)
check(
    'no session in the folder says exactly that (folder taken from config.home_dir too)',
    error_kind == 'auth' and error_text == connect_health.ZALO_NO_SESSION,
    (error_kind, error_text),
)
for vietnamese in (connect_health.ZALO_SIGNED_OUT, connect_health.ZALO_NO_SESSION):
    english = connect_health._EN.get(vietnamese)
    check(
        'the message has an English version',
        vietnamese in connect_health._EN and english != vietnamese,
    )
    lowered = vietnamese.lower()
    check(
        'the message never points the owner at a key or a URL',
        'key' not in lowered and 'url' not in lowered,
    )
    both = vietnamese + connect_health._EN[vietnamese]
    check('no em dash or en dash in either language', '\u2014' not in both and '\u2013' not in both)

original_chu = localefmt.chu
try:
    localefmt.chu = lambda vi, en: en
    check(
        'shown() follows the interface language',
        connect_health.shown(connect_health.ZALO_SIGNED_OUT)
        == connect_health._EN[connect_health.ZALO_SIGNED_OUT],
    )
finally:
    localefmt.chu = original_chu

# ---- 2. Everything else keeps its class ----
other_kind, other_text = connect_health.classify_error(
    CLI_ERROR, {'id': 'g', 'connector_id': 'github'}
)
check(
    'the same words from another connector are not taken for Zalo',
    other_kind != 'auth' or other_text != connect_health.ZALO_SIGNED_OUT,
)
check(
    'a different Zalo error keeps its own class',
    connect_health.classify_error('ConnectError: timed out', saved_conn)[0] == 'net',
)


async def press_test_button():
    """Run validate_connection with a pool whose tool listing fails like the signed out CLI."""
    kept_resolved = mcp_store.resolved
    kept_list_tools = mcp_client.pool.list_tools
    stdio_conn = dict(
        saved_conn,
        transport='stdio',
        command='npx',
        args=['-y', 'naota-zalo', 'mcp', 'start'],
        headers={},
    )

    async def list_tools_fails(spec, fresh=False):
        raise RuntimeError(CLI_ERROR[len('RuntimeError: ') :])

    mcp_store.resolved = lambda enabled_only=True: [stdio_conn]
    mcp_client.pool.list_tools = list_tools_fails
    try:
        return await mcp_hub.validate_connection('z1')
    finally:
        mcp_store.resolved = kept_resolved
        mcp_client.pool.list_tools = kept_list_tools


test_result = asyncio.run(press_test_button())
check(
    "the Test button names the sign-out instead of 'check the key/URL'",
    not test_result['ok']
    and test_result['error'] == connect_health.shown(connect_health.ZALO_SIGNED_OUT),
    test_result,
)

# ---- 3. Signing in again for a saved connection ----
kept_resolved = mcp_store.resolved
mcp_store.resolved = lambda enabled_only=True: [saved_conn]
try:
    reply = zalo_login.start(conn_id='nope')
    check(
        'an unknown connection is refused before any CLI starts',
        not reply.get('ok') and not zalo_login._sessions,
        reply,
    )
    check(
        'only Zalo connections are searched',
        zalo_login._connection('z1') == saved_conn and zalo_login._connection('g') is None,
    )
finally:
    mcp_store.resolved = kept_resolved
check(
    'the start endpoint forwards the connection id',
    'conn_id=_blank_to_none(data.get("conn_id"))' in read_repo(SERVER, 'main.py'),
)


# ---- 4. Restarting after the running call ----
class ClosableSession:
    async def close(self):
        pass


def session_entry(**extra):
    entry = {'obj': ClosableSession(), 'hash': 1, 'last': 0}
    entry.update(extra)
    return entry


pool = mcp_client.SessionPool()
pool._sessions['busy'] = session_entry(ban=1)
pool.invalidate('busy', defer_if_starting=True, defer_if_busy=True)
check(
    'a session in the middle of a tool call is only marked, not killed',
    'busy' in pool._sessions and pool._sessions['busy']['stale'],
)
pool._sessions['idle'] = session_entry()
pool.invalidate('idle', defer_if_starting=True, defer_if_busy=True)
check('an idle session is closed right away', 'idle' not in pool._sessions)
pool._sessions['busy2'] = session_entry(ban=1)
pool.invalidate('busy2')
check('without the flags invalidate works as it always did', 'busy2' not in pool._sessions)

# Both the renewal and the status poll refresh the hub afterwards (`invalidate_cache`). A marked
# session no longer has "the same spec", so the hub used to close it right there, mid call, and
# undo the deferral checked above.
kept_pool = mcp_client.pool
kept_store = (mcp_store.list_connections, mcp_store.resolved)
closed_sessions = []
hub_pool = mcp_client.SessionPool()
hub_pool._close_later = closed_sessions.append
mcp_client.pool = hub_pool
mcp_store.list_connections = lambda *args, **kwargs: [{'id': 'z1'}, {'id': 'z2'}]
mcp_store.resolved = lambda *args, **kwargs: []
try:
    hub_pool._sessions['z1'] = session_entry(ban=1, stale=True)
    hub_pool._sessions['z2'] = session_entry()
    mcp_hub.invalidate_cache()
    check(
        'a hub refresh leaves a marked session running its tool call',
        'z1' in hub_pool._sessions
        and hub_pool._sessions['z1'].get('stale')
        and len(closed_sessions) == 1,
        closed_sessions,
    )
    check('a hub refresh still closes an idle session', 'z2' not in hub_pool._sessions)
    hub_pool._sessions['z1']['ban'] = 0
    hub_pool._sweep()
    check(
        'the marked session closes once its call has ended',
        'z1' not in hub_pool._sessions and len(closed_sessions) == 2,
    )
finally:
    mcp_client.pool = kept_pool
    mcp_store.list_connections, mcp_store.resolved = kept_store

# The session file stays owner-only even if an earlier crash left a readable .tmp beside it.
if os.name == 'posix':
    cred_path = os.path.join(tempfile.mkdtemp(prefix='naota-zalo-tmp-'), 'cred_1.json')
    leftover = cred_path + '.tmp'
    with open(leftover, 'w') as handle:
        handle.write('old')
    os.chmod(leftover, 0o644)
    zalo_login._write_private(cred_path, '{"cookie": "x"}')
    mode = os.stat(cred_path).st_mode
    check(
        'a leftover .tmp does not leave the session file readable by others',
        (mode & 0o777) == 0o600 and not os.path.exists(leftover),
        oct(mode),
    )

# ---- 5. The card in the dashboard ----
console_js = read_repo(ROOT, 'dashboard', 'console.js')
reconnect_fn = code_block(console_js, 'function reconnectAccount(', '\n\t}\n')
check(
    'Reconnect on a Zalo card opens the QR for that connection',
    "connector.auth_type === 'qr' && !connector.qr_login" in reconnect_fn
    and 'openQrFlow(node, connector, false, conn)' in reconnect_fn,
)
qr_fn = code_block(console_js, 'function openQrFlow(', '\n\tfunction ')
check('the QR dialog sends the connection id', '{ conn_id: retry.id }' in qr_fn)
check(
    'a renewed connection is not offered its store pack again',
    'if (!status.renewed) moiGoiDiKem' in qr_fn,
)
for language in ('vi', 'en'):
    strings = json.loads(read_repo(ROOT, 'dashboard', 'i18n', f'{language}.json'))
    wanted = ('cs.cn_qr_relogin_head', 'cs.cn_renewed', 'cs.cn_qr_relogin_note')
    check(f'{language}: the dialog strings exist', all(strings.get(key) for key in wanted))

print()
if failures:
    print(f'{len(failures)} FAIL')
    sys.exit(1)
print('all ok')
