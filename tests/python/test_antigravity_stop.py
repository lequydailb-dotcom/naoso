"""Interrupted Antigravity turns, exercised with real child processes but no real model."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import os
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import antigravity_cli as agy_mod
import claude_cli
import pytest

SLEEPER = 'import time; time.sleep(30)'


def tracked_procs(registry_tag):
    """Processes in the shared registry whose tag mentions `registry_tag`."""
    return [proc for proc, tag in claude_cli._ACTIVE_PROCS.items() if registry_tag in tag]


def agy_threads_left():
    return any(
        thread.name.startswith('naota-agy-') and 'stop-test' in thread.name
        for thread in threading.enumerate()
    )


@pytest.fixture
def children(tmp_path):
    """Record every Python child the engine starts, and reap them after the test."""
    started = []
    real_popen = subprocess.Popen

    def record(*popen_args, **popen_kwargs):
        child = real_popen(*popen_args, **popen_kwargs)
        if popen_args[0][0] == sys.executable:
            started.append(child)
        return child

    with patch.object(agy_mod.subprocess, 'Popen', side_effect=record):
        yield started
    for child in started:
        if child.poll() is None:
            claude_cli._kill_tree(child, grace_s=0.1)
        child.wait(timeout=5)
    # The reader threads of a stopped turn finish shortly after their process.
    give_up_at = time.monotonic() + 3
    while time.monotonic() < give_up_at and agy_threads_left():
        time.sleep(0.02)


def make_engine(tmp_path, *, tag='chat:stop-test', code=SLEEPER, timeout=10):
    """An engine whose `agy` is a Python one-liner running `code`."""
    engine = agy_mod.AntigravityCLI(cwd=str(tmp_path), tag=tag)
    engine.cli_path = sys.executable
    engine.timeout = timeout
    engine._build_args = lambda *a, **kw: [sys.executable, '-u', '-c', code]
    engine._chon_duong = lambda full: 'argv'
    return engine


def run_without_flags(scenario):
    """Run an async scenario with every CLI feature probe answering no."""
    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(scenario())


async def poll_until(condition, timeout=3):
    loop = asyncio.get_running_loop()
    stop_at = loop.time() + timeout
    while not condition():
        assert loop.time() < stop_at, 'Process did not reach the expected state'
        await asyncio.sleep(0.01)


async def all_events(engine):
    return [event async for event in engine.query('test prompt')]


async def expect_cancelled(task):
    with pytest.raises(asyncio.CancelledError):
        await task


def test_cancelled_turn_frees_its_process_for_the_next_turn(tmp_path, children):
    async def scenario():
        turn = asyncio.create_task(all_events(make_engine(tmp_path)))
        await poll_until(lambda: bool(children))
        turn.cancel()
        await expect_cancelled(turn)
        await poll_until(lambda: children[0].poll() is not None)
        assert children[0] not in claude_cli._ACTIVE_PROCS

        follow_up = make_engine(tmp_path, code='print("next turn ok", flush=True)')
        events = await asyncio.wait_for(all_events(follow_up), 3)
        assert any(
            ev.get('type') == 'final' and ev.get('content') == 'next turn ok' for ev in events
        )

    run_without_flags(scenario)


def test_a_silent_agy_still_hits_the_deadline_once(tmp_path, children):
    async def scenario():
        turn = asyncio.create_task(all_events(make_engine(tmp_path, timeout=0.2)))
        finished, _ = await asyncio.wait([turn], timeout=2)
        if not finished:
            turn.cancel()
            await expect_cancelled(turn)
            pytest.fail('Silent stdout bypassed the turn deadline')
        assert any(ev.get('type') == 'error' for ev in turn.result())
        assert len(children) == 1, 'An expired turn must not be retried'
        assert children[0].poll() is not None

    run_without_flags(scenario)


def test_stop_by_tag_leaves_other_chats_running(tmp_path, children):
    async def scenario():
        engine_a = make_engine(tmp_path, tag='chat:stop-test:first')
        turn_a = asyncio.create_task(all_events(engine_a))
        await poll_until(lambda: len(children) == 1)
        engine_b = make_engine(tmp_path, tag='chat:stop-test:second')
        turn_b = asyncio.create_task(all_events(engine_b))
        await poll_until(lambda: len(children) == 2 and len(tracked_procs('stop-test')) == 2)

        assert await asyncio.to_thread(claude_cli.cancel_all, 'chat:stop-test:first') == 1
        await asyncio.wait_for(turn_a, 3)
        assert children[0].poll() is not None
        assert children[1].poll() is None
        turn_b.cancel()
        await expect_cancelled(turn_b)

    run_without_flags(scenario)


def test_cancel_while_popen_is_returning_still_reaps(tmp_path, children):
    async def scenario():
        popen_entered = threading.Event()
        let_popen_return = threading.Event()
        recording_popen = agy_mod.subprocess.Popen

        def slow_popen(*popen_args, **popen_kwargs):
            child = recording_popen(*popen_args, **popen_kwargs)
            popen_entered.set()
            assert let_popen_return.wait(3)
            return child

        with patch.object(agy_mod.subprocess, 'Popen', side_effect=slow_popen):
            turn = asyncio.create_task(all_events(make_engine(tmp_path)))
            await poll_until(popen_entered.is_set)
            turn.cancel()
            await asyncio.sleep(0.02)
            let_popen_return.set()
            await expect_cancelled(turn)
        await poll_until(lambda: children[0].poll() is not None)
        assert children[0] not in claude_cli._ACTIVE_PROCS

    run_without_flags(scenario)


def test_cancelling_twice_still_reaps_the_worker(tmp_path, children):
    async def scenario():
        turn = asyncio.create_task(all_events(make_engine(tmp_path)))
        await poll_until(lambda: bool(children))
        turn.cancel()
        await asyncio.sleep(0)
        turn.cancel()
        await expect_cancelled(turn)
        await poll_until(lambda: children[0].poll() is not None)
        await poll_until(lambda: children[0] not in claude_cli._ACTIVE_PROCS)

    run_without_flags(scenario)


def test_aclose_on_the_event_stream_kills_the_child(tmp_path, children):
    probe_then_sleep = (
        'print(\'{"type":"tool_call","name":"probe"}\', flush=True); import time; time.sleep(30)'
    )

    async def scenario():
        engine = make_engine(tmp_path, code=probe_then_sleep)
        stream = engine._mot_luot('test', 'test', 'argv', {})
        first_event = await asyncio.wait_for(anext(stream), 3)
        assert first_event['type'] == 'tool_call'
        await stream.aclose()
        assert children[0].poll() is not None
        assert children[0] not in claude_cli._ACTIVE_PROCS

    run_without_flags(scenario)


def _kernel32():
    """kernel32 with the three calls this test needs typed for 64-bit handles."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    signatures = {
        'OpenProcess': ([wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        'WaitForSingleObject': ([wintypes.HANDLE, wintypes.DWORD], None),
        'CloseHandle': ([wintypes.HANDLE], None),
    }
    for name, (arg_types, result_type) in signatures.items():
        function = getattr(kernel, name)
        function.argtypes = arg_types
        if result_type is not None:
            function.restype = result_type
    return kernel


@pytest.mark.skipif(os.name != 'nt', reason='Checks real Windows process-tree termination')
def test_windows_cancel_takes_the_grandchild_down(tmp_path, children):
    kernel = _kernel32()
    pid_file = tmp_path / 'child.pid'
    spawner = (
        'import subprocess, sys, time\n'
        'from pathlib import Path\n'
        f'grandchild = subprocess.Popen([sys.executable, "-c", {SLEEPER!r}], '
        'creationflags=subprocess.CREATE_NO_WINDOW)\n'
        f'Path({str(pid_file)!r}).write_text(str(grandchild.pid))\n'
        'time.sleep(30)\n'
    )
    synchronize_access = 0x00100000

    async def scenario():
        turn = asyncio.create_task(all_events(make_engine(tmp_path, code=spawner)))
        await poll_until(pid_file.exists)
        grandchild_pid = int(pid_file.read_text())
        handle = kernel.OpenProcess(synchronize_access, False, grandchild_pid)
        assert handle, 'Could not observe the child process'
        try:
            turn.cancel()
            await expect_cancelled(turn)
            exited = kernel.WaitForSingleObject(handle, 3000) == 0
            assert exited, 'The child survived cancellation'
        finally:
            if kernel.WaitForSingleObject(handle, 0) != 0:
                subprocess.run(
                    ['taskkill', '/F', '/T', '/PID', str(grandchild_pid)],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=5,
                )
            kernel.CloseHandle(handle)

    run_without_flags(scenario)


def _register(proc, tag):
    with claude_cli._PROC_LOCK:
        claude_cli._ACTIVE_PROCS[proc] = tag


def _unregister(proc):
    with claude_cli._PROC_LOCK:
        claude_cli._ACTIVE_PROCS.pop(proc, None)


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


# This mirrors the real Stop button: /stop calls cancel_all(tag) before the cancelled turn has
# unwound. cancel_all signals the whole process group, so whatever the CLI spawned dies with it.
@pytest.mark.skipif(os.name == 'nt', reason='POSIX process groups')
def test_stop_reaches_processes_the_cli_spawned(tmp_path):
    pid_file = tmp_path / 'grandchild.pid'
    long_sleeper = 'import time; time.sleep(60)'
    spawner = (
        'import subprocess, sys, time\n'
        f'grandchild = subprocess.Popen([sys.executable, "-c", {long_sleeper!r}])\n'
        f'with open({str(pid_file)!r}, "w") as out:\n'
        '    out.write(str(grandchild.pid))\n'
        'time.sleep(60)\n'
    )
    leader = subprocess.Popen([sys.executable, '-c', spawner], start_new_session=True)
    _register(leader, 'chat:grand-test')
    try:
        pid_deadline = time.monotonic() + 5
        while time.monotonic() < pid_deadline and not pid_file.exists():
            time.sleep(0.05)
        grandchild_pid = int(pid_file.read_text())
        claude_cli.cancel_all('chat:grand-test')
        leader.wait(timeout=5)
        still_running = True
        death_deadline = time.monotonic() + 3
        while time.monotonic() < death_deadline:
            if not _pid_alive(grandchild_pid):
                still_running = False
                break
            time.sleep(0.05)
        assert not still_running, 'the grandchild survived Stop'
    finally:
        _unregister(leader)
        if leader.poll() is None:
            claude_cli._kill_tree(leader, grace_s=0.1)


# Without its own session a child sits in Naota's process group; it must be terminated on its
# own, never through a signal to the group.
def test_cancel_all_never_signals_a_shared_group(tmp_path):
    member = subprocess.Popen([sys.executable, '-c', SLEEPER])
    _register(member, 'chat:shared-group-test')
    try:
        group_kill = AssertionError('killpg on a shared group')
        with patch.object(claude_cli.os, 'killpg', side_effect=group_kill):
            claude_cli.cancel_all('chat:shared-group-test')
        member.wait(timeout=5)
    finally:
        _unregister(member)


# agy given --print-timeout ends the turn itself with a partial answer, so Naota's watchdog must
# be set to fire after that.
def test_naota_watchdog_fires_after_agys_print_timeout():
    source = (SERVER / 'antigravity_cli.py').read_text(encoding='utf-8')
    slack_rule = "own_timeout_slack = 60 if co_co('--print-timeout') else 0"
    assert slack_rule in source
    assert 'deadline = cap_s + own_timeout_slack if cap_s > 0 else None' in source
    assert 'stop_requested.wait(deadline)' in source


def _only_print_timeout(*names):
    return '--print-timeout' in names


def _print_timeout_value(argv):
    return argv[argv.index('--print-timeout') + 1]


# The old 15 minute default cut long agy tool runs short. No setting now means no cap, except in
# `suggest` mode, which does not auto-approve tools and so keeps the safety net.
def test_full_and_auto_run_uncapped_unless_configured(monkeypatch):
    monkeypatch.delenv('NAOTA_AGY_TIMEOUT', raising=False)
    monkeypatch.setattr(agy_mod, 'co_co', _only_print_timeout)
    engine = agy_mod.AntigravityCLI(cwd='.')
    engine.cli_path = 'agy'
    for mode in ('full', 'auto'):
        engine.mode = mode
        assert engine.turn_cap() == 0
        assert _print_timeout_value(engine._build_args('hi')) == agy_mod.NO_CAP_PRINT_TIMEOUT

    engine.mode = 'suggest'
    assert engine.turn_cap() == agy_mod.SUGGEST_MODE_CAP
    assert '900s' in engine._build_args('hi')


ENV_CAP_CASES = (('1800', 1800.0), ('0', 0.0), ('', 0.0), ('abc', 0.0), ('-5', 0.0))


def test_env_variable_sets_the_cap(monkeypatch):
    monkeypatch.setattr(agy_mod, 'co_co', _only_print_timeout)
    for raw_value, expected_cap in ENV_CAP_CASES:
        monkeypatch.setenv('NAOTA_AGY_TIMEOUT', raw_value)
        engine = agy_mod.AntigravityCLI(cwd='.')
        engine.mode = 'full'
        assert engine.turn_cap() == expected_cap, raw_value

    monkeypatch.setenv('NAOTA_AGY_TIMEOUT', '1800')
    engine = agy_mod.AntigravityCLI(cwd='.')
    engine.cli_path = 'agy'
    engine.mode = 'suggest'
    assert '1800s' in engine._build_args('hi')


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
