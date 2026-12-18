"""A restricted workflow step picks ChatGPT, but does not inherit the full hub or native powers."""

from _paths import ROOT, SERVER  # noqa: F401
import asyncio
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock
from unittest.mock import patch

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-workflow-codex-')
import main
import mcp_hub
import workflow_codex
from starlette.requests import Request

STATE_ROOT = os.environ['NAOTA_STATE_DIR']
CHATGPT_MODEL = 'gpt-6-astra'
ALLOWLIST_HEADER = 'mcp_servers.naota.http_headers.X-Naota-Tool-Allowlist='

# Settings every restricted Codex step must carry, whatever its mode: no shell, apps, plugins,
# computer use or sub-agents, the user's own MCP servers switched off, and Naota's hub mandatory.
LOCKED_DOWN_CONFIG = [
    'features.shell_tool=false',
    'features.apps=false',
    'features.plugins=false',
    'features.computer_use=false',
    'features.multi_agent=false',
    'mcp_servers.node_repl.enabled=false',
    'mcp_servers.naota.required=true',
]
READ_TOOLS = {'naota_read_file', 'naota_list_dir', 'naota_search_files', 'audio_review'}
WRITE_TOOLS = {'naota_write_file', 'naota_edit_file'}


def apply_hub(cli, root):
    cli.profile = 'test'
    cli.hub_turn = True
    cli.vault_root = root


def allowlisted_tools(cli):
    header = next(item for item in cli.extra_config if item.startswith(ALLOWLIST_HEADER))
    # The header value is JSON quoted as a JSON string, so it decodes twice.
    return set(json.loads(json.loads(header.split('=', 1)[1])))


def tool_call(request_id, tool_name):
    return {
        'id': request_id,
        'method': 'tools/call',
        'params': {'name': tool_name, 'arguments': {}},
    }


def check_codex_factory():
    with (
        patch.object(main, '_brain_root', return_value=Path(STATE_ROOT)),
        patch.object(main, '_apply_codex_hub', side_effect=apply_hub),
        patch.object(main, '_codex_user_mcp_servers', return_value=['node_repl']),
        patch.object(main, '_codex_safe_model', side_effect=lambda model: model),
        patch.object(main.openai_oauth, 'write_codex_auth'),
        patch.object(main, 'claude_engine', side_effect=AssertionError('Claude fallback')),
        patch.object(workflow_codex, 'codex_sandbox_cho_mode', return_value='read-only'),
        patch.object(workflow_codex.CodexCLI, 'is_available', return_value=True),
    ):
        main.codex_models.efforts_for = lambda model: ['high']
        for mode in ['suggest', 'auto']:
            allowed = main.READONLY_TOOLS if mode == 'suggest' else main.SAFE_FILE_TOOLS
            factory, *_ = main._workflow_agent_helpers('brain', allowed, mode)
            cli = factory(
                'test',
                CHATGPT_MODEL,
                'openai-oauth',
                extra_tools=['audio_review'],
                reasoning='high',
            )
            assert 'model_reasoning_effort=high' in cli.extra_config
            assert cli.sandbox == 'read-only'
            assert f'{mcp_hub.CODEX_MODE_KEY}="{mode}"' in cli.extra_config
            for setting in LOCKED_DOWN_CONFIG:
                assert setting in cli.extra_config
            expected_tools = READ_TOOLS | WRITE_TOOLS if mode == 'auto' else READ_TOOLS
            assert allowlisted_tools(cli) == expected_tools
            assert cli.model == CHATGPT_MODEL
            print('PASS factory ChatGPT', mode, 'scoped hub and native restrictions')


class FakeClaude:
    def __init__(self, **kw):
        self.kw = kw
        self.extra_config = []


def check_fallback_to_gated_claude():
    # If the restricted Codex setup cannot be assembled (no Codex CLI, no hub profile...), the step
    # goes down the gated Claude Code path every such step used before, rather than breaking a
    # workflow that works today.
    engines_built = []

    def build_fake_claude(**kw):
        engines_built.append(FakeClaude(**kw))
        return engines_built[-1]

    with (
        patch.object(main, '_brain_root', return_value=Path(STATE_ROOT)),
        patch.object(main, '_apply_codex_hub', side_effect=apply_hub),
        patch.object(main, '_codex_user_mcp_servers', return_value=[]),
        patch.object(
            main.openai_oauth, 'write_codex_auth', side_effect=AssertionError('Codex auth written')
        ),
        patch.object(main, 'claude_engine', side_effect=build_fake_claude),
        patch.object(workflow_codex.CodexCLI, 'is_available', return_value=False),
    ):
        factory, *_ = main._workflow_agent_helpers('brain', main.READONLY_TOOLS, 'suggest')
        engine = factory('test', CHATGPT_MODEL, 'openai-oauth')
        assert engines_built and engine is not None, 'the gated Claude Code engine was not built'
        claude = engines_built[-1]
        assert list(claude.kw['allowed_tools']) == list(main.READONLY_TOOLS), claude.kw
        assert claude.kw['tag'] == 'workflow'
        assert {'Bash', 'WebFetch', 'WebSearch', 'Task'} <= set(claude.disallowed_tools)
        assert claude.model != CHATGPT_MODEL, 'a ChatGPT model name must not reach Claude Code'
        print('PASS a restricted ChatGPT step without Codex runs on the gated Claude Code path')


def check_static_guards():
    main_source = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    assert (
        'return _step_engine(codex, "openai-oauth")' in main_source
    ), 'the restricted ChatGPT step lost its account rotation'

    # Native powers the hub cannot scope must be refused, not quietly widened.
    for native in [['Bash'], ['Task']]:
        try:
            workflow_codex.hub_allowlist(native)
        except ValueError:
            pass
        else:
            raise AssertionError('Unsupported native permission was widened')

    # A server name with dots would smuggle extra keys into the CLI config.
    with patch.object(workflow_codex, 'codex_sandbox_cho_mode', return_value='read-only'):
        try:
            workflow_codex.build(
                cwd='.',
                model=None,
                instructions='',
                allowed=[],
                mode='suggest',
                apply_hub=apply_hub,
                extra_servers=['server.with.dots'],
            )
        except ValueError:
            pass
        else:
            raise AssertionError('Unsafe CLI configuration key was accepted')


async def check_hub_scoping():
    invoked = []

    async def fake_read(args):
        invoked.append('read')
        return 'read-ok'

    async def fake_write(args):
        invoked.append('write')
        return 'write-ok'

    tool_names = ['naota_read_file', 'naota_write_file']
    specs = [{'fn': name, 'description': name, 'schema': {}} for name in tool_names]
    routes = {'naota_read_file': {'call': fake_read}, 'naota_write_file': {'call': fake_write}}

    async def no_external_mcp(*args, **kwargs):
        return [], {}

    def discover(allowlist):
        return mcp_hub.discover_all(
            'auto', STATE_ROOT, include_plugins=False, tool_allowlist=allowlist
        )

    def call(request_id, tool_name):
        return mcp_hub._handle_one(
            tool_call(request_id, tool_name),
            'auto',
            include_plugins=False,
            vault_root=STATE_ROOT,
            tool_allowlist=['naota_read_file'],
        )

    with (
        patch.object(mcp_hub.mcp_store, 'resolved', return_value=[]),
        patch.object(mcp_hub.mcp_client, 'discover_resolved', side_effect=no_external_mcp),
        patch.object(mcp_hub, '_builtin_tools', return_value=(specs, routes)),
        patch.object(main.plugins_host, 'has_tool_hooks', return_value=False),
    ):
        mcp_hub._cache.clear()
        read_tools, read_routes = await discover(['naota_read_file'])
        _, write_routes = await discover(['naota_write_file'])
        # Two scopes must not share a cache entry.
        assert {tool['fn'] for tool in read_tools} == {'naota_read_file'}
        assert set(read_routes) == {'naota_read_file'} and set(write_routes) == {'naota_write_file'}
        # An empty allowlist means nothing at all, not everything.
        no_tools, no_routes = await discover([])
        assert no_tools == [] and no_routes == {}
        forged = await call(1, 'naota_write_file')
        assert forged['result']['isError'] and not invoked
        allowed = await call(2, 'naota_read_file')
        assert not allowed['result']['isError'] and invoked == ['read']
        print('PASS hub denies forged calls, isolates scope caches and treats [] as deny-all')


INVALID_ALLOWLIST_HEADERS = [
    'null',
    '{}',
    '"read"',
    '["bad name"]',
    '[2]',
    '[' + ','.join(['"a"'] * 257) + ']',
]


async def check_http_scope():
    async def receive():
        return {'type': 'http.request', 'body': b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'}

    def hub_request(allowlist_header):
        scope = {
            'type': 'http',
            'method': 'POST',
            'path': '/hub/mcp',
            'headers': [
                (b'authorization', b'Bearer TEST'),
                (b'x-naota-tool-allowlist', allowlist_header.encode()),
            ],
        }
        return Request(scope, receive)

    with patch.object(mcp_hub, 'hub_token', return_value='TEST'):
        for header in INVALID_ALLOWLIST_HEADERS:
            assert (await mcp_hub.handle_http(hub_request(header))).status_code == 400
        with patch.object(mcp_hub, 'tra_loi_jsonrpc', new=AsyncMock(return_value='OK')) as dispatch:
            assert await mcp_hub.handle_http(hub_request('[]')) == 'OK'
            assert dispatch.call_args.kwargs['tool_allowlist'] == []
        # Even a wildcard scope may not reach the chat bridge through naota_run_tool.
        bridge_escape = AsyncMock(side_effect=AssertionError('bridge escape'))
        with patch('chat_bridge.goi_tool', new=bridge_escape):
            denied = await mcp_hub._handle_one(
                tool_call(1, 'naota_run_tool'), 'auto', gate={}, tool_allowlist=['*']
            )
            assert denied['result']['isError']
        doc_specs = [{'fn': 'read_doc', 'description': 'read', 'schema': {}}]
        with patch.object(
            mcp_hub.chatbot_doc_tools, 'build', return_value=(doc_specs, {'read_doc': {}})
        ):
            doc_mode = mcp_hub.chatbot_doc_tools.MODE
            assert await mcp_hub.discover_all(doc_mode, tool_allowlist=[]) == ([], {})
    print(
        'PASS invalid HTTP scopes, empty transport scope, dispatcher denial and document-mode scope'
    )


check_codex_factory()
check_fallback_to_gated_claude()
check_static_guards()
asyncio.run(check_hub_scoping())
asyncio.run(check_http_scope())
print('ALL PASS')
