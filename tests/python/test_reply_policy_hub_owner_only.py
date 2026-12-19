"""Only the owner can reach the reply-judge tools; a bot that talks to customers never sees them.
The plugin behind those tools is exercised end to end as well.

python tests/run.py reply_policy_hub_owner_only      (no network)
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-rp-hub-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import chatbot_reply_policy_store as st  # noqa: E402
import mcp_hub  # noqa: E402
import plugins_host  # noqa: E402

failed = []


def check(label, passed, detail=''):
    tail = f'  [{detail}]' if detail and not passed else ''
    print(f"{'ok  ' if passed else 'FAIL'} {label}{tail}")
    if not passed:
        failed.append(label)


def run(coro):
    return asyncio.run(coro)


def fn_names(tools):
    return {tool['fn'] for tool in tools}


VAULT = tempfile.mkdtemp(prefix='naota-rp-vault-')
OWNER_TOOLS = mcp_hub.OWNER_ONLY_TOOLS
check(
    'the two judge tools are on the owner-only list',
    {'naota_reply_policy', 'naota_reply_policy_tune'} <= OWNER_TOOLS,
)
# naota_team builds and removes teams and writes assistant files, so it is owner-only as well.
check('naota_team is on the owner-only list', 'naota_team' in OWNER_TOOLS)


def discover(**options):
    return run(mcp_hub.discover_all('full', vault_root=VAULT, **options))


# ---- discover_all ----------------------------------------------------------------------------
# A short tool list is shown whole; a long one hides behind naota_search_tools / naota_run_tool.
# Lazy mode is forced off first to test the plain list, and the lazy tier is covered after.
mcp_hub._lazy_on = lambda count, chars: False
owner_tools, owner_route = discover(force_refresh=True)
check(
    'the owner session gets both tools',
    OWNER_TOOLS <= fn_names(owner_tools) and OWNER_TOOLS <= set(owner_route),
    sorted(fn_names(owner_tools)),
)
bot_tools, bot_route = discover(force_refresh=True, for_bot=True)
check(
    'a bot session gets neither',
    not (OWNER_TOOLS & fn_names(bot_tools)) and not (OWNER_TOOLS & set(bot_route)),
)
check(
    'the bot keeps every other plugin tool',
    'naota_task' in fn_names(bot_tools)
    or 'naota_task' in bot_route
    or mcp_hub._LAZY_RUN in bot_route,
)
cached_tools, _ = discover()
check(
    'the cache does not mix the owner list with the bot list', OWNER_TOOLS <= fn_names(cached_tools)
)


def lazy_call(route, tool_name, args):
    return run(route[mcp_hub._LAZY_RUN]['call']({'name': tool_name, 'args': args}))


# In the lazy tier the bot's naota_run_tool must refuse them too.
_, lazy_bot_route = discover(force_refresh=True, for_bot=True, force_lazy=True)
lazy_reply = lazy_call(lazy_bot_route, 'naota_reply_policy', {'op': 'bots'})
check(
    'a bot going through lazy run cannot reach the judge',
    str(lazy_reply).startswith('ERROR'),
    lazy_reply,
)
_, lazy_owner_route = discover(force_refresh=True, force_lazy=True)
lazy_reply = lazy_call(lazy_owner_route, 'naota_reply_policy', {'op': 'bots'})
check('the owner going through lazy run can', not str(lazy_reply).startswith('ERROR'), lazy_reply)

# ---- Claude Code config written for a bot ----------------------------------------------------

mcp_hub._has_connections = lambda: True
owner_config = mcp_hub.claude_config_path('full', vault_root=VAULT)
bot_config = mcp_hub.claude_config_path('full', vault_root=VAULT, bot=True)


def hub_headers(config_path):
    document = json.loads(Path(config_path).read_text(encoding='utf-8'))
    return document['mcpServers']['naota']['headers']


owner_headers = hub_headers(owner_config)
bot_headers = hub_headers(bot_config)
check('the bot gets its own config file', owner_config != bot_config)
check(
    "X-Naota-Bot is set in the bot's config and absent from the owner's",
    bot_headers.get('X-Naota-Bot') == '1' and 'X-Naota-Bot' not in owner_headers,
)

# ---- the HTTP hub reads that header ----------------------------------------------------------


class Req:
    """Just enough of a Starlette request for mcp_hub.handle_http."""

    def __init__(self, headers, body):
        self.headers = {key.lower(): value for key, value in headers.items()}
        self._body = body

    async def json(self):
        return self._body


def hub_rpc(headers, message):
    signed = dict(headers, Authorization=f'Bearer {mcp_hub.hub_token()}')
    response = run(mcp_hub.handle_http(Req(signed, message)))
    return json.loads(response.body)['result']


def http_tools(headers):
    listing = hub_rpc(headers, {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
    return {tool['name'] for tool in listing['tools']}


def http_call(headers, tool_name, arguments):
    message = {
        'jsonrpc': '2.0',
        'id': 2,
        'method': 'tools/call',
        'params': {'name': tool_name, 'arguments': arguments},
    }
    return hub_rpc(headers, message)['content'][0]['text']


owner_http = {'X-Naota-Mode': 'full', 'X-Naota-Vault': VAULT}
bot_http = dict(owner_http, **{'X-Naota-Bot': '1'})
check('over HTTP the owner sees them listed', OWNER_TOOLS <= http_tools(owner_http))
check('over HTTP a bot does not', not (OWNER_TOOLS & http_tools(bot_http)))
check(
    'over HTTP a direct call from a bot is refused',
    'ERROR' in http_call(bot_http, 'naota_reply_policy', {'op': 'bots'}),
)

# ---- the plugin ------------------------------------------------------------------------------

plugin_dir = ROOT / 'system' / 'plugins' / 'naota-reply-policy'
spec = importlib.util.spec_from_file_location('naota_reply_policy_plugin', plugin_dir / 'plugin.py')
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)
ctx = plugins_host.PluginContext(
    'naota-reply-policy', 'bundled', ROOT / 'system/plugins/naota-reply-policy', VAULT
)
plugin.register(ctx)
registered = {tool['name']: tool for tool in ctx._tools}
check(
    'the read tool needs readonly, the tune tool needs safe',
    registered['naota_reply_policy']['min_mode'] == 'readonly'
    and registered['naota_reply_policy_tune']['min_mode'] == 'safe',
)
plugin._bots = lambda: [
    {'id': 'A', 'name': 'Naota An', 'channel': 'zalo'},
    {'id': 'B', 'name': 'Nhi Mai', 'channel': 'zalo'},
]


def read_tool(args):
    return run(registered['naota_reply_policy']['handler'](args, ctx))


def tune_tool(args):
    return run(registered['naota_reply_policy_tune']['handler'](args, ctx))


now = time.time()
tagged_owner = st.log_decision(
    {
        'bot_id': 'A',
        'chat_id': 'g1',
        'ts': now - 600,
        'text': '@Vương lịch học tuần này sao anh',
        'sender': 'Lan',
        'verdict': 'silent',
        'silence_code': 'addressed_other',
        'candidate': False,
        'address_level': 'none',
    },
    now - 600,
)
st.log_decision(
    {
        'bot_id': 'B',
        'chat_id': 'g2',
        'ts': now - 500,
        'text': 'bí mật của bot B',
        'verdict': 'silent',
        'silence_code': 'judge_silent',
        'candidate': True,
    },
    now - 500,
)

check(
    'op=bots lists both bots with their numbers',
    'Naota An' in read_tool({'op': 'bots'}) and 'Nhi Mai' in read_tool({'op': 'bots'}),
)
report = read_tool({'op': 'report', 'bot': 'naota an'})
check(
    'report finds the bot by an unaccented name and shows only its data',
    'lịch học' in report and 'bí mật' not in report,
    report[:200],
)
decisions = read_tool({'op': 'decisions', 'bot': 'A', 'code': 'addressed_other'})
check(
    'decisions can be filtered by code and come fenced as data',
    f'#{tagged_owner}' in decisions and '<chat_data>' in decisions,
)
check(
    'an unknown bot gives a plain error',
    read_tool({'op': 'report', 'bot': 'không có'}).startswith('ERROR'),
)
check('an unknown op gives a plain error', read_tool({'op': 'xoá'}).startswith('ERROR'))

knob_reply = tune_tool(
    {
        'op': 'apply',
        'bot': 'A',
        'action': 'consider_tagged_set',
        'value': '1',
        'reason': 'chủ muốn bot trả lời thay khi khách tag chủ',
    }
)
check(
    'the owner flips the tag knob',
    '#' in knob_reply and st.get_tuning('A').get('consider_tagged') == '1',
    knob_reply,
)
case_reply = tune_tool(
    {
        'op': 'apply',
        'bot': 'A',
        'action': 'case_add',
        'decision_id': tagged_owner,
        'verdict': 'reply',
    }
)
check(
    'the owner turns a silenced tag into a reply example',
    '#' in case_reply and st.count_cases('A', 'owner') == 1,
    case_reply,
)
history = read_tool({'op': 'changes', 'bot': 'A'})
check("op=changes shows both, each marked as the owner's", history.count('chủ nhờ') == 2, history)
change_id = int(knob_reply.split('change_id=')[1].split(')')[0])
check(
    "bot B cannot be used to undo bot A's change",
    tune_tool({'op': 'revert', 'bot': 'B', 'change_id': change_id}).startswith('ERROR'),
)
check(
    'revert on the right bot undoes it',
    not tune_tool({'op': 'revert', 'bot': 'A', 'change_id': change_id}).startswith('ERROR')
    and st.get_tuning('A').get('consider_tagged') in (None, '0'),
)
check(
    'an action that does not exist is refused with a reason',
    tune_tool({'op': 'apply', 'bot': 'A', 'action': 'set_rate_limit', 'value': '9'}).startswith(
        'ERROR'
    ),
)

if failed:
    print(f'\n{len(failed)} FAIL')
    sys.exit(1)
print('\nall ok')
