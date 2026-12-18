"""A Zalo connection kicked out by another session, and replies Zalo never acknowledged.

    python tests/run.py zalo_eviction      (no network; on Linux it spawns a few sleeping dummy processes)

The reported case (bot Naota An): after an update the account's live socket was evicted right
after every re-login, naota-zalo backed off for up to five minutes, and the bot only heard
messages in the few seconds after each reconnect. Three hours of tags went unanswered while the
bot card stayed green, and some replies appeared in the bot's history without ever reaching the
customer. Checked here:
  1. the leftover-process ledger: a live pid with a different start time is NOT the old server,
     and a tarball URL also yields the package-name marker npx's node child carries;
  2. reap_same_home kills a second `... zalo ... mcp start` on the same HOME, but never one on
     another HOME, a plain CLI command on that HOME, or the process group we keep;
  3. the read-loop watch notices rapid closes in the MCP log, kills local rivals, flags the bot
     card and rings the owner once;
  4. a send naota-zalo calls a success but that has no message id counts as a failure.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import subprocess
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-evict-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_client  # noqa: E402
import mcp_orphans  # noqa: E402
import zalo_personal_channel as zc  # noqa: E402
from channels import zalo_personal as zp  # noqa: E402

failures = []


def check(name, cond, detail=''):
    suffix = f'  [{detail}]' if detail and not cond else ''
    print(('ok   ' if cond else 'FAIL ') + name + suffix)
    if not cond:
        failures.append(name)


TARBALL_URL = 'https://codeload.github.com/vuongtex/naota-zalo/tar.gz/refs/tags/v1.6.1'
HAS_PROC = os.name != 'nt' and os.path.isdir('/proc')

# ---- 1. The ledger ----------------------------------------------------------------------------
check(
    'markers: the last long argument plus the package name taken from a tarball URL',
    mcp_orphans._markers(['-y', '--prefer-offline', TARBALL_URL, 'mcp', 'start'])
    == [TARBALL_URL, '/naota-zalo/'],
)
check(
    'markers: an ordinary package keeps a single marker',
    mcp_orphans._markers(['-y', 'mcp-server-gsc']) == ['mcp-server-gsc'],
)
if HAS_PROC:
    parent_pid = os.getppid()  # certainly alive, and not this process
    check(
        'owner alive: same pid, same start time',
        mcp_orphans.owner_alive(
            {'server_pid': parent_pid, 'server_start': mcp_orphans._proc_start(parent_pid)}
        ),
    )
    check(
        'owner NOT alive: the pid now belongs to something that started at another time',
        not mcp_orphans.owner_alive({'server_pid': parent_pid, 'server_start': '1'}),
    )
    check(
        'owner alive when the record lacks a start time (older ledger)',
        mcp_orphans.owner_alive({'server_pid': parent_pid}),
    )
check('owner NOT alive: our own pid', not mcp_orphans.owner_alive({'server_pid': os.getpid()}))


def single_socket_home(args, home, key):
    session = mcp_client.McpStdioSession('npx', args, env={'HOME': home}, key=key)
    return session.single_socket_home()


check(
    'Zalo mcp start is a single-socket session',
    single_socket_home(['-y', TARBALL_URL, 'mcp', 'start'], '/tmp/zl', 'zl-1') == '/tmp/zl',
)
check('other servers are not', single_socket_home(['-y', 'mcp-server-gsc'], '/tmp/x', 'g') == '')
check(
    'a Zalo CLI command is not',
    single_socket_home(['-y', TARBALL_URL, 'msg', 'send'], '/tmp/zl', 'z') == '',
)

# ---- 2. reap_same_home against real processes -------------------------------------------------
if HAS_PROC:
    home_a = tempfile.mkdtemp(prefix='zl-a-')
    home_b = tempfile.mkdtemp(prefix='zl-b-')

    def sleeping_zalo_process(home, *words):
        return subprocess.Popen(
            [sys.executable, '-c', 'import time; time.sleep(60)', 'naota-zalo', *words],
            env=dict(os.environ, HOME=home),
            start_new_session=True,
        )

    rival = sleeping_zalo_process(home_a, 'mcp', 'start')
    kept = sleeping_zalo_process(home_a, 'mcp', 'start')
    elsewhere = sleeping_zalo_process(home_b, 'mcp', 'start')
    cli_command = sleeping_zalo_process(home_a, 'msg', 'send-image')
    time.sleep(0.3)
    killed = mcp_orphans.reap_same_home(home_a, keep_pgids=(kept.pid,))
    time.sleep(0.3)
    check(
        'the rival on the same HOME is killed',
        rival.poll() is not None and rival.pid in killed,
        (killed, rival.poll()),
    )
    check('the kept group survives', kept.poll() is None)
    check('another HOME survives', elsewhere.poll() is None)
    check('a plain CLI command on the same HOME survives', cli_command.poll() is None)
    for survivor in (kept, elsewhere, cli_command):
        survivor.kill()
        survivor.wait()
    check('no HOME given: nothing is killed', mcp_orphans.reap_same_home('') == [])
else:
    print('skip reap_same_home (no /proc)')


# ---- 3. The read-loop watch -------------------------------------------------------------------
def close_line(reconnect, rapid):
    return (
        '[mcp] Connection closed (code: 1000). Re-login in 300s... '
        f'(reconnect #{reconnect}, rapid #{rapid})'
    )


check(
    'thrash_of reads the most recent close line',
    zc.thrash_of(['x', close_line(7, 4), 'y']) == (7, 4),
)
check('thrash_of: nothing to report', zc.thrash_of(['[mcp] Reconnected (#2)']) is None)

mcp_session = {'lines': [], 'pid': 4242}
reap_calls = []
owner_rings = []


def record_reap(home, keep_pgids=()):
    reap_calls.append((home, tuple(keep_pgids)))
    return [99]


async def record_ring(*args, **kwargs):
    owner_rings.append(args[1] if len(args) > 1 else kwargs)


mcp_client.pool.session_pid = lambda key: mcp_session['pid']
mcp_client.pool.stderr_lines = lambda key: list(mcp_session['lines'])
mcp_orphans.reap_same_home = record_reap
zc.NOTIFY_OWNER = record_ring
ACCOUNT = {'id': 'zl-1', 'label': 'Naota An', 'env': {'HOME': '/tmp/zl'}}


async def inspect_log(lines):
    mcp_session['lines'] = lines
    zc._soi_tranh_phien(ACCOUNT)
    await asyncio.sleep(0)


def watch(*lines):
    asyncio.run(inspect_log(list(lines)))


watch(close_line(1, 1))
check(
    'a single quick close is not a rival',
    not reap_calls and not owner_rings and not zc.evicted_recently('zl-1'),
)
watch(close_line(1, 1), close_line(2, 3))
check(
    'rapid closes: local rivals are reaped, keeping our own group',
    reap_calls == [('/tmp/zl', (4242,))],
    reap_calls,
)
check('rapid closes: the bot card shows the eviction', zc.evicted_recently('zl-1'))
check(
    'rapid closes: the owner is told once',
    len(owner_rings) == 1 and 'Naota An' in str(owner_rings[0]),
    owner_rings,
)
watch(close_line(1, 1), close_line(2, 3))
check('the same log line is acted on only once', len(reap_calls) == 1 and len(owner_rings) == 1)
watch(close_line(3, 4))
check(
    'a fresh rapid close reaps again but does not ring again within the quiet gap',
    len(reap_calls) == 2 and len(owner_rings) == 1,
)
mcp_session['pid'] = 5555
watch(close_line(1, 3))
check('a new MCP process with its own counters is watched afresh', len(reap_calls) == 3)

# ---- 4. A send Zalo never confirmed -----------------------------------------------------------
send_reply = {'value': None}


async def fake_mcp(conn, tool, args):
    return send_reply['value']


zc._goi = fake_mcp


def send_once(reply):
    send_reply['value'] = reply
    return asyncio.run(zp._gui_mot({'id': 'zl-1'}, 'u1', 'Dạ', 'private'))


ok, err = send_once({'success': True, 'messageId': None})
check('success without a message id counts as a failure', ok is False and err, (ok, err))
check(
    'success with a message id counts as sent',
    send_once({'success': True, 'messageId': '123'})[0] is True,
)
check(
    'an MCP that never reports ids is trusted as before',
    send_once({'success': True})[0] is True,
)

with open(__file__, encoding='utf-8') as this_file:
    check('no em dash in this file', chr(0x2014) not in this_file.read())

if failures:
    print(f'\n{len(failures)} FAIL')
    sys.exit(1)
print('\nPASS')
