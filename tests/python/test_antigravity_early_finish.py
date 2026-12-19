"""An Antigravity turn ends when agy prints its result line, not when the process exits.

    python tests/python/test_antigravity_early_finish.py

After printing `result`, agy 1.5.15 needs another 2-3 s to shut its language server down. The
chat used to sit through that shutdown although the answer had already arrived, so every
Antigravity reply (and the speech read from it) came 2-3 s late. A Python child plays agy here,
read by the real reader. The checks: the turn closes on the result line; agy may still exit by
itself afterwards; an agy that never exits is stopped once the grace period runs out; and an
error result keeps waiting for the process exactly as it did before."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, suppress
from unittest.mock import patch

import antigravity_cli as agy_mod
import claude_cli
import pytest
import tien_trinh_nen


def step_update(index, state, step_type, **fields):
    return {
        'event': 'step_update',
        'step_update': {'step_index': index, 'state': state, 'step_type': step_type, **fields},
    }


DIR_CALL = {'name': 'run_command', 'parameters': {'CommandLine': 'dir'}}
TOOL_ACTIVE = step_update(2, 'ACTIVE', 'tool', tool_name='run_command', tool_info=DIR_CALL)
TOOL_DONE = step_update(
    2, 'DONE', 'tool', tool_name='run_command', tool_info={**DIR_CALL, 'output': 'a.txt'}
)
TEXT_LINE = step_update(3, 'DONE', 'agent_response', text_delta='Done.')
OK_LINE = {
    'event': 'result',
    'result': {
        'status': 'SUCCESS',
        'response': 'Done.',
        'usage': {'input_tokens': 10, 'output_tokens': 2, 'cache_read_tokens': 30},
    },
}
ERR_LINE = {'event': 'result', 'result': {'status': 'ERROR', 'error': {'message': 'boom'}}}


def fake_agy(events, linger):
    """Script for a stand-in agy: print each event as JSON, then take `linger` s to shut down."""
    prints = [f'print({json.dumps(event)!r}, flush=True)\n' for event in events]
    return ''.join(prints) + f'import time\ntime.sleep({linger})\n'


@pytest.fixture
def children():
    """Every Python child spawned by the engine; leftovers are reaped after the test."""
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


def make_engine(tmp_path, script, tag='chat:early-test:1'):
    engine = agy_mod.AntigravityCLI(cwd=str(tmp_path), tag=tag)
    engine.cli_path = sys.executable
    engine.timeout = 30
    engine._build_args = lambda *a, **kw: [sys.executable, '-u', '-c', script]
    engine._chon_duong = lambda full: 'argv'
    return engine


async def poll_until(condition, timeout=5):
    loop = asyncio.get_running_loop()
    stop_at = loop.time() + timeout
    while not condition():
        assert loop.time() < stop_at, 'Process did not reach the expected state'
        await asyncio.sleep(0.02)


async def run_turn(engine):
    """Every event of one query, bounded so a hung reader fails the test."""

    async def gather_events():
        return [event async for event in engine.query('prompt')]

    return await asyncio.wait_for(gather_events(), 10)


def has_event(events, kind, content=None):
    return any(
        ev.get('type') == kind and (content is None or ev.get('content') == content)
        for ev in events
    )


def run_patched(scenario, *extra_patches):
    """Run an async scenario with every CLI feature probe answering no, plus any extra patch."""
    with ExitStack() as stack:
        stack.enter_context(patch.object(agy_mod, 'co_co', return_value=False))
        for extra in extra_patches:
            stack.enter_context(extra)
        asyncio.run(scenario())


def test_success_result_closes_the_turn_before_agy_exits(tmp_path, children):
    async def scenario():
        script = fake_agy([TOOL_ACTIVE, TOOL_DONE, TEXT_LINE, OK_LINE], linger=2.5)
        engine = make_engine(tmp_path, script)
        began = time.monotonic()
        events = await run_turn(engine)
        elapsed = time.monotonic() - began
        assert has_event(events, 'final', 'Done.'), events
        assert elapsed < 2.0, f"the turn waited for agy's shutdown ({elapsed:.2f}s)"
        agy = children[0]
        assert agy.poll() is None, 'agy must be left to exit on its own, not killed'
        # agy's own output closes the tool step, and cache-read tokens are reported.
        assert has_event(events, 'tool_result', 'a.txt')
        usage = [ev for ev in events if ev.get('type') == 'usage']
        assert usage and usage[0]['cached'] == 30
        await poll_until(lambda: agy.poll() is not None, timeout=6)
        assert agy.returncode == 0, 'agy exited on its own after its shutdown'
        await poll_until(lambda: agy not in claude_cli._ACTIVE_PROCS)

    run_patched(scenario)


def test_agy_that_never_exits_is_stopped_after_the_grace(tmp_path, children):
    async def scenario():
        events = await run_turn(make_engine(tmp_path, fake_agy([TEXT_LINE, OK_LINE], linger=60)))
        assert has_event(events, 'final')
        await poll_until(lambda: children[0].poll() is not None, timeout=8)
        await poll_until(lambda: children[0] not in claude_cli._ACTIVE_PROCS)

    run_patched(scenario, patch.object(agy_mod, 'EXIT_GRACE_S', 0.5))


def _force_kill(pid):
    if sys.platform == 'win32':
        subprocess.run(['taskkill', '/F', '/PID', str(pid)], capture_output=True)
        return
    import os
    import signal

    with suppress(OSError):
        os.kill(pid, signal.SIGKILL)


# Something agy launched in the background (a render, say) is the owner's work: the grace period
# stops agy and nothing else.
def test_the_grace_stops_agy_but_not_the_work_it_started(tmp_path, children):
    pid_file = tmp_path / 'child.pid'
    alive_marker = tmp_path / 'child.alive'
    worker = (
        'import time\n'
        'time.sleep(1.5)\n'
        f"open({str(alive_marker)!r}, 'w').write('alive')\n"
        'time.sleep(30)\n'
    )
    launcher = (
        'import subprocess\n'
        'import sys\n'
        f'worker = subprocess.Popen([sys.executable, "-c", {worker!r}], '
        'stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n'
        f"open({str(pid_file)!r}, 'w').write(str(worker.pid))\n"
    )
    script = launcher + fake_agy([TEXT_LINE, OK_LINE], linger=60)

    async def scenario():
        events = await run_turn(make_engine(tmp_path, script))
        assert has_event(events, 'final')
        await poll_until(lambda: children[0].poll() is not None, timeout=8)
        await poll_until(alive_marker.exists, timeout=8)

    try:
        run_patched(scenario, patch.object(agy_mod, 'EXIT_GRACE_S', 0.3))
    finally:
        if pid_file.exists():
            _force_kill(int(pid_file.read_text()))


def test_error_result_still_waits_for_the_process(tmp_path, children):
    async def scenario():
        events = await run_turn(make_engine(tmp_path, fake_agy([ERR_LINE], linger=0.8)))
        exited = children[0].poll() is not None
        assert exited, 'an error turn reads stderr and the exit code first'
        assert any(
            ev.get('type') == 'error' and 'boom' in str(ev.get('content')) for ev in events
        ), events

    run_patched(scenario)


def test_which_result_lines_count_as_success():
    is_success = agy_mod.is_success_result
    assert is_success(OK_LINE)
    assert is_success({'type': 'result', 'status': 'success'})
    assert is_success({'event': 'result', 'result': {}})
    assert not is_success(ERR_LINE)
    assert not is_success(TEXT_LINE)
    assert not is_success({'_exit': 0})
    assert not is_success(None)


def _timed_wait(tag, timeout):
    began = time.monotonic()
    tien_trinh_nen.wait_engine_exit(tag, timeout=timeout)
    return time.monotonic() - began


# A tag with nothing noted returns at once, the wait never runs past its cap, and a turn that
# ends in error clears its note along with the rest of its bookkeeping.
def test_adopting_work_waits_for_the_engine_to_exit(monkeypatch):
    monkeypatch.setattr(tien_trinh_nen, 'POSIX', True)

    exited = threading.Event()
    tien_trinh_nen.note_engine_exiting('chat:wait-test:1', exited)
    threading.Timer(0.3, exited.set).start()
    waited = _timed_wait('chat:wait-test:1', timeout=5)
    assert exited.is_set() and 0.2 < waited < 3

    assert _timed_wait('chat:wait-test:none', timeout=5) < 0.1

    tien_trinh_nen.note_engine_exiting('chat:wait-test:2', threading.Event())
    assert _timed_wait('chat:wait-test:2', timeout=0.3) < 1.5

    tien_trinh_nen.note_engine_exiting('chat:wait-test:3', threading.Event())
    tien_trinh_nen.bo_tag('chat:wait-test:3')
    assert _timed_wait('chat:wait-test:3', timeout=5) < 0.1


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
