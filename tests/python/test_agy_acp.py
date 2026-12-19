"""Antigravity chat turns over `agy acp`, which streams the model's thinking (agy_acp.py).

    python tests/python/test_agy_acp.py

Measured on agy 1.5.15: the stream-json mode sends nothing while the model thinks (12 to 18 s on
Gemini Flash before the first word), while `agy acp` sends a summary of the thinking about every
3 s. These tests drive AntigravityCLI and agy_acp against _fake_agy_acp.py, which follows the
measured protocol, and against _fake_agy_stream.py for the fallback."""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

import agy_acp
import antigravity_cli as agy
import claude_cli
import warm_pool

FAKE_ACP = str(Path(__file__).with_name('_fake_agy_acp.py'))
FAKE_STREAM = str(Path(__file__).with_name('_fake_agy_stream.py'))


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_AGY_DIR', str(tmp_path / 'agy'))
    monkeypatch.setenv('NAOTA_WARM_BUDGET_MB', '4000')
    monkeypatch.setenv('NAOTA_AGY_MCP_HOME', '0')
    monkeypatch.delenv('NAOTA_AGY_RESUME', raising=False)
    monkeypatch.delenv('NAOTA_AGY_ACP', raising=False)
    monkeypatch.setattr(
        agy, 'co_co', lambda *names: any(n in (agy_acp.HELP_MARK, '--input-format') for n in names)
    )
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
    mode='full',
    model='gemini-3.8-flash-high',
    effort=None,
    tag='chat:acp-test:1',
):
    agy_cli = agy.AntigravityCLI(
        cwd=str(tmp_path), tag=tag, instructions='RULES OF NAOTA', model=model
    )
    agy_cli.cli_path = sys.executable
    agy_cli.mode = mode
    agy_cli.effort = effort
    agy_cli.stream_turns = True
    agy_cli.warm_key = key
    agy_cli.session_id = session
    agy_cli.resume_prompt = resume
    agy_cli.acp_args = lambda: [sys.executable, '-u', FAKE_ACP, *extra]
    agy_cli.stream_args = lambda cid='': [
        sys.executable,
        '-u',
        FAKE_STREAM,
        *(['--conversation', cid] if cid else []),
    ]
    return agy_cli


async def run_turn(agy_cli, prompt='BOOTSTRAP transcript + question'):
    return [events async for events in agy_cli.query(prompt)]


def run_async(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def kinds(events):
    return [evt['type'] for evt in events]


def test_thinking_streams_before_the_answer_and_the_thread_continues_warm(tmp_path, env):
    warm = env

    async def drive():
        first_ev = build_cli(tmp_path)
        events_1 = await run_turn(first_ev)
        session = events_1[0]
        assert (
            session['type'] == 'session'
            and session['warm'] is False
            and session['cold'] == 'new_thread'
        )
        k = kinds(events_1)
        assert k.index('thinking') < k.index(
            'delta'
        ), 'the thinking shows while the answer is not written yet'
        thought = [evt for evt in events_1 if evt['type'] == 'thinking'][0]['content']
        assert thought.startswith('**Weighing the question**')
        assert ''.join(evt['content'] for evt in events_1 if evt['type'] == 'delta') == 'answer 1'
        assert [evt['content'] for evt in events_1 if evt['type'] == 'final'] == ['answer 1']
        assert first_ev.resumable and first_ev.session_id == session['session_id']
        assert warm.peek('chat-1') is not None and not warm.peek('chat-1').busy

        second = build_cli(tmp_path, session=first_ev.session_id)
        ev2 = await run_turn(second)
        assert ev2[0]['warm'] is True, 'the next turn runs on the warm process'
        assert [evt['content'] for evt in ev2 if evt['type'] == 'final'] == ['answer 2']
        sent_last = read_received(tmp_path)
        assert sent_last[0]['text'] == 'RULES OF NAOTA\n\nBOOTSTRAP transcript + question'
        assert (
            sent_last[1]['text'] == 'HDR\nnext question'
        ), 'a continued thread gets only the facts and the message'
        assert sent_last[0]['pid'] == sent_last[1]['pid'], 'one process served both turns'
        assert sent_last[0]['model'] == 'gemini-3.8-flash-high', 'the model is set on the session'

    run_async(drive())


def test_resume_on_a_new_process_after_the_warm_one_is_gone(tmp_path, env):
    warm = env

    async def drive():
        first_ev = build_cli(tmp_path)
        await run_turn(first_ev)
        warm.forget('chat-1')
        await asyncio.sleep(0.5)
        cli_again = build_cli(tmp_path, session=first_ev.session_id)
        events = await run_turn(cli_again)
        assert events[0]['warm'] is False and events[0]['session_id'] == first_ev.session_id
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == [
            'answer 2'
        ], 'the conversation came back'
        sent_last = read_received(tmp_path)
        assert sent_last[-1]['text'] == 'HDR\nnext question'
        assert sent_last[0]['pid'] != sent_last[-1]['pid']

    run_async(drive())


def test_a_thread_agy_does_not_know_gets_the_whole_context(tmp_path, env):
    async def drive():
        agy_cli = build_cli(tmp_path, session='11111111-2222-3333-4444-555555555555')
        events = await run_turn(agy_cli)
        assert events[0]['cold'] == 'thread_lost'
        assert (
            agy_cli.session_id == events[0]['session_id'] != '11111111-2222-3333-4444-555555555555'
        )
        assert read_received(tmp_path)[-1]['text'].startswith(
            'RULES OF NAOTA\n\nBOOTSTRAP'
        ), 'agy opened a new conversation, so it must get the instructions and the transcript'
        assert agy_cli.resumable

    run_async(drive())


def test_a_thread_opened_on_stream_json_resumes_on_acp(tmp_path, env, monkeypatch):
    async def drive():
        monkeypatch.setenv('NAOTA_AGY_ACP', '0')
        old_cli = build_cli(tmp_path)
        events = await run_turn(old_cli)
        assert not any(
            evt['type'] == 'thinking' for evt in events
        ), 'the stream-json path served this one'
        monkeypatch.setenv('NAOTA_AGY_ACP', '1')
        new = build_cli(tmp_path, session=old_cli.session_id)
        events = await run_turn(new)
        assert (
            events[0]['session_id'] == old_cli.session_id and events[0].get('cold') != 'thread_lost'
        )
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['answer 2']
        assert read_received(tmp_path)[-1]['text'] == 'HDR\nnext question'
        assert any(evt['type'] == 'thinking' for evt in events)

    run_async(drive())


def test_a_model_acp_does_not_take_falls_back_to_stream_json(tmp_path, env):
    async def drive():
        agy_cli = build_cli(tmp_path, model='no-such-model')
        events = await run_turn(agy_cli)
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['answer 1']
        assert not any(evt['type'] == 'thinking' for evt in events)
        assert 'model' not in read_received(tmp_path)[-1], 'the stream-json fake served the turn'
        assert agy_cli.resumable

    run_async(drive())


def test_an_agy_without_acp_falls_back_to_stream_json(tmp_path, env):
    async def drive():
        agy_cli = build_cli(tmp_path, extra=('NOACP',))
        events = await run_turn(agy_cli)
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['answer 1']
        assert events[0]['type'] == 'session'

    run_async(drive())


def test_tool_steps_carry_their_output_and_hub_calls_their_real_name(tmp_path, env):
    warm = env

    async def drive():
        agy_cli = build_cli(tmp_path)
        events = await run_turn(agy_cli, 'BOOTSTRAP RUNCMD MCPCALL')
        calls = [evt for evt in events if evt['type'] == 'tool_call']
        assert [c['name'] for c in calls] == ['run_command', 'naota_connections']
        assert calls[0]['input']['CommandLine'] == 'git status'
        assert calls[1]['input'] == {'op': 'list', 'toolSummary': 'List connections'}
        results = [evt for evt in events if evt['type'] == 'tool_result']
        assert [r['id'] for r in results] == ['call_1', 'call_2']
        assert results[0]['content'].startswith('Command exited with code 0')
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['answer 1']
        assert warm.peek('chat-1') is not None, 'a command that finished leaves nothing behind'

    run_async(drive())


def test_a_command_left_running_hands_the_process_back(tmp_path, env):
    warm = env

    async def drive():
        agy_cli = build_cli(tmp_path)
        await run_turn(agy_cli, 'BOOTSTRAP BGCMD')
        assert (
            warm.peek('chat-1') is None
        ), 'tien_trinh_nen must be able to adopt what it left running'
        assert agy_cli.resumable and 'chat-1' in warm._recipes
        assert not [
            log_file
            for log_file in list(claude_cli._ACTIVE_PROCS)
            if claude_cli._ACTIVE_PROCS.get(log_file) == agy_cli.tag
        ]

    run_async(drive())


def test_permission_requests_follow_the_mode(tmp_path, env):
    async def drive():
        await run_turn(build_cli(tmp_path, key='c-full'), 'BOOTSTRAP ASKPERM')
        assert (tmp_path / 'agy' / 'permission.txt').read_text() == 'a1'
        await run_turn(build_cli(tmp_path, key='c-sug', mode='suggest'), 'BOOTSTRAP ASKPERM')
        assert (
            tmp_path / 'agy' / 'permission.txt'
        ).read_text() == 'r1', 'suggest never approves a tool'
        await run_turn(build_cli(tmp_path, key='c-other'), 'BOOTSTRAP UNKNOWNREQ')
        r = json.loads((tmp_path / 'agy' / 'unknown_req.txt').read_text())
        assert r['error']['code'] == -32601, 'agy never waits on a request Naota does not serve'

    run_async(drive())


def test_effort_goes_on_the_session_only_for_a_model_without_one(tmp_path, env):
    async def drive():
        await run_turn(build_cli(tmp_path, key='e1', model='claude-sonnet-4-6', effort='low'))
        assert read_received(tmp_path)[-1]['effort'] == 'low'
        await run_turn(build_cli(tmp_path, key='e2', model='gemini-3.8-flash-high', effort='low'))
        assert (
            read_received(tmp_path)[-1]['effort'] == ''
        ), "the model's name already carries its effort"
        events = await run_turn(
            build_cli(tmp_path, key='e3', model='claude-sonnet-4-6', effort='max')
        )
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == [
            'answer 1'
        ], 'a level it lacks is skipped'
        assert read_received(tmp_path)[-1]['effort'] == ''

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


def test_a_refusal_is_an_error_and_the_thread_is_not_kept(tmp_path, env):
    warm = env

    async def drive():
        agy_cli = build_cli(tmp_path)
        events = await run_turn(agy_cli, 'BOOTSTRAP REFUSE')
        assert any(evt['type'] == 'error' for evt in events)
        assert not agy_cli.resumable and warm.peek('chat-1') is None

    run_async(drive())


def test_stop_mid_turn_ends_the_process_and_keeps_nothing(tmp_path, env):
    warm = env

    async def drive():
        agy_cli = build_cli(tmp_path)
        task = asyncio.create_task(run_turn(agy_cli, 'BOOTSTRAP SLOW'))
        deadline = time.monotonic() + 10
        while not read_received(tmp_path) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        procs = [
            log_file
            for log_file in list(claude_cli._ACTIVE_PROCS)
            if claude_cli._ACTIVE_PROCS.get(log_file) == agy_cli.tag
        ]
        assert procs
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        deadline = time.monotonic() + 8
        while procs[0].poll() is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert procs[0].poll() is not None
        assert warm.peek('chat-1') is None and not agy_cli.resumable

    run_async(drive())


def test_typing_reopens_an_expired_process_on_the_same_thread(tmp_path, env):
    warm = env

    async def drive():
        first_ev = build_cli(tmp_path)
        await run_turn(first_ev)
        assert warm.reap(now=time.monotonic() + 10**6) == 1
        assert warm.prewarm('chat-1'), 'the owner started typing: reopen it ahead of the message'
        deadline = time.monotonic() + 10
        while warm.peek('chat-1') is None and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert warm.peek('chat-1') is not None
        nxt = build_cli(tmp_path, session=first_ev.session_id)
        events = await run_turn(nxt)
        assert events[0]['warm'] is True
        assert [evt['content'] for evt in events if evt['type'] == 'final'] == ['answer 2']

    run_async(drive())


def test_a_stream_json_slot_is_not_taken_for_an_acp_turn(tmp_path, env, monkeypatch):
    warm = env

    async def drive():
        monkeypatch.setenv('NAOTA_AGY_ACP', '0')
        old_cli = build_cli(tmp_path)
        await run_turn(old_cli)
        assert warm.peek('chat-1') is not None
        monkeypatch.setenv('NAOTA_AGY_ACP', '1')
        new = build_cli(tmp_path, session=old_cli.session_id)
        events = await run_turn(new)
        assert events[0]['warm'] is False and events[0]['cold'] == 'config_changed'

    run_async(drive())


def servers_sent(tmp_path):
    log_file = tmp_path / 'agy' / 'servers.jsonl'
    return (
        [json.loads(x) for x in log_file.read_text(encoding='utf-8').splitlines()]
        if log_file.exists()
        else []
    )


HUB_CFG = {
    'serverUrl': 'http://127.0.0.1:7777/hub/mcp',
    'url': 'http://127.0.0.1:7777/hub/mcp',
    'headers': {'Authorization': 'Bearer t0k', 'X-Naota-Vault': '/brains/a'},
    'disabled': False,
}


# agy acp reads the HOME mcp_config but not <cwd>/.agents/mcp_config.json (measured on 1.5.15). So
# Naota hands the workspace entries and this turn's hub entry to the session itself, for a new
# thread and for a resume alike.
def test_the_session_gets_this_turn_s_hub_and_the_workspace_servers(tmp_path, env):
    (tmp_path / '.agents').mkdir()
    (tmp_path / '.agents' / 'mcp_config.json').write_text(
        json.dumps(
            {
                'mcpServers': {
                    'naota': {
                        'serverUrl': 'http://stale/hub',
                        'headers': {'X-Naota-Vault': '/brains/other'},
                    },
                    'notes': {'command': 'node', 'args': ['notes.js'], 'env': {'TOKEN': 'x'}},
                    'off': {'serverUrl': 'http://off', 'disabled': True},
                }
            }
        ),
        encoding='utf-8',
    )

    async def drive():
        first_ev = build_cli(tmp_path)
        first_ev.hub_entry = HUB_CFG
        await run_turn(first_ev)
        sent_last = servers_sent(tmp_path)[-1]
        assert sent_last['method'] == 'session/new'
        server_by_name = {server['name']: server for server in sent_last['mcpServers']}
        assert set(server_by_name) == {'naota', 'notes'}, 'a disabled entry stays out'
        heads = server_by_name['naota']['headers']
        assert (
            heads[-1]['name'] == 'X-Naota-Turn' and heads[-1]['value']
        ), 'the hub entry carries the lane key'
        assert dict(server_by_name['naota'], headers=heads[:-1]) == {
            'type': 'http',
            'name': 'naota',
            'url': 'http://127.0.0.1:7777/hub/mcp',
            'headers': [
                {'name': 'Authorization', 'value': 'Bearer t0k'},
                {'name': 'X-Naota-Vault', 'value': '/brains/a'},
            ],
        }, "this turn's hub wins over the workspace file"
        assert server_by_name['notes'] == {
            'name': 'notes',
            'command': 'node',
            'args': ['notes.js'],
            'env': [{'name': 'TOKEN', 'value': 'x'}],
        }
        env.forget('chat-1')
        await asyncio.sleep(0.5)
        cli_again = build_cli(tmp_path, session=first_ev.session_id)
        cli_again.hub_entry = HUB_CFG
        await run_turn(cli_again)
        sent_last = servers_sent(tmp_path)[-1]
        assert sent_last['method'] == 'session/resume' and {
            server['name'] for server in sent_last['mcpServers']
        } == {
            'naota',
            'notes',
        }

    run_async(drive())


def _turn_key(tmp_path):
    sent_last = servers_sent(tmp_path)[-1]
    hub = [server for server in sent_last['mcpServers'] if server['name'] == 'naota'][0]
    keys = [h['value'] for h in hub['headers'] if h['name'] == 'X-Naota-Turn']
    assert len(keys) == 1
    return keys[0]


# The owner's dashboard chat on Antigravity used to reach the hub without X-Naota-Turn, so every hub
# tool read as "no turn". The turn key is valid while the turn runs and for nobody after it, and the
# warm process keeps the same key for the next turn.
def test_hub_tools_know_the_owner_turn_and_nobody_between_turns(tmp_path, env):
    import self_upgrade
    import turn_context

    async def one(agy_cli, run_turn):
        tok = turn_context.bind(run_turn)
        captured = None
        try:
            async for events in agy_cli.query('BOOTSTRAP transcript + question'):
                if captured is None:
                    captured = turn_context.resolve_key(_turn_key(tmp_path))
        finally:
            turn_context.reset(tok)
        return captured

    async def drive():
        first_ev = build_cli(tmp_path)
        first_ev.hub_entry = HUB_CFG
        owner = turn_context.make('dashboard', chat_id='s1', la_chu=True)
        captured = await one(first_ev, owner)
        assert captured and captured['la_chu'] is True and self_upgrade.owner_turn(captured)
        key = _turn_key(tmp_path)
        assert turn_context.resolve_key(key) is None, 'the key names nobody between turns'
        nxt = build_cli(tmp_path, session=first_ev.session_id)
        nxt.hub_entry = HUB_CFG
        captured = await one(
            nxt, turn_context.make('dashboard', chat_id='s1', la_chu=True, message_id=2)
        )
        assert (
            captured and captured['message_id'] == 2
        ), "the warm process's key follows the next turn"
        assert _turn_key(tmp_path) == key, 'the warm process was reused, not reopened'
        assert turn_context.resolve_key(key) is None

    run_async(drive())


def test_no_hub_entry_no_turn_key(tmp_path, env):
    (tmp_path / '.agents').mkdir()
    (tmp_path / '.agents' / 'mcp_config.json').write_text(
        json.dumps({'mcpServers': {'naota': {'serverUrl': 'http://elsewhere/hub'}}}),
        encoding='utf-8',
    )

    async def drive():
        await run_turn(build_cli(tmp_path))
        hub = [
            server
            for server in servers_sent(tmp_path)[-1]['mcpServers']
            if server['name'] == 'naota'
        ][0]
        assert all(
            h['name'] != 'X-Naota-Turn' for h in hub['headers']
        ), 'a workspace entry Naota did not write for this turn never gets the key'

    run_async(drive())


def test_another_brain_s_hub_opens_another_process(tmp_path, env):
    async def drive():
        first_ev = build_cli(tmp_path)
        first_ev.hub_entry = HUB_CFG
        await run_turn(first_ev)
        other = build_cli(tmp_path, session=first_ev.session_id)
        other.hub_entry = dict(
            HUB_CFG, headers={'Authorization': 'Bearer t0k', 'X-Naota-Vault': '/brains/b'}
        )
        events = await run_turn(other)
        assert (
            events[0]['warm'] is False and events[0]['cold'] == 'config_changed'
        ), "a process opened with another brain's hub must not serve this turn"

    run_async(drive())


def test_a_hub_tool_named_the_acp_way_shows_its_real_name(tmp_path, env):
    async def drive():
        agy_cli = build_cli(tmp_path)
        agy_cli.hub_entry = HUB_CFG
        events = await run_turn(agy_cli, 'BOOTSTRAP MCPACP')
        call = [evt for evt in events if evt['type'] == 'tool_call'][0]
        assert call['name'] == 'naota_connections'
        assert call['input'] == {'op': 'list', 'toolSummary': 'List connections'}
        assert [evt for evt in events if evt['type'] == 'tool_result'][0]['id'] == 'call_4'

    run_async(drive())


# Pure parts (no process involved).
def test_unwrap_mcp_name():
    server_list = agy_acp.server_names(
        type('C', (), {})(), [{'name': 'naota'}, {'name': 'probe_ws'}]
    )
    assert agy_acp.unwrap_mcp_name(
        'mcp_naota_naota_run_tool',
        {'name': 'pos_order', 'args': {'id': 1}, 'toolSummary': 'Read order'},
        server_list,
    ) == ('pos_order', {'id': 1, 'toolSummary': 'Read order'})
    assert agy_acp.unwrap_mcp_name('mcp_naota_naota_task', {'op': 'list'}, server_list) == (
        'naota_task',
        {'op': 'list'},
    )
    assert agy_acp.unwrap_mcp_name('mcp_probe_ws_probe_secret_word', {}, server_list) == (
        'probe_secret_word',
        {},
    ), 'a server name with an underscore is matched whole'
    assert agy_acp.unwrap_mcp_name('run_command', {'CommandLine': 'ls'}, server_list) == (
        'run_command',
        {'CommandLine': 'ls'},
    )
    assert agy_acp.unwrap_mcp_name('mcp_unknown_tool', {}, server_list) == ('mcp_unknown_tool', {})


def test_acp_server_shapes():
    assert agy_acp.acp_server('a', {'url': 'http://x', 'headers': {'K': 'V'}}) == {
        'type': 'http',
        'name': 'a',
        'url': 'http://x',
        'headers': [{'name': 'K', 'value': 'V'}],
    }
    assert agy_acp.acp_server('b', {'command': 'npx', 'args': ['-y', 3]}) == {
        'name': 'b',
        'command': 'npx',
        'args': ['-y', '3'],
        'env': [],
    }
    assert agy_acp.acp_server('c', {'serverUrl': 'http://x', 'disabled': True}) is None
    assert agy_acp.acp_server('d', {'nothing': 1}) is None
    assert agy_acp.acp_server('e', 'junk') is None


def test_translate_maps_every_update():
    acp_state = agy_acp.new_state()
    assert agy_acp.translate(
        {'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': 'Hi'}},
        acp_state,
    ) == [{'type': '_text', 'content': 'Hi'}]
    assert agy_acp.translate(
        {
            'sessionUpdate': 'agent_thought_chunk',
            'content': {'type': 'text', 'text': '  Planning.\n\n'},
        },
        acp_state,
    ) == [{'type': 'thinking', 'content': 'Planning.'}]
    assert (
        agy_acp.translate(
            {'sessionUpdate': 'agent_thought_chunk', 'content': {'type': 'text', 'text': ' '}},
            acp_state,
        )
        == []
    )
    first_ev = agy_acp.translate(
        {
            'sessionUpdate': 'tool_call',
            'toolCallId': 't1',
            'name': 'read_file',
            'rawInput': {'Path': 'a.md'},
            'status': 'in_progress',
        },
        acp_state,
    )
    assert first_ev == [
        {'type': 'tool_call', 'name': 'read_file', 'id': 't1', 'input': {'Path': 'a.md'}}
    ]
    done = agy_acp.translate(
        {
            'sessionUpdate': 'tool_call_update',
            'toolCallId': 't1',
            'status': 'failed',
            'content': [{'type': 'content', 'content': {'type': 'text', 'text': 'no file'}}],
        },
        acp_state,
    )
    assert done == [{'type': 'tool_result', 'id': 't1', 'status': 'error', 'content': 'no file'}]
    assert (
        agy_acp.translate(
            {'sessionUpdate': 'tool_call_update', 'toolCallId': 't1', 'status': 'failed'}, acp_state
        )
        == []
    )

    # An update for a step that was never announced still shows the step first.
    late = agy_acp.translate(
        {
            'sessionUpdate': 'tool_call_update',
            'toolCallId': 't2',
            'name': 'write_file',
            'status': 'completed',
            'rawOutput': {},
        },
        acp_state,
    )
    assert [evt['type'] for evt in late] == ['tool_call', 'tool_result']
    agy_acp.translate({'sessionUpdate': 'usage_update', 'used': 4321, 'size': 1}, acp_state)
    assert acp_state['context'] == 4321
    assert (
        agy_acp.translate({'sessionUpdate': 'session_info_update', 'title': 'x'}, acp_state) == []
    )


def test_usage_is_the_turn_s_own_with_the_thread_size():
    u = agy_acp.usage_event(
        {'inputTokens': 200, 'outputTokens': 2, 'cachedReadTokens': 10000, 'totalTokens': 10202},
        10201,
    )
    assert u == {
        'type': 'usage',
        'context_tokens': 10201,
        'input_tokens': 200,
        'output_tokens': 2,
        'total_tokens': 10202,
        'cached': 10000,
    }
    assert agy_acp.usage_event({'inputTokens': 5, 'cachedReadTokens': 7}, 0)['context_tokens'] == 12
    assert agy_acp.usage_event({}, 9) is None


def test_permission_answers_fail_closed():
    req = {
        'jsonrpc': '2.0',
        'id': 9,
        'method': 'session/request_permission',
        'params': {
            'options': [
                {'optionId': 'y', 'kind': 'allow_always'},
                {'optionId': 'n', 'kind': 'reject_once'},
            ]
        },
    }
    pick = lambda mode: json.loads(agy_acp.answer_request(req, mode))['result']['outcome']
    assert pick('full') == {'outcome': 'selected', 'optionId': 'y'}
    assert pick('auto') == {'outcome': 'selected', 'optionId': 'y'}
    assert pick('suggest') == {'outcome': 'selected', 'optionId': 'n'}
    assert pick('weird') == {'outcome': 'selected', 'optionId': 'n'}
    only_allow = dict(req, params={'options': [{'optionId': 'y', 'kind': 'allow_once'}]})
    assert json.loads(agy_acp.answer_request(only_allow, 'suggest'))['result']['outcome'] == {
        'outcome': 'cancelled'
    }
    other = json.loads(agy_acp.answer_request({'id': 3, 'method': 'terminal/create'}, 'full'))
    assert other['error']['code'] == -32601


def test_effort_rule():
    cfg = [{'id': 'thought_level', 'options': [{'value': 'low'}, {'value': 'high'}]}]
    assert agy_acp.effort_for('claude-sonnet-4-6', 'low', cfg) == 'low'
    assert agy_acp.effort_for('claude-sonnet-4-6', 'medium', cfg) == ''
    assert agy_acp.effort_for('gemini-3.8-flash-high', 'low', cfg) == ''
    assert agy_acp.effort_for('claude-sonnet-4-6', None, cfg) == ''
    assert (
        agy_acp.effort_for('claude-sonnet-4-6', 'high') == 'high'
    ), 'no option list: try it, agy may refuse'


def test_the_wire_carries_ascii_only():
    line = agy_acp.request_line(
        4, 'session/prompt', {'prompt': [{'type': 'text', 'text': 'Xin chào'}]}
    )
    assert line.endswith('\n') and line.isascii()
    assert json.loads(line)['params']['prompt'][0]['text'] == 'Xin chào'


def test_acp_args_carry_the_permission_flags_and_no_model(monkeypatch):
    monkeypatch.setattr(agy, 'co_co', lambda *names: True)
    agy_cli = agy.AntigravityCLI(cwd='.', model='gemini-3.8-flash-low')
    agy_cli.cli_path, agy_cli.mode = 'agy', 'full'
    agy_cli.include_dirs = ['/data/x']
    assert agy_cli.acp_args() == [
        'agy',
        'acp',
        '--dangerously-skip-permissions',
        '--add-dir',
        '/data/x',
    ]
    agy_cli.mode = 'suggest'
    assert agy_cli.acp_args()[:3] == ['agy', 'acp', '--sandbox']
    assert '--model' not in agy_cli.acp_args()


def test_main_relays_the_thinking():
    src = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    start = src.index('async def _turn_lane_antigravity(t):')
    branch = src[start : src.index('async def _codex_heal_model(', start)]
    assert 'elif kind == "thinking":' in branch
    assert '{"type": "thinking", "content": ev["content"]}' in branch


if __name__ == '__main__':
    raise SystemExit(pytest.main([__file__, '-q']))
