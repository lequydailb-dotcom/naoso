"""An Antigravity turn closes on agy's result line, not on its exit.

    python tests/python/test_antigravity_early_finish.py

agy 1.5.15 prints its `result` line and then spends 2-3 s shutting its language server down. The
chat used to wait for that exit with the answer already in hand, so every Antigravity turn ended
2-3 s late and text-to-speech waited with it. These tests run a fake agy (a Python child) with the
real reader and check that the turn ends at the result line, that agy may still exit on its own,
that one which never exits is stopped after the grace period, and that an error result still waits
for the process as before."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import subprocess
import sys
import threading
import time
from unittest.mock import patch

import antigravity_cli as agy_mod
import claude_cli
import pytest
import tien_trinh_nen


def _line(ev):
    return json.dumps(ev)


TOOL_ACTIVE = {
    'event': 'step_update',
    'step_update': {
        'step_index': 2,
        'state': 'ACTIVE',
        'step_type': 'tool',
        'tool_name': 'run_command',
        'tool_info': {'name': 'run_command', 'parameters': {'CommandLine': 'dir'}},
    },
}
TOOL_DONE = {
    'event': 'step_update',
    'step_update': {
        'step_index': 2,
        'state': 'DONE',
        'step_type': 'tool',
        'tool_name': 'run_command',
        'tool_info': {
            'name': 'run_command',
            'parameters': {'CommandLine': 'dir'},
            'output': 'a.txt',
        },
    },
}
TEXT_LINE = {
    'event': 'step_update',
    'step_update': {
        'step_index': 3,
        'state': 'DONE',
        'step_type': 'agent_response',
        'text_delta': 'Done.',
    },
}
OK_LINE = {
    'event': 'result',
    'result': {
        'status': 'SUCCESS',
        'response': 'Done.',
        'usage': {'input_tokens': 10, 'output_tokens': 2, 'cache_read_tokens': 30},
    },
}
ERR_LINE = {'event': 'result', 'result': {'status': 'ERROR', 'error': {'message': 'boom'}}}


# Fake agy: prints the given lines, then stays alive for `linger` seconds (its shutdown time).
def _make_fake(lines, linger):
    body = ''.join(f'print({_line(x)!r}, flush=True)\n' for x in lines)
    return body + f'import time\ntime.sleep({linger})\n'


@pytest.fixture
def live_procs():
    spawned_list = []
    original = subprocess.Popen

    def spawn(*args, **kwargs):
        proc = original(*args, **kwargs)
        if args[0][0] == sys.executable:
            spawned_list.append(proc)
        return proc

    with patch.object(agy_mod.subprocess, 'Popen', side_effect=spawn):
        yield spawned_list
    for proc in spawned_list:
        if proc.poll() is None:
            claude_cli._kill_tree(proc, grace_s=0.1)
        proc.wait(timeout=5)


def build_driver(tmp_path, child_code, tag='chat:early-test:1'):
    agy_cli = agy_mod.AntigravityCLI(cwd=str(tmp_path), tag=tag)
    agy_cli.cli_path = sys.executable
    agy_cli.timeout = 30
    agy_cli._build_args = lambda *a, **kw: [sys.executable, '-u', '-c', child_code]
    agy_cli._chon_duong = lambda full: 'argv'
    return agy_cli


async def wait_until(predicate, timeout=5):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert (
            asyncio.get_running_loop().time() < deadline
        ), 'Process did not reach the expected state'
        await asyncio.sleep(0.02)


async def drain(agy_cli):
    return [event async for event in agy_cli.query('prompt')]


def test_success_result_closes_the_turn_before_agy_exits(tmp_path, live_procs):
    async def run_turn():
        agy_cli = build_driver(
            tmp_path, _make_fake([TOOL_ACTIVE, TOOL_DONE, TEXT_LINE, OK_LINE], linger=2.5)
        )
        started = time.monotonic()
        collected = await asyncio.wait_for(drain(agy_cli), 10)
        took = time.monotonic() - started
        assert any(
            evt.get('type') == 'final' and evt.get('content') == 'Done.' for evt in collected
        ), collected
        assert took < 2.0, f"the turn waited for agy's shutdown ({took:.2f}s)"
        assert live_procs[0].poll() is None, 'agy must be left to exit on its own, not killed'
        # The step is marked done with agy's own output, and the cached tokens are counted.

        assert any(
            evt.get('type') == 'tool_result' and evt.get('content') == 'a.txt' for evt in collected
        )
        usage = [evt for evt in collected if evt.get('type') == 'usage']
        assert usage and usage[0]['cached'] == 30
        await wait_until(lambda: live_procs[0].poll() is not None, timeout=6)
        assert live_procs[0].returncode == 0, 'agy exited on its own after its shutdown'
        await wait_until(lambda: live_procs[0] not in claude_cli._ACTIVE_PROCS)

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


def test_agy_that_never_exits_is_stopped_after_the_grace(tmp_path, live_procs):
    async def run_turn():
        agy_cli = build_driver(tmp_path, _make_fake([TEXT_LINE, OK_LINE], linger=60))
        collected = await asyncio.wait_for(drain(agy_cli), 10)
        assert any(evt.get('type') == 'final' for evt in collected)
        await wait_until(lambda: live_procs[0].poll() is not None, timeout=8)
        await wait_until(lambda: live_procs[0] not in claude_cli._ACTIVE_PROCS)

    with (
        patch.object(agy_mod, 'co_co', return_value=False),
        patch.object(agy_mod, 'EXIT_GRACE_S', 0.5),
    ):
        asyncio.run(run_turn())


# A render started by agy in the background belongs to the owner: only agy itself is stopped.
def test_the_grace_stops_agy_but_not_the_work_it_started(tmp_path, live_procs):
    pid_path, alive_path = tmp_path / 'child.pid', tmp_path / 'child.alive'
    child = f"import time; time.sleep(1.5); open({str(alive_path)!r}, 'w').write('alive'); time.sleep(30)"
    child_code = (
        'import subprocess, sys\n'
        f"c = subprocess.Popen([sys.executable, '-c', {child!r}], stdin=subprocess.DEVNULL, "
        'stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
        f"open({str(pid_path)!r}, 'w').write(str(c.pid))\n"
    ) + _make_fake([TEXT_LINE, OK_LINE], linger=60)

    async def run_turn():
        agy_cli = build_driver(tmp_path, child_code)
        collected = await asyncio.wait_for(drain(agy_cli), 10)
        assert any(evt.get('type') == 'final' for evt in collected)
        await wait_until(lambda: live_procs[0].poll() is not None, timeout=8)
        await wait_until(alive_path.exists, timeout=8)

    try:
        with (
            patch.object(agy_mod, 'co_co', return_value=False),
            patch.object(agy_mod, 'EXIT_GRACE_S', 0.3),
        ):
            asyncio.run(run_turn())
    finally:
        if pid_path.exists():
            child_pid = int(pid_path.read_text())
            if sys.platform == 'win32':
                subprocess.run(['taskkill', '/F', '/PID', str(child_pid)], capture_output=True)
            else:
                import os
                import signal

                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass


def test_error_result_still_waits_for_the_process(tmp_path, live_procs):
    async def run_turn():
        agy_cli = build_driver(tmp_path, _make_fake([ERR_LINE], linger=0.8))
        collected = await asyncio.wait_for(drain(agy_cli), 10)
        assert (
            live_procs[0].poll() is not None
        ), 'an error turn reads stderr and the exit code first'
        assert any(
            evt.get('type') == 'error' and 'boom' in str(evt.get('content')) for evt in collected
        ), collected

    with patch.object(agy_mod, 'co_co', return_value=False):
        asyncio.run(run_turn())


def test_is_success_result_shapes():
    assert agy_mod.is_success_result(OK_LINE)
    assert agy_mod.is_success_result({'type': 'result', 'status': 'success'})
    assert agy_mod.is_success_result({'event': 'result', 'result': {}})
    assert not agy_mod.is_success_result(ERR_LINE)
    assert not agy_mod.is_success_result(TEXT_LINE)
    assert not agy_mod.is_success_result({'_exit': 0})
    assert not agy_mod.is_success_result(None)


# Nothing noted for a tag means no waiting at all, and the wait is capped. A turn that ends in error
# drops the note together with the rest of its bookkeeping.
def test_adoption_waits_for_an_engine_still_exiting(monkeypatch):
    monkeypatch.setattr(tien_trinh_nen, 'POSIX', True)
    gone_flag = threading.Event()
    tien_trinh_nen.note_engine_exiting('chat:wait-test:1', gone_flag)
    threading.Timer(0.3, gone_flag.set).start()
    started = time.monotonic()
    tien_trinh_nen.wait_engine_exit('chat:wait-test:1', timeout=5)
    assert gone_flag.is_set() and 0.2 < time.monotonic() - started < 3

    started = time.monotonic()
    tien_trinh_nen.wait_engine_exit('chat:wait-test:none', timeout=5)
    assert time.monotonic() - started < 0.1
    tien_trinh_nen.note_engine_exiting('chat:wait-test:2', threading.Event())
    started = time.monotonic()
    tien_trinh_nen.wait_engine_exit('chat:wait-test:2', timeout=0.3)
    assert time.monotonic() - started < 1.5

    tien_trinh_nen.note_engine_exiting('chat:wait-test:3', threading.Event())
    tien_trinh_nen.bo_tag('chat:wait-test:3')
    started = time.monotonic()
    tien_trinh_nen.wait_engine_exit('chat:wait-test:3', timeout=5)
    assert time.monotonic() - started < 0.1


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
