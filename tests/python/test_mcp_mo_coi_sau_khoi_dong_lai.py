"""stdio MCP processes left over from a previous server run are cleaned up.

    python tests/run.py mcp_mo_coi      (no network; starts a few sleeping python processes)

Seen with the "Naota An" bot, which went silent in a Zalo group from 21:09. The
account had TWO `naota-zalo mcp start` processes: one from 20:49 and one the
server had opened again at 21:10. Zalo pushes messages to a single socket, the
bot read from the newer session, and that session received almost nothing.

What these checks hold in place:
  1. Every keyed stdio process is written to a ledger and removed from it on a
     clean close.
  2. A new server run cleans up what an earlier run left behind, once that
     earlier server is dead.
  3. Nothing is touched while the owning server is still alive (another server,
     or a test run sharing the same STATE_DIR).
  4. A pid the OS has since handed to some other program is never killed (its
     command line no longer matches).
  5. If the session is closed at the very moment its process is being spawned,
     that process dies too instead of becoming an orphan.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import subprocess
import sys
import tempfile
import time

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-mocoi-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_client  # noqa: E402
import mcp_orphans  # noqa: E402

failed_labels = []

# Each fake MCP server is a python that sleeps; the tag makes its command line unique.
SLEEPER_CODE = 'import time; time.sleep(600)  # naota-mcp-mo-coi-{}'


def verify(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


async def child_exits(proc, timeout=10.0):
    """Wait for one of our own children via asyncio, which also reaps it (no zombie)."""
    try:
        await asyncio.wait_for(proc.wait(), timeout)
        return True
    except Exception:
        return not mcp_orphans.pid_alive(proc.pid)


def pid_of_finished_process():
    """A pid that certainly belonged to a process which has already exited."""
    finished = subprocess.Popen([sys.executable, '-c', 'pass'])
    finished.wait()
    return finished.pid


def start_sleeper(comment):
    return subprocess.Popen([sys.executable, '-c', f'import time; time.sleep(60){comment}'])


async def open_session(key, tag):
    session = mcp_client.McpStdioSession(sys.executable, ['-c', SLEEPER_CODE.format(tag)], key=key)
    await session.start()
    return session


async def reap_with_edited_ledger(edit):
    """Rewrite the ledger as an earlier server run might have left it, then reap."""
    ledger = mcp_orphans._load()
    edit(ledger)
    mcp_orphans._save(ledger)
    mcp_orphans._reset_for_tests()
    return await asyncio.to_thread(mcp_orphans.reap_all)


async def check_ledger_bookkeeping():
    session = await open_session('zalo-a', 'a')
    ledger = mcp_orphans._load()
    recorded_pid = ledger.get('zalo-a', {}).get('pid')
    verify(
        'a keyed stdio process is written to the ledger', recorded_pid == session.proc.pid, ledger
    )
    await session.close()
    ledger = mcp_orphans._load()
    verify('a clean close removes it from the ledger', 'zalo-a' not in ledger, ledger)


async def check_dead_owner_is_reaped():
    session = await open_session('zalo-b', 'b')

    def as_after_crash(ledger):
        ledger['zalo-b'].update(owner='doi-truoc', server_pid=pid_of_finished_process())

    reaped = await reap_with_edited_ledger(as_after_crash)
    verify(
        'CANARY: a process left by an earlier server run is reaped',
        reaped == ['zalo-b'] and await child_exits(session.proc),
        reaped,
    )
    verify('and it leaves the ledger', 'zalo-b' not in mcp_orphans._load())


async def check_live_owner_is_left_alone():
    session = await open_session('zalo-c', 'c')
    session_pid = session.proc.pid
    other_server = start_sleeper('')

    # A genuine second server records its own start time; a live pid with a
    # different start time would mean the pid had been reused.
    def owned_by_live_server(ledger):
        ledger['zalo-c'].update(
            owner='server-khac',
            server_pid=other_server.pid,
            server_start=mcp_orphans._proc_start(other_server.pid),
        )

    reaped = await reap_with_edited_ledger(owned_by_live_server)
    verify(
        'nothing is reaped while the owning server lives',
        reaped == [] and mcp_orphans.pid_alive(session_pid),
        reaped,
    )
    verify('and the entry stays in the ledger', 'zalo-c' in mcp_orphans._load())
    other_server.kill()
    await session.close()


async def check_reused_pid_is_spared():
    unrelated = start_sleeper('  # chuong-trinh-khac')

    def points_at_unrelated_program(ledger):
        ledger['zalo-d'] = {
            'pid': unrelated.pid,
            'args': ['-c', SLEEPER_CODE.format('d')],
            'server_pid': pid_of_finished_process(),
            'owner': 'doi-truoc',
            'ts': time.time(),
        }

    reaped = await reap_with_edited_ledger(points_at_unrelated_program)
    verify(
        'CANARY: a pid now running a different command is NOT killed',
        reaped == [] and mcp_orphans.pid_alive(unrelated.pid),
        reaped,
    )
    unrelated.kill()


async def check_close_during_spawn():
    session = mcp_client.McpStdioSession(
        sys.executable, ['-c', SLEEPER_CODE.format('e')], key='zalo-e'
    )
    real_spawn = asyncio.create_subprocess_exec
    spawned = []

    async def spawn_then_close(*args, **kwargs):
        proc = await real_spawn(*args, **kwargs)
        spawned.append(proc)
        # The pool drops the session right here (invalidate), before close can see the process.
        await session.close()
        return proc

    asyncio.create_subprocess_exec = spawn_then_close
    error_text = ''
    try:
        await session.start()
    except ConnectionError as exc:
        error_text = str(exc)
    finally:
        asyncio.create_subprocess_exec = real_spawn

    verify('closing mid-spawn makes start report an error', bool(error_text), error_text)
    verify(
        'CANARY: and the freshly spawned process dies instead of being orphaned',
        spawned and await child_exits(spawned[0]),
        spawned,
    )
    ledger = mcp_orphans._load()
    verify(
        'a process that was killed is never written to the ledger', 'zalo-e' not in ledger, ledger
    )


async def main():
    await check_ledger_bookkeeping()
    await check_dead_owner_is_reaped()
    await check_live_owner_is_left_alone()
    await check_reused_pid_is_spared()
    await check_close_during_spawn()


asyncio.run(main())

print()
if failed_labels:
    print(f'{len(failed_labels)} FAIL')
    sys.exit(1)
print('ALL PASS')
