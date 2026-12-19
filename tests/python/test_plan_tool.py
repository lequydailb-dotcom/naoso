"""naota_plan, the checklist tool handed to the API brains (server/plan_tool.py).

Run with: python tests/run.py plan_tool   (offline, no model is called)

Claude Code, Codex and Grok already keep a checklist during a long job, and chat renders it as the
plan card. The seven API brains had nothing like it. naota_plan fills that gap on the owner's own
chat turns, and the owner can switch it off from the composer "+" menu. The list reaches the card
through the tool_call event, where turn_plan reads naota_plan the same way it reads TodoWrite.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import sys
import tempfile
from unittest.mock import patch

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-plan-tool-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import plan_tool  # noqa: E402
import turn_plan  # noqa: E402
import main  # noqa: E402

failures = []


def check(label, passed, detail=''):
    note = f'  [{str(detail)[:300]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + note)
    if not passed:
        failures.append(label)


def todos(*pairs):
    """Build the tool input from (text, status) pairs."""
    return {'todos': [{'content': text, 'status': status} for text, status in pairs]}


def verdict(*pairs):
    return plan_tool.check(todos(*pairs))


def tool_answers():
    check(
        'a valid list is stored and counted',
        verdict(('a', 'completed'), ('b', 'in_progress'), ('c', 'pending')).startswith(
            'OK: đã lưu, xong 1/3'
        ),
    )
    check(
        'a finished list says everything is done',
        verdict(('a', 'completed'), ('b', 'completed')) == 'OK: xong cả 2/2 mục.',
    )
    check('an empty list is rejected', plan_tool.check({'todos': []}).startswith('ERROR'))
    check(
        'a call without todos is rejected',
        plan_tool.check({}).startswith('ERROR') and plan_tool.check(None).startswith('ERROR'),
    )
    check(
        'two items in progress at once are rejected',
        'in_progress' in verdict(('a', 'in_progress'), ('b', 'in_progress')),
    )
    check('a status it does not know is rejected', 'status' in verdict(('a', 'doing')))
    check('an item without text is rejected', verdict(('  ', 'pending')).startswith('ERROR: mục 1'))
    check('more than 30 items are rejected', verdict(*[('x', 'pending')] * 31).startswith('ERROR'))
    check(
        'the reply stays short (one tool round, not a report)',
        len(verdict(('a', 'pending'))) < 120,
    )


def tool_shape():
    tools, route = [], {}
    for _ in range(2):
        plan_tool.add_to(tools, route)
    check(
        "added a single time, in the hub's tool format",
        len(tools) == 1
        and tools[0]['fn'] == 'naota_plan'
        and tools[0]['schema']['required'] == ['todos']
        and 'naota_plan' in route,
    )
    routed = asyncio.run(main.mcp_client.call_route(route, 'naota_plan', todos(('a', 'pending'))))
    check('its route replies like any other hub tool', routed.startswith('OK'))
    advertised = plan_tool.DESCRIPTION + json.dumps(plan_tool.SCHEMA, ensure_ascii=False)
    check(
        'description plus schema stay small (about 200 tokens per request)', len(advertised) < 600
    )
    check(
        'on unless the owner turns it off',
        plan_tool.enabled({})
        and plan_tool.enabled({'chat': {}})
        and not plan_tool.enabled({'chat': {'plan_tool': False}}),
    )


def plan_card_reads_it():
    event = {
        'type': 'tool_call',
        'name': 'naota_plan',
        'input': todos(('Đọc số liệu', 'completed'), ('So sánh', 'in_progress')),
    }
    operation = turn_plan.plan_op(event)
    expected = {
        'op': 'set',
        'items': [
            {'text': 'Đọc số liệu', 'status': 'done'},
            {'text': 'So sánh', 'status': 'active'},
        ],
    }
    check('turn_plan treats naota_plan like TodoWrite', operation == expected, operation)


# The hub caches one tools/route pair and hands the same objects out every time, so offering
# naota_plan must work on a copy.
HUB_TOOLS = [{'fn': 'naota_read_file', 'name': 'naota_read_file'}]
HUB_ROUTE = {'naota_read_file': {'call': None}}
offered = {}
chat_settings = {'chat': {}}


async def cached_discovery(mode, **kw):
    return HUB_TOOLS, HUB_ROUTE


async def recording_deepseek(key, model, messages, reasoning, tools, route):
    offered['tools'] = [tool.get('fn') or tool.get('name') for tool in tools]
    offered['route'] = sorted(route)
    yield {'type': 'text', 'content': 'ok'}


def tools_offered(**turn_options):
    offered.clear()

    async def drain():
        stream = main._api_stream_mcp(
            'deepseek',
            'k',
            'deepseek-chat',
            [{'role': 'user', 'content': 'làm báo cáo'}],
            **turn_options,
        )
        if asyncio.iscoroutine(stream):
            stream = await stream
        return [event async for event in stream]

    asyncio.run(drain())
    return offered.get('tools') or []


def only_owner_turns_get_it():
    real_read = main.cfgmod.read_settings

    def settings_with_chat(*a, **k):
        return dict(real_read(*a, **k), chat=chat_settings['chat'])

    with (
        patch.object(main.mcp_hub, 'discover_all', cached_discovery),
        patch.object(main.mcp_hub, 'registry_inventory', lambda *a, **k: ([], {})),
        patch.object(main.engine, 'deepseek_chat_with_mcp', recording_deepseek),
        patch.object(main, '_hub_enabled', lambda: True),
        patch.object(main.cfgmod, 'read_settings', settings_with_chat),
    ):
        check(
            "the owner's chat turn is offered naota_plan",
            'naota_plan' in tools_offered(owner_sid='s_owner'),
            offered,
        )
        check(
            "the owner's turn has it in the route as well",
            'naota_plan' in offered.get('route', []),
            offered,
        )
        check(
            'a turn without an owner chat (bot, background job) is not offered it',
            'naota_plan' not in tools_offered(),
            offered,
        )
        chat_settings['chat'] = {'plan_tool': False}
        check(
            'turned off by the owner: not offered',
            'naota_plan' not in tools_offered(owner_sid='s_owner'),
            offered,
        )
        chat_settings['chat'] = {}
        tools_offered(owner_sid='s_owner')
        check(
            "the hub's cached pair is left untouched",
            [tool['fn'] for tool in HUB_TOOLS] == ['naota_read_file']
            and list(HUB_ROUTE) == ['naota_read_file'],
            (HUB_TOOLS, list(HUB_ROUTE)),
        )


def switch_is_wired():
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    check(
        'the settings route stores the switch',
        'for switch in ("suggest_next", "plan_tool", "tool_trace", "auto_project"):' in main_source,
    )
    check('GET /chat/plan reports it', '@app.get("/chat/plan")' in main_source)
    steps_js = (ROOT / 'dashboard' / 'chat-steps.js').read_text(encoding='utf-8')
    check(
        'the composer "+" menu carries the switch',
        "id: 'plan-tool'" in steps_js and 'plan_tool: !!on' in steps_js,
    )
    check('the step block shows a naota_plan call by name', 'naota_plan' in steps_js)


tool_answers()
tool_shape()
plan_card_reads_it()
only_owner_turns_get_it()
switch_is_wired()

print('\n' + (f'{len(failures)} FAIL' if failures else 'All green'))
raise SystemExit(1 if failures else 0)
