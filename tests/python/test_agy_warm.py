"""Antigravity chat turns on a warm agy that resumes its conversation (agy_warm.py).

    python tests/python/test_agy_warm.py

The owner measured on agy 1.5.15 with Naota's 58 KB context: one process per turn needed 11.6 s
to the first word, a warm process resuming its conversation 1.6 to 2.7 s. These tests drive the
real AntigravityCLI and agy_warm against _fake_agy_stream.py, which follows the measured protocol
(init before any message, one `result` per stdin line, an unknown `--conversation` silently opens
a new one, running-total usage)."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import agy_warm
import antigravity_cli as agy
import claude_cli
import warm_pool

FAKE = str(Path(__file__).with_name('_fake_agy_stream.py'))


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_AGY_DIR', str(tmp_path / 'agy'))
    monkeypatch.setenv('NAOTA_WARM_BUDGET_MB', '4000')
    monkeypatch.setenv('NAOTA_AGY_MCP_HOME', '0')
    monkeypatch.delenv('NAOTA_AGY_RESUME', raising=False)
    monkeypatch.setattr(agy, 'co_co', lambda *names: '--input-format' in names)
    warm = warm_pool.Pool()
    monkeypatch.setattr(warm_pool, 'POOL', warm)
    yield warm
    asyncio.run(warm.close_all())


def read_received(tmp_path):
    log_file = tmp_path / 'agy' / 'received.jsonl'
    return (
        [json.loads(x) for x in log_file.read_text(encoding='utf-8').splitlines()]
        if log_file.exists()
        else []
    )


def build_cli(
    tmp_path,
    *,
    key='chat-1',
    session=None,
    resume='HDR\nnext question',
    extra=(),
    tag='chat:warm-test:1',
):
    agy_cli = agy.AntigravityCLI(cwd=str(tmp_path), tag=tag, instructions='RULES OF NAOTA')
    agy_cli.cli_path = sys.executable
    agy_cli.mode = 'full'
    agy_cli.stream_turns = True
    agy_cli.warm_key = key
    agy_cli.session_id = session
    agy_cli.resume_prompt = resume
    agy_cli.stream_args = lambda cid='': [
        sys.executable,
        '-u',
        FAKE,
        *extra,
        *(['--conversation', cid] if cid else []),
    ]
    return agy_cli


async def run_turn(agy_cli, prompt='BOOTSTRAP transcript + question'):
    return [events async for events in agy_cli.query(prompt)]


def run_async(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def test_new_thread_sends_the_whole_context_once_then_only_the_new_message(tmp_path, env):
    warm = env

    async def drive():
        first_cli = build_cli(tmp_path)
        ev1 = await run_turn(first_cli)
        session = [evt for evt in ev1 if evt['type'] == 'session'][0]
        assert session['warm'] is False and session['cold'] == 'new_thread'
        assert [evt['content'] for evt in ev1 if evt['type'] == 'final'] == ['answer 1']
        assert first_cli.resumable and first_cli.session_id == session['session_id']
        slot = warm.peek('chat-1')
        assert slot is not None and not slot.busy, 'the process stays for the next turn'

        second_cli = build_cli(tmp_path, session=first_cli.session_id)
        ev2 = await run_turn(second_cli)
        session2 = [evt for evt in ev2 if evt['type'] == 'session'][0]
        assert session2['warm'] is True, 'the next turn runs on the warm process'
        assert [evt['content'] for evt in ev2 if evt['type'] == 'final'] == [
            'answer 2'
        ], 'same conversation'
        assert second_cli.session_id == first_cli.session_id and second_cli.resumable

        sent_lines = read_received(tmp_path)
        assert sent_lines[0]['text'] == 'RULES OF NAOTA\n\nBOOTSTRAP transcript + question'
        assert (
            sent_lines[1]['text'] == 'HDR\nnext question'
        ), 'a continued thread gets only the facts and the message'
        assert sent_lines[0]['pid'] == sent_lines[1]['pid'], 'one process served both turns'

    run_async(drive())


def test_resume_on_a_new_process_after_the_warm_one_is_gone(tmp_path, env):
    warm = env

    async def drive():
        first_cli = build_cli(tmp_path)
        await run_turn(first_cli)
        warm.forget('chat-1')
        await asyncio.sleep(0.5)
        again = build_cli(tmp_path, session=first_cli.session_id)
        events = await run_turn(again)
        session = [evt for evt in events if evt['type'] == 'session'][0]
        assert session['warm'] is False and session['session_id'] == first_cli.session_id
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == [
            'answer 2'
        ], 'the conversation came back'
        sent_lines = read_received(tmp_path)
        assert sent_lines[-1]['text'] == 'HDR\nnext question'
        assert sent_lines[0]['pid'] != sent_lines[-1]['pid']

    run_async(drive())


def test_a_thread_agy_does_not_know_gets_the_whole_context(tmp_path, env):
    async def drive():
        agy_cli = build_cli(tmp_path, session='11111111-2222-3333-4444-555555555555')
        events = await run_turn(agy_cli)
        session = [evt for evt in events if evt['type'] == 'session'][0]
        assert session['cold'] == 'thread_lost'
        assert agy_cli.session_id == session['session_id'] != '11111111-2222-3333-4444-555555555555'
        assert read_received(tmp_path)[-1]['text'].startswith(
            'RULES OF NAOTA\n\nBOOTSTRAP'
        ), 'agy opened a new conversation, so it must get the instructions and the transcript'
        assert agy_cli.resumable

    run_async(drive())


def test_a_command_left_running_hands_the_process_back(tmp_path, env):
    warm = env

    async def drive():
        agy_cli = build_cli(tmp_path)
        events = await run_turn(agy_cli, 'BOOTSTRAP BGCMD')
        assert any(evt['type'] == 'tool_call' and evt['name'] == 'run_command' for evt in events)
        assert (
            warm.peek('chat-1') is None
        ), 'tien_trinh_nen must be able to adopt what it left running'
        assert agy_cli.resumable, 'the thread is still good to resume'
        assert (
            'chat-1' in warm._recipes
        ), 'typing the next message still reopens a process ahead of it'
        proc_list = [
            log_file
            for log_file in list(claude_cli._ACTIVE_PROCS)
            if claude_cli._ACTIVE_PROCS.get(log_file) == agy_cli.tag
        ]
        assert not proc_list

        fin = build_cli(tmp_path, key='chat-2')
        await run_turn(fin, 'BOOTSTRAP RUNCMD')
        assert warm.peek('chat-2') is not None, 'a command that finished leaves nothing behind'

    run_async(drive())


def test_typing_reopens_an_expired_process_on_the_same_thread(tmp_path, env):
    warm = env

    async def drive():
        first_cli = build_cli(tmp_path)
        await run_turn(first_cli)
        assert warm.reap(now=time.monotonic() + 10**6) == 1, 'the idle process expires'
        assert warm.peek('chat-1') is None
        assert warm.prewarm('chat-1'), 'the owner started typing: reopen it ahead of the message'
        deadline = time.monotonic() + 10
        while warm.peek('chat-1') is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert warm.peek('chat-1') is not None
        nxt = build_cli(tmp_path, session=first_cli.session_id)
        events = await run_turn(nxt)
        assert [evt for evt in events if evt['type'] == 'session'][0]['warm'] is True
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['answer 2']
        assert read_received(tmp_path)[-1]['text'] == 'HDR\nnext question'

    run_async(drive())


def test_left_running_rules():
    done_msg = 'Command exited with code 0.\nOutput: ok'
    assert not agy_warm.left_running('run_command', {'CommandLine': 'git status'}, done_msg)
    assert not agy_warm.left_running('run_command', {'CommandLine': 'echo hi && dir'}, done_msg)
    assert agy_warm.left_running(
        'run_command', {'CommandLine': 'nohup ffmpeg -i a.mp4 b.mp4 &'}, done_msg
    )
    assert agy_warm.left_running('run_command', {'CommandLine': 'Start-Process ffmpeg'}, done_msg)
    assert agy_warm.left_running(
        'run_command', {'CommandLine': 'npm run dev'}, 'Command is running in background'
    )
    assert not agy_warm.left_running('view_file', {'AbsolutePath': 'a.md'}, '')


def test_usage_is_the_turn_s_own_not_the_process_total(tmp_path, env):
    async def drive():
        first_cli = build_cli(tmp_path)
        await run_turn(first_cli)
        second_cli = build_cli(tmp_path, session=first_cli.session_id)
        events = await run_turn(second_cli)
        usage = [evt for evt in events if evt['type'] == 'usage'][0]
        assert usage['input_tokens'] == 200 and usage['cached'] == 10000, usage
        assert usage['context_tokens'] == 10200

    run_async(drive())


def test_no_init_falls_back_to_the_one_shot_turn(tmp_path, env):
    async def drive():
        agy_cli = build_cli(tmp_path, extra=('NOINIT',))
        agy_cli._build_args = lambda *a, **kw: [
            sys.executable,
            '-u',
            '-c',
            'print(\'{"event":"result","result":{"status":"SUCCESS",'
            '"response":"one-shot answer"}}\', flush=True)',
        ]
        agy_cli._chon_duong = lambda full: 'argv'
        events = await run_turn(agy_cli)
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['one-shot answer']
        assert not any(evt['type'] == 'session' for evt in events)
        assert not agy_cli.resumable, 'a one-shot thread is never stored for a resume'

    run_async(drive())


def test_a_busy_provider_before_any_work_retries_one_shot(tmp_path, env):
    async def drive():
        agy_cli = build_cli(tmp_path)
        agy_cli._build_args = lambda *a, **kw: [
            sys.executable,
            '-u',
            '-c',
            'print(\'{"event":"result","result":{"status":"SUCCESS",'
            '"response":"after retry"}}\', flush=True)',
        ]
        agy_cli._chon_duong = lambda full: 'argv'
        events = await run_turn(agy_cli, 'BOOTSTRAP FAIL503')
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['after retry']
        assert not any(evt['type'] == 'error' for evt in events), 'the 503 was handled, not shown'
        assert not agy_cli.resumable

    run_async(drive())


def test_stop_mid_turn_ends_the_process_and_keeps_nothing(tmp_path, env):
    warm = env

    async def drive():
        agy_cli = build_cli(tmp_path)
        task = asyncio.create_task(run_turn(agy_cli, 'BOOTSTRAP SLOW'))
        deadline = time.monotonic() + 10
        while not read_received(tmp_path) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        proc_list = [
            log_file
            for log_file in list(claude_cli._ACTIVE_PROCS)
            if claude_cli._ACTIVE_PROCS.get(log_file) == agy_cli.tag
        ]
        assert proc_list
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        deadline = time.monotonic() + 8
        while proc_list[0].poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert proc_list[0].poll() is not None
        assert warm.peek('chat-1') is None
        assert not agy_cli.resumable

    run_async(drive())


def test_switch_off_restores_one_process_per_turn(tmp_path, env, monkeypatch):
    monkeypatch.setenv('NAOTA_AGY_RESUME', '0')

    async def drive():
        agy_cli = build_cli(tmp_path)
        agy_cli._build_args = lambda *a, **kw: [
            sys.executable,
            '-u',
            '-c',
            'print(\'{"event":"result","result":{"status":"SUCCESS",'
            '"response":"classic"}}\', flush=True)',
        ]
        agy_cli._chon_duong = lambda full: 'argv'
        events = await run_turn(agy_cli)
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['classic']
        assert read_received(tmp_path) == []

    run_async(drive())


def test_the_wire_carries_ascii_only():
    line = agy_warm.message_line('Xin chào, đây là tiếng Việt')
    assert line.endswith('\n') and line.isascii()
    assert json.loads(line)['message']['content'] == 'Xin chào, đây là tiếng Việt'


def test_stream_args_have_no_prompt_flag_and_no_print_timeout(monkeypatch):
    monkeypatch.setattr(agy, 'co_co', lambda *names: True)
    agy_cli = agy.AntigravityCLI(cwd='.')
    agy_cli.cli_path, agy_cli.mode, agy_cli.model = 'agy', 'full', 'gemini-x-low'
    stream_argv = agy_cli.stream_args('abc')
    assert stream_argv[stream_argv.index('--input-format') + 1] == 'stream-json'
    assert stream_argv[stream_argv.index('--output-format') + 1] == 'stream-json'
    assert stream_argv[stream_argv.index('--conversation') + 1] == 'abc'
    assert '-p' not in stream_argv and '--print-timeout' not in stream_argv
    assert '--conversation' not in agy_cli.stream_args('')


def test_sessions_keep_and_clear_the_conversation(tmp_path):
    import sessions

    session_store = sessions.SessionStore(db_path=tmp_path / 'chat.db')
    session_id = session_store.get_or_create(None, brain='b', engine='antigravity-cli', model='m')
    session_store.set_agy_conversation_id(session_id, 'conv-1')
    assert session_store.get_session(session_id)[sessions.AGY_THREAD_COLUMN] == 'conv-1'
    assert session_store.clear_native_threads(session_id, keep='antigravity-cli') == []
    assert session_store.get_session(session_id)[sessions.AGY_THREAD_COLUMN] == 'conv-1'
    assert 'antigravity-cli' in session_store.clear_native_threads(
        session_id, keep='codex'
    ), 'another engine ran a turn'
    assert not session_store.get_session(session_id)[sessions.AGY_THREAD_COLUMN]

    # A new column would make the improvement trials refuse the sessions database, because their list of
    # allowed columns is pinned.
    import improvement_trial_sql_context as trial_sql

    assert sessions.AGY_THREAD_COLUMN in trial_sql._SESSION_COLUMNS


def test_main_wires_the_chat_branch():
    src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    start = src.index('elif prov == "antigravity-cli":')
    code_branch = src[start : src.index('elif prov == "openai-oauth":', start)]
    assert 'acli.stream_turns = True' in code_branch and 'acli.warm_key = conv_sid' in code_branch
    assert 'acli.resume_prompt' in code_branch and 'stable=_a_stable' in code_branch
    stored_only_when_answered = 'if getattr(acli, "resumable", False) and acli.session_id:'
    assert stored_only_when_answered in code_branch, 'only a thread that answered is stored'
    assert 'compaction.nen_mach_thue_bao(' in code_branch, "a long thread rotates like Grok's"
    forget = src[src.index('def _forget_agy_session()') :]
    forget = forget[: forget.index('\n\n\n')]
    assert 'warm_pool.POOL.drop_kind(agy_warm.KIND)' in forget, 'the shared reset drops warm agy'
    for route in ('async def antigravity_logout(', 'async def antigravity_reconnect('):
        body = src[src.index(route) :]
        body = body[: body.index('\n\n\n')]
        assert '_forget_agy_session()' in body, 'sign-out and reconnect drop warm agy'


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
