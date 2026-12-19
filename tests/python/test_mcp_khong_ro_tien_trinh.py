"""Closing a stdio MCP session has to kill the ENTIRE process tree, not only the launcher.

Run with `python tests/run.py mcp_khong_ro_tien_trinh` (offline).

What happened on a Hostinger VPS: stdio commands are often launchers (uvx, npx) whose child
is the real server. close() used to call proc.kill() on the launcher alone, so the real server
became an orphan (PPid=1) and never went away. Worse, _IDLE_TTL was equal to HEALTH_INTERVAL
(600), so a session got swept just before every health round and each round spawned a fresh
process. Twenty hours later there were 100 mcp-google-sheets processes, 96 of them orphans,
holding 6.9 of the VPS's 7.9 GB of RAM.

No mocks for the tree part: a REAL tree (bash with a sleeping grandchild) is built, because
"does the grandchild die as well" is precisely what needs proving.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
from pathlib import Path

if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import connect_health  # noqa: E402
import mcp_client  # noqa: E402

failed_labels = []

# The grandchild sends its output to /dev/null. Holding on to the inherited stdout pipe would
# make asyncio's Process.wait() wait for that pipe to close as well as for the exit code, and
# the test would never finish.
DETACHED_SLEEP = 'sleep 300 >/dev/null 2>&1 & echo $!'
SETTLE_SECONDS = 0.3


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


def intervals_do_not_resonate():
    # With equal values the session is swept right before the health round shows up, so every
    # round rebuilds the server. A TTL longer than the interval lets the health round itself
    # keep the session warm.
    expect(
        'CANARY: _IDLE_TTL > HEALTH_INTERVAL (no sweep-then-rebuild resonance)',
        mcp_client._IDLE_TTL > connect_health.HEALTH_INTERVAL,
    )


def _zombie_or_missing(pid):
    """Read /proc for a process that still answers signals: zombie or already vanished?"""
    try:
        status = Path(f'/proc/{pid}/status').read_text(encoding='utf-8')
    except FileNotFoundError:
        return True
    except Exception:
        return False
    return 'State:\tZ' in status


def is_gone(pid):
    """True once the process is gone, or is a zombie still waiting to be reaped.

    os.kill(pid, 0) also succeeds on a zombie, so it cannot decide alone: an orphaned
    grandchild is handed to PID 1, which inside a container may take its time reaping. The
    corpse stays listed but its memory is already released, and that is all the fix wants.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return _zombie_or_missing(pid)


async def start_launcher(script, label):
    """Run bash as the launcher; its first output line is the grandchild's pid."""
    session = mcp_client.McpStdioSession('bash', ['-c', script], label=label)
    await session.start()
    pid_line = await asyncio.wait_for(session.proc.stdout.readline(), timeout=10)
    return session, int(pid_line.strip())


async def close_and_settle(session):
    await session.close()
    await asyncio.sleep(SETTLE_SECONDS)


async def inspect_tree_close():
    # Same shape as uvx launching a real Python server: the launcher waits on its child.
    session, grandchild = await start_launcher(DETACHED_SLEEP + '; wait', 'test-cay')
    launcher_pid = session.proc.pid
    launcher_group = os.getpgid(launcher_pid)
    findings = {
        'own_group': launcher_group != os.getpgid(0),
        'group_leader': launcher_group == launcher_pid,
        'alive_before': not is_gone(grandchild),
    }
    await close_and_settle(session)
    findings['gone_after'] = is_gone(grandchild)
    return findings


async def orphan_reaped_after_launcher_exit():
    # The launcher is dead BEFORE close (as when uvx crashes while importing). The orphan must
    # still be swept: killpg aims at the group id and does not need a living leader.
    session, grandchild = await start_launcher(DETACHED_SLEEP, 'test-mo-coi')
    await session.proc.wait()  # bash quits right after echo, leaving the sleep orphaned
    if is_gone(grandchild):
        return False  # the setup failed: the grandchild ought to be running still
    await close_and_settle(session)
    return is_gone(grandchild)


def process_tree_is_killed():
    if os.name == 'nt':
        print('ok   (process-tree part skipped - Windows uses taskkill /T)')
        return
    tree = asyncio.run(inspect_tree_close())
    expect('the child gets its own process group (start_new_session)', tree['own_group'])
    expect('the child leads its group (pgid == pid)', tree['group_leader'])
    expect('the grandchild is alive before close', tree['alive_before'])
    expect('CANARY: close() kills the GRANDCHILD, not only the launcher', tree['gone_after'])
    expect(
        'CANARY: with the launcher already dead, the orphan is still swept on close',
        asyncio.run(orphan_reaped_after_launcher_exit()),
    )


intervals_do_not_resonate()
process_tree_is_killed()

if failed_labels:
    print(f'\nFAIL {len(failed_labels)} muc: ' + ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_mcp_khong_ro_tien_trinh: tat ca pass')
