"""A workflow step with limited rights may run on ChatGPT, yet never gets the whole hub or native tools."""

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

BRAIN_DIR = os.environ['NAOTA_STATE_DIR']
GPT_MODEL = 'gpt-6-astra'
SCOPE_HEADER_PREFIX = 'mcp_servers.naota.http_headers.X-Naota-Tool-Allowlist='

# Present on every limited Codex step in any mode: shell, apps, plugins, computer use and
# sub-agents are off, the user's own MCP servers are disabled, and Naota's hub is required.
REQUIRED_LOCKS = (
    'features.shell_tool=false',
    'features.apps=false',
    'features.plugins=false',
    'features.computer_use=false',
    'features.multi_agent=false',
    'mcp_servers.node_repl.enabled=false',
    'mcp_servers.naota.required=true',
)
READING_TOOLS = {'naota_read_file', 'naota_list_dir', 'naota_search_files', 'audio_review'}
WRITING_TOOLS = {'naota_write_file', 'naota_edit_file'}


def attach_test_hub(cli, root):
    cli.profile = 'test'
    cli.hub_turn = True
    cli.vault_root = root


def scoped_tool_names(cli):
    header = next(line for line in cli.extra_config if line.startswith(SCOPE_HEADER_PREFIX))
    # The value is a JSON list wrapped once more as a JSON string, hence two decodes.
    return set(json.loads(json.loads(header.split('=', 1)[1])))


def jsonrpc_tool_call(request_id, name):
    return {'id': request_id, 'method': 'tools/call', 'params': {'name': name, 'arguments': {}}}


def must_raise_value_error(action, complaint):
    try:
        action()
    except ValueError:
        return
    raise AssertionError(complaint)


def check_codex_factory():
    with (
        patch.object(main, '_brain_root', return_value=Path(BRAIN_DIR)),
        patch.object(main, '_apply_codex_hub', side_effect=attach_test_hub),
        patch.object(main, '_codex_user_mcp_servers', return_value=['node_repl']),
        patch.object(main, '_codex_safe_model', side_effect=lambda model: model),
        patch.object(main.openai_oauth, 'write_codex_auth'),
        patch.object(main, 'claude_engine', side_effect=AssertionError('Claude fallback')),
        patch.object(workflow_codex, 'codex_sandbox_cho_mode', return_value='read-only'),
        patch.object(workflow_codex.CodexCLI, 'is_available', return_value=True),
    ):
        main.codex_models.efforts_for = lambda model: ['high']
        for mode, granted in (('suggest', main.READONLY_TOOLS), ('auto', main.SAFE_FILE_TOOLS)):
            make_engine, *_ = main._workflow_agent_helpers('brain', granted, mode)
            cli = make_engine(
                'test', GPT_MODEL, 'openai-oauth', extra_tools=['audio_review'], reasoning='high'
            )
            config = cli.extra_config
            assert 'model_reasoning_effort=high' in config
            assert cli.sandbox == 'read-only'
            assert f'{mcp_hub.CODEX_MODE_KEY}="{mode}"' in config
            for lock in REQUIRED_LOCKS:
                assert lock in config
            wanted = READING_TOOLS | WRITING_TOOLS if mode == 'auto' else READING_TOOLS
            assert scoped_tool_names(cli) == wanted
            assert cli.model == GPT_MODEL
            print('PASS factory ChatGPT', mode, 'scoped hub and native restrictions')


class StubClaudeEngine:
    def __init__(self, **options):
        self.kw = options
        self.extra_config = []


def check_fallback_to_gated_claude():
    # When the limited Codex setup cannot be put together (Codex CLI missing, no hub profile...),
    # the step falls back to the gated Claude Code route these steps always used, so a workflow
    # that works today keeps working.
    built = []

    def make_stub(**options):
        built.append(StubClaudeEngine(**options))
        return built[-1]

    with (
        patch.object(main, '_brain_root', return_value=Path(BRAIN_DIR)),
        patch.object(main, '_apply_codex_hub', side_effect=attach_test_hub),
        patch.object(main, '_codex_user_mcp_servers', return_value=[]),
        patch.object(
            main.openai_oauth, 'write_codex_auth', side_effect=AssertionError('Codex auth written')
        ),
        patch.object(main, 'claude_engine', side_effect=make_stub),
        patch.object(workflow_codex.CodexCLI, 'is_available', return_value=False),
    ):
        make_engine, *_ = main._workflow_agent_helpers('brain', main.READONLY_TOOLS, 'suggest')
        result = make_engine('test', GPT_MODEL, 'openai-oauth')
    assert built and result is not None, 'the gated Claude Code engine was not built'
    stub = built[-1]
    assert list(stub.kw['allowed_tools']) == list(main.READONLY_TOOLS), stub.kw
    assert stub.kw['tag'] == 'workflow'
    assert {'Bash', 'WebFetch', 'WebSearch', 'Task'} <= set(stub.disallowed_tools)
    assert stub.model != GPT_MODEL, 'a ChatGPT model name must not reach Claude Code'
    print('PASS a restricted ChatGPT step without Codex runs on the gated Claude Code path')


def check_static_guards():
    server_main = (Path(SERVER) / 'main.py').read_text(encoding='utf-8')
    assert (
        'return _step_engine(codex, "openai-oauth")' in server_main
    ), 'the restricted ChatGPT step lost its account rotation'

    # Native rights the hub has no way to scope are rejected outright, never silently widened.
    for native_tools in (['Bash'], ['Task']):
        must_raise_value_error(
            lambda: workflow_codex.hub_allowlist(native_tools),
            'Unsupported native permission was widened',
        )

    # Dots in a server name would inject extra keys into the CLI config.
    with patch.object(workflow_codex, 'codex_sandbox_cho_mode', return_value='read-only'):
        must_raise_value_error(
            lambda: workflow_codex.build(
                cwd='.',
                model=None,
                instructions='',
                allowed=[],
                mode='suggest',
                apply_hub=attach_test_hub,
                extra_servers=['server.with.dots'],
            ),
            'Unsafe CLI configuration key was accepted',
        )


async def check_hub_scoping():
    calls_made = []

    def recording_tool(label):
        async def run(args):
            calls_made.append(label)
            return f'{label}-ok'

        return run

    names = ('naota_read_file', 'naota_write_file')
    specs = [{'fn': name, 'description': name, 'schema': {}} for name in names]
    routes = {
        'naota_read_file': {'call': recording_tool('read')},
        'naota_write_file': {'call': recording_tool('write')},
    }

    async def nothing_external(*args, **kwargs):
        return [], {}

    def discover(scope):
        return mcp_hub.discover_all('auto', BRAIN_DIR, include_plugins=False, tool_allowlist=scope)

    def send(request_id, name):
        return mcp_hub._handle_one(
            jsonrpc_tool_call(request_id, name),
            'auto',
            include_plugins=False,
            vault_root=BRAIN_DIR,
            tool_allowlist=['naota_read_file'],
        )

    with (
        patch.object(mcp_hub.mcp_store, 'resolved', return_value=[]),
        patch.object(mcp_hub.mcp_client, 'discover_resolved', side_effect=nothing_external),
        patch.object(mcp_hub, '_builtin_tools', return_value=(specs, routes)),
        patch.object(main.plugins_host, 'has_tool_hooks', return_value=False),
    ):
        mcp_hub._cache.clear()
        read_specs, read_routes = await discover(['naota_read_file'])
        _, write_routes = await discover(['naota_write_file'])
        # Each scope gets its own cache entry.
        assert {spec['fn'] for spec in read_specs} == {'naota_read_file'}
        assert set(read_routes) == {'naota_read_file'} and set(write_routes) == {'naota_write_file'}
        # [] grants no tools at all, it is not "no limit".
        empty_specs, empty_routes = await discover([])
        assert empty_specs == [] and empty_routes == {}
        out_of_scope = await send(1, 'naota_write_file')
        assert out_of_scope['result']['isError'] and not calls_made
        in_scope = await send(2, 'naota_read_file')
        assert not in_scope['result']['isError'] and calls_made == ['read']
    print('PASS hub denies forged calls, isolates scope caches and treats [] as deny-all')


BAD_SCOPE_HEADERS = (
    'null',
    '{}',
    '"read"',
    '["bad name"]',
    '[2]',
    '[' + ','.join(['"a"'] * 257) + ']',
)


async def check_http_scope():
    async def body():
        return {'type': 'http.request', 'body': b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}'}

    def post_to_hub(scope_header):
        headers = [
            (b'authorization', b'Bearer TEST'),
            (b'x-naota-tool-allowlist', scope_header.encode()),
        ]
        return Request(
            {'type': 'http', 'method': 'POST', 'path': '/hub/mcp', 'headers': headers}, body
        )

    with patch.object(mcp_hub, 'hub_token', return_value='TEST'):
        for header in BAD_SCOPE_HEADERS:
            assert (await mcp_hub.handle_http(post_to_hub(header))).status_code == 400
        with patch.object(mcp_hub, 'tra_loi_jsonrpc', new=AsyncMock(return_value='OK')) as answer:
            assert await mcp_hub.handle_http(post_to_hub('[]')) == 'OK'
            assert answer.call_args.kwargs['tool_allowlist'] == []
        # A '*' scope still cannot get to the chat bridge by way of naota_run_tool.
        with patch(
            'chat_bridge.goi_tool', new=AsyncMock(side_effect=AssertionError('bridge escape'))
        ):
            refused = await mcp_hub._handle_one(
                jsonrpc_tool_call(1, 'naota_run_tool'), 'auto', gate={}, tool_allowlist=['*']
            )
            assert refused['result']['isError']
        doc_tool = [{'fn': 'read_doc', 'description': 'read', 'schema': {}}]
        with patch.object(
            mcp_hub.chatbot_doc_tools, 'build', return_value=(doc_tool, {'read_doc': {}})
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
