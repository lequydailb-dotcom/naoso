"""Closing a stdio MCP session must kill the WHOLE process tree, not just the launcher.

    python tests/run.py mcp_khong_ro_tien_trinh     (no network)

Real incident on a Hostinger VPS: stdio commands are often launchers (uvx, npx)
that start the actual server as a child. The old close() only called
proc.kill() on the launcher, so the real server was orphaned (PPid=1) and lived
on forever. On top of that _IDLE_TTL equalled HEALTH_INTERVAL (600), so a
session was swept just before each health round and every round started a new
process. After 20 hours there were 100 mcp-google-sheets processes, 96 of them
orphans, using 6.9 of the VPS's 7.9 GB of RAM.

The test builds a REAL process tree (bash starting a sleeping grandchild)
instead of mocking, because "does the grandchild die too" is exactly the
behaviour being proven.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import connect_health  # noqa: E402
import mcp_client  # noqa: E402

failed_labels = []


def expect(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_labels.append(label)


# 1. The two intervals must differ -------------------------------------------
# Equal values resonate: the session is swept right before the health round
# arrives, so every round rebuilds the server. With TTL above the interval, the
# health round itself keeps the session warm.
expect(
    'CANARY: _IDLE_TTL > HEALTH_INTERVAL (no sweep-then-rebuild resonance)',
    mcp_client._IDLE_TTL > connect_health.HEALTH_INTERVAL,
)


def is_gone(pid):
    """True when the process no longer exists or is only a zombie awaiting reaping.

    os.kill(pid, 0) succeeds on a zombie, so it is not enough on its own: an
    orphaned grandchild is re-parented to PID 1, and in a container PID 1 may not
    reap straight away. The corpse lingers but its memory is already freed, which
    is all the fix is after.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    try:
        with open(f'/proc/{pid}/status', encoding='utf-8') as status_file:
            return 'State:\tZ' in status_file.read()
    except FileNotFoundError:
        return True
    except Exception:
        return False


async def start_launcher(script, label):
    """Start bash as a launcher; it prints its grandchild's pid on the first line."""
    session = mcp_client.McpStdioSession('bash', ['-c', script], label=label)
    await session.start()
    first_line = await asyncio.wait_for(session.proc.stdout.readline(), timeout=10)
    return session, int(first_line.strip())


async def inspect_tree_close():
    # Shaped like uvx starting a real Python server. The grandchild must point
    # its output at /dev/null: if it kept the inherited stdout pipe, asyncio's
    # Process.wait() would wait for that pipe to close, not just for the exit
    # code, and the test would hang forever.
    session, grandchild = await start_launcher(
        'sleep 300 >/dev/null 2>&1 & echo $!; wait', 'test-cay'
    )
    launcher = session.proc.pid
    facts = {
        'own_group': os.getpgid(launcher) != os.getpgid(0),
        'group_leader': os.getpgid(launcher) == launcher,
        'alive_before': not is_gone(grandchild),
    }
    await session.close()
    await asyncio.sleep(0.3)
    facts['gone_after'] = is_gone(grandchild)
    return facts


async def orphan_reaped_after_launcher_exit():
    # The launcher dies BEFORE close (as when uvx crashes during import). The
    # orphan must still be swept, because killpg targets the group id and does
    # not need the leader to be alive.
    session, grandchild = await start_launcher('sleep 300 >/dev/null 2>&1 & echo $!', 'test-mo-coi')
    await session.proc.wait()  # bash exits right after echo, orphaning the sleep
    if is_gone(grandchild):
        return False  # broken premise: the grandchild should still be running
    await session.close()
    await asyncio.sleep(0.3)
    return is_gone(grandchild)


if os.name == 'nt':
    print('ok   (process-tree part skipped - Windows uses taskkill /T)')
else:
    tree = asyncio.run(inspect_tree_close())
    expect('the child gets its own process group (start_new_session)', tree['own_group'])
    expect('the child leads its group (pgid == pid)', tree['group_leader'])
    expect('the grandchild is alive before close', tree['alive_before'])
    expect('CANARY: close() kills the GRANDCHILD, not only the launcher', tree['gone_after'])
    expect(
        'CANARY: with the launcher already dead, the orphan is still swept on close',
        asyncio.run(orphan_reaped_after_launcher_exit()),
    )

if failed_labels:
    print(f'\nFAIL {len(failed_labels)} muc: ' + ', '.join(failed_labels))
    sys.exit(1)
print('\nOK - test_mcp_khong_ro_tien_trinh: tat ca pass')
