"""Regression tests that use real processes for interrupted Antigravity turns, without a real model."""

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


@pytest.fixture
def live_procs(tmp_path):
    spawned = []
    original = subprocess.Popen

    def spawn(*spawn_args, **kwargs):
        proc = original(*spawn_args, **kwargs)
        if spawn_args[0][0] == sys.executable:
            spawned.append(proc)
        return proc

    with patch.object(agy_mod.subprocess, 'Popen', side_effect=spawn):
        yield spawned
    for proc in spawned:
        if proc.poll() is None:
            claude_cli._kill_tree(proc, grace_s=0.1)
        proc.wait(timeout=5)
    limit = time.monotonic() + 3
    while time.monotonic() < limit and any(
        t.name.startswith('naota-agy-') and 'stop-test' in t.name for t in threading.enumerate()
    ):
        time.sleep(0.02)


def build_driver(tmp_path, *, tag='chat:stop-test', code='import time; time.sleep(30)', timeout=10):
    agy_cli = agy_mod.AntigravityCLI(cwd=str(tmp_path), tag=tag)
    agy_cli.cli_path = sys.executable
    agy_cli.timeout = timeout
    agy_cli._build_args = lambda *a, **kw: [sys.executable, '-u', '-c', code]
    agy_cli._chon_duong = lambda full: 'argv'
    return agy_cli


async def wait_until(predicate, timeout=3):
    limit = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < limit, 'Process did not reach the expected state'
        await asyncio.sleep(0.01)


async def drain(agy_cli):
    return [event async for event in agy_cli.query('test prompt')]


def test_cancel_stops_process_and_next_turn_answers(tmp_path, live_procs):
    async def run_turn():
        agy_cli = build_driver(tmp_path)
        consume_task = asyncio.create_task(drain(agy_cli))
        await wait_until(lambda: bool(live_procs))
        consume_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consume_task
        await wait_until(lambda: live_procs[0].poll() is not None)
        assert live_procs[0] not in claude_cli._ACTIVE_PROCS
        reply = build_driver(tmp_path, code='print("next turn ok", flush=True)')
        collected = await asyncio.wait_for(drain(reply), 3)
        assert any(
            e.get('type') == 'final' and e.get('content') == 'next turn ok' for e in collected
        )

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


def test_silent_process_has_a_real_deadline_without_retry(tmp_path, live_procs):
    async def run_turn():
        agy_cli = build_driver(tmp_path, timeout=0.2)
        consume_task = asyncio.create_task(drain(agy_cli))
        done, _ = await asyncio.wait([consume_task], timeout=2)
        if not done:
            consume_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consume_task
            pytest.fail('Silent stdout bypassed the turn deadline')
        collected = consume_task.result()
        assert any(e.get('type') == 'error' for e in collected)
        assert len(live_procs) == 1, 'An expired turn must not be retried'
        assert live_procs[0].poll() is not None

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


def test_stop_registry_only_kills_the_selected_chat(tmp_path, live_procs):
    async def run_turn():
        first = asyncio.create_task(drain(build_driver(tmp_path, tag='chat:stop-test:first')))
        await wait_until(lambda: len(live_procs) == 1)
        second = asyncio.create_task(drain(build_driver(tmp_path, tag='chat:stop-test:second')))
        await wait_until(
            lambda: len(live_procs) == 2
            and len([p for p, tag in claude_cli._ACTIVE_PROCS.items() if 'stop-test' in tag]) == 2
        )
        assert await asyncio.to_thread(claude_cli.cancel_all, 'chat:stop-test:first') == 1
        await asyncio.wait_for(first, 3)
        assert live_procs[0].poll() is not None
        assert live_procs[1].poll() is None
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


def test_cancel_before_spawn_returns_does_not_leave_a_process(tmp_path, live_procs):
    async def run_turn():
        entered, release = threading.Event(), threading.Event()
        tracked_spawn = agy_mod.subprocess.Popen

        def delayed_spawn(*spawn_args, **kwargs):
            proc = tracked_spawn(*spawn_args, **kwargs)
            entered.set()
            assert release.wait(3)
            return proc

        with patch.object(agy_mod.subprocess, 'Popen', side_effect=delayed_spawn):
            consume_task = asyncio.create_task(drain(build_driver(tmp_path)))
            await wait_until(entered.is_set)
            consume_task.cancel()
            await asyncio.sleep(0.02)
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await consume_task
        await wait_until(lambda: live_procs[0].poll() is not None)
        assert live_procs[0] not in claude_cli._ACTIVE_PROCS

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


def test_double_cancel_still_cleans_the_worker(tmp_path, live_procs):
    async def run_turn():
        consume_task = asyncio.create_task(drain(build_driver(tmp_path)))
        await wait_until(lambda: bool(live_procs))
        consume_task.cancel()
        await asyncio.sleep(0)
        consume_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consume_task
        await wait_until(lambda: live_procs[0].poll() is not None)
        await wait_until(lambda: live_procs[0] not in claude_cli._ACTIVE_PROCS)

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


def test_closing_the_event_stream_stops_its_process(tmp_path, live_procs):
    async def run_turn():
        agy_cli = build_driver(
            tmp_path,
            code='print(\'{"type":"tool_call","name":"probe"}\', flush=True); import time; time.sleep(30)',
        )
        collected = agy_cli._mot_luot('test', 'test', 'argv', {})
        assert (await asyncio.wait_for(anext(collected), 3))['type'] == 'tool_call'
        await collected.aclose()
        assert live_procs[0].poll() is not None
        assert live_procs[0] not in claude_cli._ACTIVE_PROCS

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


@pytest.mark.skipif(os.name != 'nt', reason='Checks real Windows process-tree termination')
def test_cancel_kills_a_real_windows_child(tmp_path, live_procs):
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    pid_path = tmp_path / 'child.pid'
    code = (
        'import subprocess,sys,time; from pathlib import Path; '
        "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],"
        'creationflags=subprocess.CREATE_NO_WINDOW); '
        f'Path({str(pid_path)!r}).write_text(str(child.pid)); time.sleep(30)'
    )

    async def run_turn():
        consume_task = asyncio.create_task(drain(build_driver(tmp_path, code=code)))
        await wait_until(pid_path.exists)
        child_pid = int(pid_path.read_text())
        win_handle = k32.OpenProcess(0x00100000, False, child_pid)
        assert win_handle, 'Could not observe the child process'
        try:
            consume_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consume_task
            assert k32.WaitForSingleObject(win_handle, 3000) == 0, 'The child survived cancellation'
        finally:
            if k32.WaitForSingleObject(win_handle, 0) != 0:
                subprocess.run(
                    ['taskkill', '/F', '/T', '/PID', str(child_pid)],
                    capture_output=True,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=5,
                )
            k32.CloseHandle(win_handle)

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


# The real Stop order: /stop runs cancel_all(tag) before the cancelled turn unwinds. cancel_all
# signals the whole process group, so a grandchild spawned by the CLI does not outlive Stop.
@pytest.mark.skipif(os.name == 'nt', reason='POSIX process groups')
def test_stop_order_kills_grandchildren(tmp_path):
    pid_path = tmp_path / 'grandchild.pid'
    code = (
        'import subprocess, sys, time; '
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_path)!r}, 'w').write(str(c.pid)); time.sleep(60)"
    )
    parent_proc = subprocess.Popen([sys.executable, '-c', code], start_new_session=True)
    with claude_cli._PROC_LOCK:
        claude_cli._ACTIVE_PROCS[parent_proc] = 'chat:grand-test'
    try:
        limit = time.monotonic() + 5
        while not pid_path.exists() and time.monotonic() < limit:
            time.sleep(0.05)
        grandchild = int(pid_path.read_text())
        claude_cli.cancel_all('chat:grand-test')
        parent_proc.wait(timeout=5)
        gone = time.monotonic() + 3
        is_alive = True
        while time.monotonic() < gone:
            try:
                os.kill(grandchild, 0)
            except OSError:
                is_alive = False
                break
            time.sleep(0.05)
        assert not is_alive, 'the grandchild survived Stop'
    finally:
        with claude_cli._PROC_LOCK:
            claude_cli._ACTIVE_PROCS.pop(parent_proc, None)
        if parent_proc.poll() is None:
            claude_cli._kill_tree(parent_proc, grace_s=0.1)


# A child that did not start its own session shares Naota's process group, so it gets a plain
# terminate and never a group signal.
def test_cancel_all_never_signals_a_shared_group(tmp_path):
    child_proc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
    with claude_cli._PROC_LOCK:
        claude_cli._ACTIVE_PROCS[child_proc] = 'chat:shared-group-test'
    try:
        with patch.object(
            claude_cli.os, 'killpg', side_effect=AssertionError('killpg on a shared group')
        ):
            claude_cli.cancel_all('chat:shared-group-test')
        child_proc.wait(timeout=5)
    finally:
        with claude_cli._PROC_LOCK:
            claude_cli._ACTIVE_PROCS.pop(child_proc, None)


# With --print-timeout agy stops itself and prints a partial answer; Naota's own watchdog has to
# fire later than that.
def test_watchdog_leaves_room_for_agys_own_print_timeout():
    src = (SERVER / 'antigravity_cli.py').read_text(encoding='utf-8')
    assert "own_timeout_slack = 60 if co_co('--print-timeout') else 0" in src
    assert 'deadline = cap_s + own_timeout_slack if cap_s > 0 else None' in src
    assert 'stop_requested.wait(deadline)' in src


# Heavy agy tool work used to be cut at the old 15 minute default. Unset now means no cap, while
# `suggest` mode does not auto-approve tools and so keeps its safety net.
def test_no_turn_cap_by_default_for_full_and_auto(monkeypatch):
    import antigravity_cli

    monkeypatch.delenv('NAOTA_AGY_TIMEOUT', raising=False)
    monkeypatch.setattr(antigravity_cli, 'co_co', lambda *names: '--print-timeout' in names)
    agy_cli = antigravity_cli.AntigravityCLI(cwd='.')
    agy_cli.cli_path = 'agy'
    for mode in ('full', 'auto'):
        agy_cli.mode = mode
        assert agy_cli.turn_cap() == 0
        spawn_args = agy_cli._build_args('hi')
        assert (
            spawn_args[spawn_args.index('--print-timeout') + 1]
            == antigravity_cli.NO_CAP_PRINT_TIMEOUT
        )

    agy_cli.mode = 'suggest'
    assert agy_cli.turn_cap() == antigravity_cli.SUGGEST_MODE_CAP
    assert '900s' in agy_cli._build_args('hi')


def test_env_cap_still_applies(monkeypatch):
    import antigravity_cli

    monkeypatch.setattr(antigravity_cli, 'co_co', lambda *names: '--print-timeout' in names)
    for raw, want in (('1800', 1800.0), ('0', 0.0), ('', 0.0), ('abc', 0.0), ('-5', 0.0)):
        monkeypatch.setenv('NAOTA_AGY_TIMEOUT', raw)
        agy_cli = antigravity_cli.AntigravityCLI(cwd='.')
        agy_cli.mode = 'full'
        assert agy_cli.turn_cap() == want, raw
    monkeypatch.setenv('NAOTA_AGY_TIMEOUT', '1800')
    agy_cli = antigravity_cli.AntigravityCLI(cwd='.')
    agy_cli.cli_path, agy_cli.mode = 'agy', 'suggest'
    assert '1800s' in agy_cli._build_args('hi')


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
