"""Customer bots answer on Antigravity CLI, limited to the bot's own access, on the same model.

Run offline: python tests/run.py agy_bot_isolated

House rule (docs/quy-uoc-dev.md): when one brain has a permission gap, the fix goes into that
brain. A bot is never refused and never switched to a different model. Left alone, `agy` reads
the shared HOME MCP config (with the owner's hub and the owner's servers) and keeps its built-in
file and terminal tools. A bot turn therefore runs over `agy acp` with:
- "naota" pointing at the bot's own hub entry (or at a server without tools), and every HOME
  server shadowed by an empty one;
- every permission request rejected unless it targets "naota", plus `--sandbox` and an empty
  working folder;
- a tripwire that stops the turn at the first native step, with a single retry on the same
  model;
- no warm process, no resumed thread, and no stream-json or one-shot fallback.
The fake agy in _fake_agy_acp.py speaks the protocol as captured from agy 1.5.15.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

import agy_acp
import antigravity_cli
import warm_pool

HERE = Path(__file__)
FAKE_ACP = str(HERE.with_name('_fake_agy_acp.py'))
FAKE_STREAM = str(HERE.with_name('_fake_agy_stream.py'))
MODEL = 'gemini-3.8-flash-high'
ALLOW = {'optionId': 'a1', 'kind': 'allow_once'}
REJECT = {'optionId': 'r1', 'kind': 'reject_once'}
BOT_HUB = {
    'serverUrl': 'http://127.0.0.1:2/hub/mcp',
    'headers': {'Authorization': 'Bearer t', 'X-Naota-Mode': 'read_docs', 'X-Naota-Bot': '1'},
}


def acp_and_stream_flags(*names):
    return any(name in (agy_acp.HELP_MARK, '--input-format') for name in names)


def write_json(path, data):
    path.write_text(json.dumps(data), encoding='utf-8')


def read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(row) for row in path.read_text(encoding='utf-8').splitlines()]


@pytest.fixture(autouse=True)
def owner_setup(tmp_path, monkeypatch):
    monkeypatch.setenv('FAKE_AGY_DIR', str(tmp_path / 'agy'))
    monkeypatch.setenv('NAOTA_WARM_BUDGET_MB', '4000')
    for name in ('NAOTA_AGY_MCP_HOME', 'NAOTA_AGY_ACP'):
        monkeypatch.delenv(name, raising=False)
    # The owner's HOME MCP config: their hub with full access plus one server of their own.
    owner_config = tmp_path / 'home_mcp.json'
    owner_hub = {'serverUrl': 'http://127.0.0.1:1/hub/mcp', 'headers': {'X-Naota-Mode': 'full'}}
    owner_servers = {'naota': owner_hub, 'gmail': {'command': 'gmail-mcp', 'args': []}}
    write_json(owner_config, {'mcpServers': owner_servers})
    monkeypatch.setenv('NAOTA_AGY_MCP_CONFIG', str(owner_config))
    monkeypatch.setattr(antigravity_cli, 'co_co', acp_and_stream_flags)
    fresh_pool = warm_pool.Pool()
    monkeypatch.setattr(warm_pool, 'POOL', fresh_pool)
    yield fresh_pool
    asyncio.run(fresh_pool.close_all())


def bot_cli(tmp_path, *, hub=BOT_HUB, mode='full'):
    workdir = tmp_path / 'bot_cwd'
    workdir.mkdir(exist_ok=True)
    client = antigravity_cli.AntigravityCLI(
        cwd=str(workdir), tag='bot:c1', instructions='BOT ROLE', model=MODEL
    )
    client.cli_path = sys.executable
    client.mode = mode
    client.bot_turn = True
    client.hub_entry = hub
    # Settings an owner chat would leave behind; a bot turn has to disregard every one of them.
    client.stream_turns = True
    client.warm_key = 'owner-chat'
    client.session_id = 'some-thread'
    client.acp_args = lambda: [sys.executable, '-u', FAKE_ACP]
    client.stream_args = lambda cid='': [sys.executable, '-u', FAKE_STREAM]
    return client


def drain(stream):
    async def gather():
        return [event async for event in stream]

    return asyncio.run(gather())


def turn(client, prompt='customer question'):
    return drain(client.query(prompt))


def servers_sent(tmp_path):
    return read_jsonl(tmp_path / 'agy' / 'servers.jsonl')


def received(tmp_path):
    return read_jsonl(tmp_path / 'agy' / 'received.jsonl')


def contents(events, kind):
    return [event['content'] for event in events if event['type'] == kind]


def permission_request(request_id, call_id, name, raw_input=None):
    tool_call = {'toolCallId': call_id, 'name': name}
    if raw_input is not None:
        tool_call['rawInput'] = raw_input
    return {
        'jsonrpc': '2.0',
        'id': request_id,
        'method': 'session/request_permission',
        'params': {'toolCall': tool_call, 'options': [ALLOW, REJECT]},
    }


def chosen_outcome(request, *policy):
    return json.loads(agy_acp.answer_request(request, *policy))['result']['outcome']


def tool_call_update(call_id=None, name=None, kind='tool_call', **extra):
    update = {'sessionUpdate': kind, **extra}
    if call_id is not None:
        update['toolCallId'] = call_id
    if name is not None:
        update['name'] = name
    return update


# Which tool names count as a call to the "naota" hub.
def test_hub_call_names():
    servers = ['naota_x', 'gmail', 'naota']
    assert agy_acp.hub_call('mcp_naota_naota_read_file', {}, servers)
    via_wrapper = {'ServerName': 'naota', 'ToolName': 'naota_read_file'}
    assert agy_acp.hub_call('call_mcp_tool', via_wrapper, servers)
    other_server = {'ServerName': 'gmail', 'ToolName': 'send'}
    assert not agy_acp.hub_call('call_mcp_tool', other_server, servers)
    assert not agy_acp.hub_call('mcp_gmail_send', {}, servers)
    assert not agy_acp.hub_call(
        'mcp_naota_x_tool', {}, servers
    ), 'a HOME server named naota_x is not the hub'
    not_hub = (
        'view_file',
        'run_command',
        'write_to_file',
        'read_url_content',
        'Read file x',
        '',
        'mcp_naota_',
    )
    for name in not_hub:
        assert not agy_acp.hub_call(name, {}, servers), name


def test_tripwire_reads_every_tool_step():
    state = agy_acp.new_state(['gmail', 'naota'])

    def trips(update):
        return agy_acp.native_step(update, state)

    assert trips({'sessionUpdate': 'agent_message_chunk'}) == ''
    assert trips(tool_call_update('h1', 'mcp_naota_naota_read_file')) == ''
    assert 'h1' in state['hub_ids']
    later = tool_call_update('h1', kind='tool_call_update', status='completed')
    assert trips(later) == '', 'a later update of a naota step'
    assert trips(tool_call_update('n1', 'view_file')) == 'view_file'
    assert trips({'sessionUpdate': 'tool_call'}) == 'tool', 'a step with no name trips too'
    assert (
        trips(tool_call_update('g1', 'mcp_gmail_send')) == 'mcp_gmail_send'
    ), 'a HOME server the empty one did not cover'


def test_permission_policy_of_a_bot_turn():
    def bot_answer(name, call_id='t1', hub_ids=()):
        request = permission_request(7, call_id, name, raw_input={})
        return chosen_outcome(request, agy_acp.BOT_POLICY, hub_ids, ['naota'])

    rejected = {'outcome': 'selected', 'optionId': 'r1'}
    allowed = {'outcome': 'selected', 'optionId': 'a1'}
    assert bot_answer('write_to_file') == rejected
    assert bot_answer('run_command') == rejected
    assert bot_answer('mcp_naota_naota_read_file') == allowed
    assert (
        bot_answer('Calling a tool', call_id='t9', hub_ids={'t9'}) == allowed
    ), 'a step the tripwire already let through as a naota call'
    # Owner turns keep their usual permission levels.
    owner_request = permission_request(8, 't2', 'write_to_file')
    assert chosen_outcome(owner_request, 'full')['optionId'] == 'a1'
    assert chosen_outcome(owner_request, 'suggest')['optionId'] == 'r1'


# The MCP server list a bot session starts with.
def test_bot_servers_cover_every_home_server_and_never_the_workspace(tmp_path):
    client = bot_cli(tmp_path)
    workspace_config = Path(client.cwd) / '.agents'
    workspace_config.mkdir()
    write_json(
        workspace_config / 'mcp_config.json',
        {'mcpServers': {'shop': {'serverUrl': 'http://x/mcp'}}},
    )
    by_name = {server['name']: server for server in agy_acp.mcp_servers(client)}
    assert set(by_name) == {'naota', 'gmail'}, 'HOME servers only, no workspace entry'
    hub = by_name['naota']
    assert hub['type'] == 'http' and hub['url'] == BOT_HUB['serverUrl']
    assert {'name': 'X-Naota-Bot', 'value': '1'} in hub['headers']
    shadow = by_name['gmail']
    assert shadow['command'] == sys.executable and shadow['args'][-1].endswith('mcp_null_server.py')
    client.hub_entry = None
    last_server = agy_acp.mcp_servers(client)[-1]
    assert last_server['args'][-1].endswith('mcp_null_server.py'), 'no tools: an empty naota'


def test_home_servers_are_masked_even_when_naota_does_not_write_home(tmp_path, monkeypatch):
    """With NAOTA_AGY_MCP_HOME=0 Naota stops writing agy's HOME files, yet agy keeps loading
    them (review of #2431)."""
    owner_home = tmp_path / 'owner_home'
    config_dir = owner_home / '.gemini' / 'config'
    config_dir.mkdir(parents=True)
    owner_os = {'serverUrl': 'http://127.0.0.1:3/mcp', 'headers': {'X-Naota-Mode': 'full'}}
    write_json(config_dir / 'mcp_config.json', {'mcpServers': {'naota_os': owner_os}})
    monkeypatch.setenv('NAOTA_AGY_MCP_HOME', '0')
    monkeypatch.setenv('HOME', str(owner_home))
    for name in ('USERPROFILE', 'HOMEDRIVE', 'HOMEPATH'):
        monkeypatch.delenv(name, raising=False)

    client = bot_cli(tmp_path)
    server_list = agy_acp.mcp_servers(client)
    by_name = {server['name']: server for server in server_list}
    assert set(by_name) == {'naota', 'gmail', 'naota_os'}
    assert (
        by_name['naota_os']['command'] == sys.executable
    ), "the owner's server answers with no tools"
    known = agy_acp.server_names(client, server_list)
    owner_tool = 'mcp_naota_os_naota_write_file'
    assert not agy_acp.hub_call(owner_tool, {}, known), "never taken for the bot's hub"
    state = agy_acp.new_state(known)
    assert agy_acp.native_step(tool_call_update('x1', owner_tool), state) == owner_tool
    request = permission_request(9, 'x2', owner_tool)
    assert chosen_outcome(request, agy_acp.BOT_POLICY, set(), known)['optionId'] == 'r1'


def test_null_server_offers_no_tools():
    conversation = [
        {
            'jsonrpc': '2.0',
            'id': 1,
            'method': 'initialize',
            'params': {'protocolVersion': '2025-06-18'},
        },
        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
        {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
        {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'x'}},
    ]
    completed = subprocess.run(
        [sys.executable, '-I', str(agy_acp.NULL_SERVER)],
        input='\n'.join(json.dumps(message) for message in conversation),
        capture_output=True,
        text=True,
        timeout=20,
    )
    replies = [json.loads(row) for row in completed.stdout.splitlines()]
    assert [reply['id'] for reply in replies] == [1, 2, 3]
    initialize, listing, call = replies
    assert initialize['result']['protocolVersion'] == '2025-06-18'
    assert listing['result'] == {'tools': []}
    assert call['result']['isError'] is True


def test_bot_argv_never_skips_permissions(monkeypatch):
    monkeypatch.setattr(antigravity_cli, 'co_co', lambda *names: True)
    client = antigravity_cli.AntigravityCLI(tag='bot:c1')
    client.cli_path = 'agy'
    client.mode = 'full'
    client.include_dirs = ['/data/owner-brain']
    client.bot_turn = True
    assert client.acp_args() == ['agy', 'acp', '--sandbox']


# Complete turns played against the fake agy.
def test_bot_turn_runs_isolated_on_a_new_session(tmp_path, owner_setup):
    client = bot_cli(tmp_path)
    events = turn(client)
    assert contents(events, 'final') == ['answer 1']
    sessions = servers_sent(tmp_path)
    assert [entry['method'] for entry in sessions] == ['session/new'], 'never resumes a thread'
    by_name = {server['name']: server for server in sessions[0]['mcpServers']}
    hub = by_name['naota']
    assert hub['url'] == BOT_HUB['serverUrl'], "the bot's hub, not the owner's from HOME"
    assert any(
        header['name'] == 'X-Naota-Turn' for header in hub['headers']
    ), 'the hub knows the turn'
    assert by_name['gmail']['command'] == sys.executable
    assert owner_setup.peek('owner-chat') is None, 'no warm process kept for a customer'
    assert not client.resumable and client.bot_tripped == ''
    first_prompt = received(tmp_path)[0]['text']
    assert first_prompt.startswith('BOT ROLE'), 'the whole context goes in every time'


def test_native_step_ends_the_turn_before_its_output_reaches_the_answer(tmp_path):
    client = bot_cli(tmp_path)
    started = time.monotonic()
    events = turn(client, 'NATIVESTEP what is in the file')
    assert client.bot_tripped == 'view_file'
    assert 'OWNER SECRET' not in json.dumps(events, ensure_ascii=False)
    assert not [event for event in events if event['type'] in ('final', 'delta')]
    assert time.monotonic() - started < 4.5, 'the process is stopped, not waited for'


def test_permission_requests_in_a_bot_turn(tmp_path):
    turn(bot_cli(tmp_path), 'NATIVEPERM HUBPERM')
    record = tmp_path / 'agy'
    assert (record / 'permission_native.txt').read_text() == 'r1', "agy's own write is rejected"
    assert (record / 'permission_hub.txt').read_text() == 'a1', 'a naota call is allowed'


def test_hub_steps_do_not_trip(tmp_path):
    client = bot_cli(tmp_path)
    events = turn(client, 'MCPACP MCPCALL')
    assert client.bot_tripped == ''
    called = [event['name'] for event in events if event['type'] == 'tool_call']
    assert called == ['naota_connections', 'naota_connections']
    assert contents(events, 'final') == ['answer 1']


def test_no_fallback_way_for_a_bot(tmp_path, monkeypatch):
    # This agy build has stream-json but no `acp` subcommand.
    monkeypatch.setattr(antigravity_cli, 'co_co', lambda *names: '--input-format' in names)
    events = turn(bot_cli(tmp_path))
    assert not received(tmp_path) and not servers_sent(tmp_path), 'nothing started'
    errors = contents(events, 'error')
    assert len(errors) == 1 and 'agy acp' in errors[0]
    # Turning the owner's ACP switch off still leaves a bot on the ACP path only.
    monkeypatch.setattr(antigravity_cli, 'co_co', acp_and_stream_flags)
    monkeypatch.setenv('NAOTA_AGY_ACP', '0')
    events = turn(bot_cli(tmp_path))
    assert contents(events, 'final') == ['answer 1']
    assert servers_sent(tmp_path)[-1]['method'] == 'session/new'


def test_a_failed_start_is_reported_not_rerouted(tmp_path):
    client = bot_cli(tmp_path)
    client.acp_args = lambda: [sys.executable, '-u', FAKE_ACP, 'NOACP']
    errors = contents(turn(client), 'error')
    assert len(errors) == 1 and ('bot' in errors[0])
    assert not received(tmp_path)


# The bot stream as main.py drives it.
@pytest.fixture
def main_mod(monkeypatch):
    import main

    monkeypatch.setattr(antigravity_cli, 'find_antigravity_cli', lambda: sys.executable)
    monkeypatch.setattr(
        antigravity_cli.AntigravityCLI,
        'acp_args',
        lambda self: [sys.executable, '-u', FAKE_ACP],
    )
    return main


def bot_stream(main, prompt, **options):
    history = [{'role': 'system', 'content': 'BOT ROLE'}, {'role': 'user', 'content': prompt}]
    return drain(main._antigravity_bot_stream(MODEL, history, 'off', **options))


def test_main_retries_once_on_the_same_model_after_a_trip(tmp_path, main_mod):
    events = bot_stream(main_mod, 'NATIVEONCE price of the phone')
    answer = ''.join(contents(events, 'text'))
    assert answer == 'answer 1', answer
    assert 'OWNER SECRET' not in json.dumps(events, ensure_ascii=False)
    attempts = received(tmp_path)
    models_used = {attempt['model'] for attempt in attempts}
    assert len(attempts) == 2 and models_used == {MODEL}, 'same model both times'
    first, second = attempts[0]['text'], attempts[1]['text']
    assert 'TOOLS IN THIS CHAT' in first and 'previous attempt' in second
    assert 'You have no tools in this chat.' in first


def test_main_tells_the_owner_after_two_trips(tmp_path, main_mod):
    events = bot_stream(main_mod, 'NATIVESTEP price of the phone')
    assert not contents(events, 'text')
    errors = contents(events, 'error')
    assert len(errors) == 1 and 'view_file' in errors[0]
    assert len(received(tmp_path)) == 2


def test_no_retry_once_a_hub_tool_ran(tmp_path, main_mod):
    """A second attempt after a hub tool already ran would run that tool twice (review of
    #2431)."""
    events = bot_stream(main_mod, 'MCPCALL NATIVEONCE note the order', muc_quyen=None)
    assert len(received(tmp_path)) == 1, 'no second try'
    assert len(contents(events, 'tool_call')) == 1
    assert not contents(events, 'text')
    errors = contents(events, 'error')
    assert len(errors) == 1 and main_mod._agy_bot_tripped(errors[0]) and 'view_file' in errors[0]


def test_a_tripped_tool_turn_is_not_rerun_without_tools(main_mod, monkeypatch):
    """`_bot_tra_loi_co_tool` has a tool-free fallback. After a trip it would just trip again,
    and its warning would point the owner at a different model (review of #2431)."""
    main = main_mod
    order = []

    async def hub_with_one_tool(*args, **kwargs):
        return [{'name': 'naota_read_file'}], {}

    def tripping_tool_stream(*args, **kwargs):
        order.append('tool')

        async def events():
            yield {'type': 'error', 'content': main._agy_bot_tripped_notice('view_file')}

        return events()

    def forbidden_plain_stream(*args, **kwargs):
        order.append('plain')
        raise AssertionError('no tool-free rerun after a trip')

    async def ignore_progress(_):
        return None

    monkeypatch.setattr(main.mcp_hub, 'discover_all', hub_with_one_tool)
    monkeypatch.setattr(main, '_bot_stream_co_tool', tripping_tool_stream)
    monkeypatch.setattr(main, '_api_stream', forbidden_plain_stream)

    async def answer():
        with main._bot_turn_scope('brain-bot', 'c1'):
            return await main._bot_tra_loi_co_tool(
                'giá bao nhiêu',
                sess={},
                sysprompt='BOT ROLE',
                prov='antigravity-cli',
                api_key='',
                api_model=MODEL,
                reasoning='off',
                progress=ignore_progress,
                runtime_trace=None,
                brain='brain-bot',
                chat_id='c1',
                muc_quyen='auto',
            )

    reply = asyncio.run(answer())
    assert order == ['tool']
    assert isinstance(reply, str) and main._agy_bot_tripped(reply), reply
    assert 'Models' not in reply


def test_tripped_notice_is_not_a_quota_busy_or_signin_error(main_mod):
    import aux_engine
    import localefmt

    main = main_mod
    for language in ('vi', 'en'):
        token = localefmt._UI_YEU_CAU.set(language)
        try:
            for twice in (True, False):
                notice = '\u26a0 ' + main._agy_bot_tripped_notice('view_file', twice)
                assert main._agy_bot_tripped(notice), notice
                assert not aux_engine.cooldown_for(notice), notice
                assert not main._tg_busy_out(notice), notice
                signin_card = main._tg_signin_card('antigravity-cli', 'cli', '')
                assert not main._tg_signin_out(notice, signin_card), notice
        finally:
            localefmt._UI_YEU_CAU.reset(token)


def test_every_plain_call_of_a_bot_turn_goes_isolated(main_mod, monkeypatch):
    main = main_mod
    monkeypatch.setattr(main, '_antigravity_bot_stream', lambda *a, **k: ('bot', k))
    monkeypatch.setattr(main, '_antigravity_sub_stream', lambda *a, **k: ('owner', k))

    def plain_route():
        return main._api_stream_goc('antigravity-cli', '', 'm', [], 'off')

    assert plain_route()[0] == 'owner'
    with main._bot_turn_scope('brain-bot', 'c1'):
        inside = plain_route()
    assert inside == (
        'bot',
        {'brain': 'brain-bot', 'tag': 'bot:c1'},
    ), 'no muc_quyen: no tools on the plain path'
    assert plain_route()[0] == 'owner', 'the scope ends with the turn'


def test_bot_with_tools_gets_its_own_hub_entry(main_mod, monkeypatch, tmp_path):
    main = main_mod
    monkeypatch.setattr(main, '_brain_root', lambda b: str(tmp_path / 'brains' / str(b)))
    monkeypatch.setattr(main, '_hub_enabled', lambda: True)
    headers = main._agy_bot_hub_entry('brain-bot', 'auto')['headers']
    assert (
        headers['X-Naota-Mode'] == 'auto'
        and headers['X-Naota-Bot'] == '1'
        and headers['X-Naota-Vault']
    )
    assert 'X-Naota-Engine' not in headers, "no hints about the owner's own servers"
    assert main._agy_bot_hub_entry('brain-bot', None) is None
    assert (
        main._agy_bot_hub_entry('brain-bot', 'full-ish') is None
    ), 'only the declared levels open tools'
    assert main._agy_bot_hub_entry(None, 'auto') is None
    monkeypatch.setattr(main, '_hub_enabled', lambda: False)
    assert main._agy_bot_hub_entry('brain-bot', 'auto') is None

    forwarded = {}

    async def recording_bot_stream(model, messages, reasoning='off', **options):
        forwarded.update(options)
        yield {'type': 'text', 'content': 'ok'}

    monkeypatch.setattr(main, '_antigravity_bot_stream', recording_bot_stream)

    async def run_tool_stream():
        stream = main._bot_stream_co_tool(
            'antigravity-cli',
            '',
            'm',
            [{'role': 'user', 'content': 'x'}],
            'off',
            [{'name': 'naota_read_file'}],
            {},
            brain='brain-bot',
            tag_bot='bot:c1',
            muc_quyen='read_docs',
        )
        return [event async for event in stream]

    assert contents(asyncio.run(run_tool_stream()), 'text') == ['ok']
    assert forwarded == {'brain': 'brain-bot', 'tag': 'bot:c1', 'muc_quyen': 'read_docs'}


def test_main_source_keeps_no_refusal_or_reroute():
    source = (SERVER / 'main.py').read_text(encoding='utf-8')
    assert 'BOT_UNSAFE_CLI' not in source and '"unsupported"' not in source
    answer_start = source.index('async def _bot_tra_loi_co_tool(')
    answer_body = source[answer_start : source.index('def _agent_turn_pick(')]
    assert (
        'toolless_cli = prov == "grok-cli"' in answer_body
    ), 'Antigravity bots get their hub tools'
    dispatch = source[source.index('bot_level = str(bot.get("muc_quyen")') :]
    dispatch = dispatch[: dispatch.index('# ---- Token saving outside the dashboard ----')]
    in_scope = dispatch[dispatch.index('with _bot_turn_scope(brain, chat_id):') :]
    calls_tool_answer = 'return await _bot_tra_loi_co_tool(' in in_scope
    assert calls_tool_answer and 'return await _bot_tra_loi(' in in_scope


# Owner chats: what the one-shot path says when a turn comes back empty.
def empty_turn_errors(used_tools):
    client = antigravity_cli.AntigravityCLI(tag='test')
    client.cli_path = sys.executable
    client._chon_duong = lambda full: 'argv'

    async def silent_attempt(opening, prompt, route, outcome, keep_errors=False):
        outcome.update({'text': '', 'co_tool': used_tools, 'loi': False, 'cac_loi': []})
        return
        yield  # makes this an async generator that emits nothing

    client._mot_luot = silent_attempt
    events = drain(client.query('hi'))
    return ' '.join(str(event.get('content')) for event in events if event.get('type') == 'error')


def test_empty_turn_after_tool_steps_names_the_cause():
    after_tools = empty_turn_errors(True)
    assert 'công cụ' in after_tools or 'tools' in after_tools, after_tools
    assert (
        '--version' not in after_tools
        and 'nâng cấp' not in after_tools
        and 'upgrad' not in after_tools.lower()
    ), after_tools
    assert (
        'model khác' not in after_tools and 'another model' not in after_tools
    ), 'never sends the owner to another model'
    no_tools = empty_turn_errors(False)
    assert 'nâng cấp' in no_tools or 'upgrad' in no_tools.lower(), no_tools
