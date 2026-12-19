"""A webhook may run a single tool directly, without AI, and a plugin may call another tool
(ctx.call_tool). The hub is a fake (no network, no model); run it with
`python tests/run.py webhook_direct_tool`.

The checks establish:
  1. a hook with target "tool" runs that tool once per event through the hub dispatcher, at the
     hook's level, filling its JSON template value by value: no model is called, no approval is
     awaited, the AI budget does not apply (a budget of 0 still runs it), and the tool's answer
     lands in the run log;
  2. substitution is JSON-safe: event text stays inside its own value (quotes and braces too, and
     an old-style `{name}` in the data is not read a second time), `{{payload}}` on its own is the
     whole object, an object inside text becomes JSON, and a missing field stops the call;
  3. levels: the hub receives the hook's level, saving refuses a tool the hub does not list at
     that level, and a hub refusal at run time blocks the delivery;
  4. routes: the tool picker, "Try with sample data" from a pasted payload or the last event, and
     a real run;
  5. plugins: ctx.call_tool reaches the hub at the run's level, capped by what the running tool or
     handler declared; it refuses names the hub does not list, stops a loop, and works from the
     thread of a sync webhook handler.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import contextlib
import json
import os
import sys
import tempfile
import time
import types
from pathlib import Path

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-wh-tool-')
os.environ['NAOTA_NO_REAL_JUDGE_ENGINE'] = '1'
os.environ['NAOTA_WH_NO_NETWORK'] = '1'
with contextlib.suppress(Exception):
    sys.stdout.reconfigure(encoding='utf-8')

import httpx  # noqa: E402
import webhook_actions as wa  # noqa: E402
import webhook_rules as wr  # noqa: E402
import webhook_triggers as wt  # noqa: E402

failures = []
FEATURE_DIR = Path(tempfile.mkdtemp(prefix='tool-feat-'))
JSON = 'application/json'
ZALO_ANSWER = 'Đã gửi vào nhóm Zalo'
REPLY_TOOL = 'inbox_reply'
SPEC_REPLY = {
    'fn': REPLY_TOOL,
    'description': 'Reply to a customer chat.\n  Any channel.',
    'schema': {
        'type': 'object',
        'properties': {'conversation_id': {'type': 'integer'}, 'text': {'type': 'string'}},
        'required': ['conversation_id', 'text'],
    },
}
SPEC_READ = {'fn': 'pos_orders', 'description': 'Read orders.', 'schema': {}}
TEMPLATE = {
    'conversation_id': 7,
    'text': '{{payload.monitor.name}} is {{payload.heartbeat.status}}: {{payload.msg}}',
    'raw': '{{payload}}',
    'meta': {
        'time': '{{payload.heartbeat.time}}',
        'list': ['{{payload.monitor}}', 2],
        'inline': 'monitor={{payload.monitor}}',
    },
}
EVENT = {
    'monitor': {'name': 'Shop', 'url': 'https://shop.vn'},
    'heartbeat': {'status': 'DOWN', 'time': '10:01'},
    'msg': 'broke "}, "evil": true, {{payload}} {phone}',
}
EVENT_BODY = json.dumps(EVENT).encode()

ai_levels = []
messages = []
tool_calls = []
hub_reply = {'value': ZALO_ANSWER}


def check(name, cond, them=''):
    if cond:
        print('ok   ' + name)
        return
    print('FAIL ' + name + (f'  [{str(them)[:600]}]' if them else ''))
    failures.append(name)


async def fake_task(brain, text, level):
    ai_levels.append(level)
    return 'ok', ''


async def fake_workflow(*args, **kwargs):
    ai_levels.append('wf')
    return '', '', False


async def fake_send(chat_id, text, **kwargs):
    messages.append(text)
    return True, ''


async def fake_call_tool(brain, level, name, args):
    tool_calls.append({'brain': brain, 'level': level, 'name': name, 'args': args})
    if level == 'suggest' and name == REPLY_TOOL:
        return "ERROR: tool 'inbox_reply' bị chặn: loop/chạy nền đang ở chế độ giới hạn"
    return hub_reply['value']


async def fake_list_tools(brain, level):
    # At the read-only level the hub hides the tool that sends.
    if level == 'suggest':
        return [SPEC_READ]
    return [SPEC_REPLY, SPEC_READ]


def build_feature():
    deps = wt.WebhookDeps(
        state_dir=lambda: FEATURE_DIR,
        run_task=fake_task,
        run_workflow=fake_workflow,
        send=fake_send,
        base_url=lambda _r: '',
        workflow_exists=lambda b, s: True,
        call_tool=fake_call_tool,
        list_tools=fake_list_tools,
        resolve=lambda h: ['93.184.216.34'],
    )
    return wt.WebhookFeature(deps)


async def deliver(feature, hook, token, body=EVENT_BODY):
    code, accepted = await feature.accept(hook['id'], token, body, JSON, '')
    await feature.wait_idle()
    return code, accepted['event_id']


async def runs_tool_once(feature, store):
    hook, token, err = feature.create(
        '/b1',
        name='Kuma',
        target='tool',
        tool=REPLY_TOOL,
        tool_args=TEMPLATE,
        level='full',
        ai_per_hour=0,
        rules={'mapping': {'phone': 'msg'}},
    )
    check(
        'a hook can be created with target tool',
        not err and hook['target'] == 'tool' and hook['tool'] == REPLY_TOOL,
        err,
    )
    check(
        'a hook that runs a tool directly starts with error-only notices (no AI report per event)',
        hook.get('notify') == 'errors_only',
        hook.get('notify'),
    )
    code, event_id = await deliver(feature, hook, token)
    event = store.get(event_id)
    branch = event['branches'][0]
    first = tool_calls[0] if tool_calls else {}
    check(
        "the event runs the tool once through the dispatcher, at the hook's level, in its brain",
        code == 202
        and len(tool_calls) == 1
        and first['name'] == REPLY_TOOL
        and first['level'] == 'full'
        and first['brain'] == '/b1',
        (code, tool_calls),
    )
    check(
        'no model is called, and the AI budget of 0 does not hold the tool back',
        not ai_levels
        and event['status'] == 'done'
        and branch['kind'] == 'tool'
        and branch['status'] == 'completed',
        (ai_levels, event['status'], branch),
    )
    check(
        "the hook's own tool does not wait for approval",
        branch['status'] != 'approval' and not branch.get('approved_at'),
    )
    view = feature.view(feature._find_hook(hook['id']))
    check(
        "the run log keeps the tool's answer as the result",
        ZALO_ANSWER in view['history'][0]['result'] and branch.get('result') == ZALO_ANSWER,
        (view['history'], branch),
    )
    check(
        "the hook's view carries its tool and template for the edit form",
        view['tool'] == REPLY_TOOL and view['tool_args'] == TEMPLATE,
    )
    check('no AI run is recorded', store.ai_runs_since(hook['id'], 0) == 0)
    return hook, token


async def json_safe_substitution(feature, store, hook, token):
    args = tool_calls[0]['args']
    check(
        'event text lands as a string value, quotes and braces included, and is never read as a'
        ' template again',
        args['text'] == 'Shop is DOWN: broke "}, "evil": true, {{payload}} {phone}'
        and 'evil' not in args,
        args,
    )
    check(
        '{{payload}} on its own is the whole event as an object',
        args['raw'] == EVENT,
        args.get('raw'),
    )
    check(
        'nested template values are filled as well; a whole {{payload.x}} keeps its type',
        args['meta']['time'] == '10:01' and args['meta']['list'] == [EVENT['monitor'], 2],
        args.get('meta'),
    )
    compact = json.dumps(EVENT['monitor'], ensure_ascii=False, separators=(',', ':'))
    check(
        'an object inside text is written as compact JSON',
        args['meta']['inline'] == 'monitor=' + compact,
    )
    check('a number stays a number', args['conversation_id'] == 7)

    tool_calls.clear()
    partial = json.dumps({'monitor': {'name': 'X'}}).encode()
    _, event_id = await deliver(feature, hook, token, partial)
    branch = store.get(event_id)['branches'][0]
    check(
        'when a field the template needs is missing the tool is not called',
        not tool_calls and branch['status'] == 'failed' and 'is missing' in branch['detail'],
        branch,
    )

    def create_error(name, tool, tool_args):
        _, _, err = feature.create('/b1', name=name, target='tool', tool=tool, tool_args=tool_args)
        return err

    err = create_error('Bad', REPLY_TOOL, '{"text": "{{secret.x}}"}')
    check('a template may read only payload, fields, event and delivery', 'secret' in err, err)
    err = create_error('Bad2', REPLY_TOOL, '{not json')
    check('arguments that are not JSON are refused', 'JSON' in err, err)
    err = create_error('Bad3', 'naota_run_tool', {})
    check('a meta tool may not be named', bool(err), err)
    err = create_error('Bad4', '', {})
    check('a tool has to be chosen', bool(err), err)


async def level_rules(feature, store, client, hook, token):
    feature.update(hook['id'], {'level': 'suggest'})
    tool_calls.clear()
    _, event_id = await deliver(feature, hook, token)
    branch = store.get(event_id)['branches'][0]
    check(
        "a read-only hook passes its read-only level to the hub, and the hub's refusal blocks the"
        ' delivery',
        tool_calls and tool_calls[0]['level'] == 'suggest' and branch['status'] == 'blocked',
        (tool_calls, branch),
    )
    feature.update(hook['id'], {'level': 'full'})
    await feature.wait_idle()  # once the level allows it, the blocked delivery runs again

    new_hook = {'brain': '/b1', 'target': 'tool', 'level': 'suggest'}
    resp = await client.post(
        '/webhooks',
        json={**new_hook, 'name': 'Ro', 'tool': REPLY_TOOL, 'tool_args': {'text': 'x'}},
    )
    check(
        'saving a read-only hook with a tool the hub does not list at that level is refused',
        resp.status_code == 400 and REPLY_TOOL in resp.json()['error'],
        resp.text,
    )
    resp = await client.post('/webhooks/update', json={'id': hook['id'], 'level': 'suggest'})
    check(
        'dropping the level below what the chosen tool needs is refused as well',
        resp.status_code == 400,
        resp.text,
    )
    resp = await client.post(
        '/webhooks', json={**new_hook, 'name': 'Ok', 'tool': 'pos_orders', 'tool_args': {}}
    )
    check(
        'a tool the hub lists at that level is accepted',
        resp.status_code == 200 and resp.json()['ok'],
        resp.text,
    )
    return resp.json()['hook']['id']


async def picker_and_try(client, store, hook, empty_id):
    resp = await client.get('/webhooks/tools', params={'brain': '/b1', 'level': 'full'})
    tools = resp.json().get('tools') or []
    reply = next((t for t in tools if t['name'] == REPLY_TOOL), {})
    check(
        "the picker lists the hub's tools with a short description and their parameters",
        resp.status_code == 200
        and reply.get('description') == 'Reply to a customer chat. Any channel.'
        and {'name': 'text', 'type': 'string', 'required': True} in reply.get('params', []),
        resp.text,
    )
    resp = await client.get('/webhooks/tools', params={'brain': '/b1', 'level': 'suggest'})
    check(
        'the picker follows the level',
        [t['name'] for t in resp.json()['tools']] == ['pos_orders'],
        resp.text,
    )

    async def try_tool(**extra):
        body = {'id': hook['id'], 'tool': REPLY_TOOL, 'tool_args': TEMPLATE, **extra}
        return (await client.post('/webhooks/tool_try', json=body)).json()

    tool_calls.clear()
    got = await try_tool(payload=json.dumps(EVENT))
    check(
        'trying with pasted data fills in the arguments and runs nothing',
        got.get('ok')
        and got['source'] == 'pasted'
        and got['args']['text'].startswith('Shop is DOWN')
        and not tool_calls
        and 'status' not in got,
        got,
    )
    got = await try_tool()
    check(
        "trying without pasted data uses the hook's last stored event",
        got.get('ok')
        and got['source'] == 'last'
        and got['args']['text'].startswith('Shop is DOWN')
        and not tool_calls,
        got,
    )
    check(
        'reading a stored event back leaves an audit entry',
        any(a['action'] == 'tool_try' for a in store.audit_rows(hook['id'])),
    )
    got = await try_tool(run=True)
    check(
        "Run it: the tool really runs through the hub at the hook's level and its answer is shown",
        got.get('status') == 'completed'
        and got.get('result') == ZALO_ANSWER
        and len(tool_calls) == 1
        and tool_calls[0]['level'] == 'full',
        (len(tool_calls), [(t['level'], t['name']) for t in tool_calls]),
    )
    got = await try_tool(run=True, level='suggest')
    check(
        'Run it at a level where the hub does not list the tool: blocked and never called',
        got.get('status') == 'blocked' and len(tool_calls) == 1,
        got,
    )
    resp = await client.post(
        '/webhooks/tool_try', json={'id': empty_id, 'tool': 'pos_orders', 'tool_args': {}}
    )
    check(
        'a hook without any event yet asks for sample data',
        resp.json().get('error') == 'no_sample',
        resp.text,
    )
    resp = await client.post(
        '/webhooks/tool_try',
        json={
            'brain': '/b1',
            'tool': REPLY_TOOL,
            'tool_args': {'text': '{{payload.nope}}'},
            'payload': '{}',
        },
    )
    got = resp.json()
    check(
        'trying names the missing field',
        got.get('ok') is False and 'nope' in got.get('error', ''),
        resp.text,
    )


async def back_to_written_job(feature, store, hook, token):
    # With a written job again, the AI path and its budget (0 here) apply and the tool stays idle.
    ai_levels.clear()
    tool_calls.clear()
    feature.update(hook['id'], {'target': 'task', 'text': 'Báo nhóm'})
    _, event_id = await deliver(feature, hook, token)
    event = store.get(event_id)
    check(
        'a hook switched back to a written job is an AI run again, held by the same budget of 0'
        ' that the tool ignored',
        not ai_levels
        and not tool_calls
        and event['branches'][0]['kind'] == 'ai'
        and 'AI budget' in event['error'],
        (ai_levels, tool_calls, event['branches']),
    )
    feature.update(hook['id'], {'ai_per_hour': 5})
    await feature.wait_idle()
    check(
        '...and once there is budget the AI runs, not the tool',
        ai_levels == ['full'] and not tool_calls,
        (ai_levels, tool_calls),
    )


async def main():
    from fastapi import FastAPI

    feature = build_feature()
    store = feature.store()
    hook, token = await runs_tool_once(feature, store)
    await json_safe_substitution(feature, store, hook, token)

    app = FastAPI()
    app.include_router(feature.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://t')
    empty_id = await level_rules(feature, store, client, hook, token)
    await picker_and_try(client, store, hook, empty_id)
    await back_to_written_job(feature, store, hook, token)


hub_calls = []


async def fake_discover(
    mode, vault_root=None, include_plugins=True, tool_allowlist=None, for_bot=False, **kw
):
    hub_calls.append({'mode': mode, 'allow': tool_allowlist, 'bot': for_bot})

    async def inner(args):
        return f'sent {args.get("text")}'

    return [], {'inner_send': {'call': inner}}


async def fake_call_route(route, name, args):
    entry = route.get(name)
    if entry:
        return await entry['call'](args)
    return f"ERROR: tool '{name}' không tồn tại"


def use_discover(discover):
    sys.modules['mcp_hub'].discover_all = discover


sys.modules['mcp_hub'] = types.SimpleNamespace(discover_all=fake_discover)
sys.modules['mcp_client'] = types.SimpleNamespace(call_route=fake_call_route)

import plugins_host  # noqa: E402
import plugin_tool_calls  # noqa: E402


def make_call(tool, ctx, level):
    return plugins_host._make_call(tool, ctx, level)


async def nested_levels(ctx, readonly_tool, safe_tool):
    hub_calls.clear()
    out = await make_call(readonly_tool, ctx, 'full')({})
    check(
        'a plugin tool that declared readonly calls other tools read-only, even in a full session',
        out == 'sent hi'
        and hub_calls[-1]['mode'] == 'suggest'
        and hub_calls[-1]['allow'] == ('*',),
        hub_calls,
    )
    await make_call(safe_tool, ctx, 'full')({})
    check(
        'a plugin tool that declared safe calls at the file-write level',
        hub_calls[-1]['mode'] == 'auto',
        hub_calls,
    )
    await make_call(safe_tool, ctx, 'suggest')({})
    check(
        'a session below what the tool declared: the plugin gate refuses before any nested call',
        hub_calls[-1]['mode'] == 'auto' and len(hub_calls) == 2,
        hub_calls,
    )
    await make_call(readonly_tool, ctx, 'suggest')({})
    check(
        'a read-only session keeps the nested call read-only',
        hub_calls[-1]['mode'] == 'suggest',
        hub_calls,
    )
    out = await make_call(readonly_tool, ctx, 'full')({'name': 'not_listed'})
    check(
        'a name the hub does not list is refused',
        out.startswith('ERROR') and 'not_listed' in out,
        out,
    )
    out = await make_call(readonly_tool, ctx, 'full')({'name': 'naota_run_tool'})
    check('the lazy meta tools may not be named', out.startswith('ERROR'), out)
    out = await ctx.call_tool('inner_send', {'text': 'x'})
    check(
        'outside any tool or handler call the level is read-only',
        out == 'sent x' and hub_calls[-1]['mode'] == 'suggest',
    )


async def self_call_stops(ctx):
    async def loop_tool(args, c):
        return await c.call_tool('loop_tool', {})

    async def discover_loop(mode, vault_root=None, **kw):
        return [], {'loop_tool': {'call': make_call(ctx._tools[-1], ctx, mode)}}

    ctx.register_tool('loop_tool', 'loops', loop_tool, min_mode='full')
    use_discover(discover_loop)
    out = await make_call(ctx._tools[-1], ctx, 'full')({})
    check('a tool that calls itself stops at the depth limit', 'nested' in out, out)
    use_discover(fake_discover)


async def call_bound(outer, inner=None):
    token = plugin_tool_calls.bind(*outer)
    inner_token = plugin_tool_calls.bind(*inner) if inner else None
    try:
        return await plugin_tool_calls.call('inner_send', {'text': 'g'}, '/b1')
    finally:
        if inner_token is not None:
            plugin_tool_calls.reset(inner_token)
        plugin_tool_calls.reset(token)


async def gated_steps(ctx, readonly_tool):
    # A gated Team step keeps the gated hub level for nested calls, so the step's approval gate
    # rules on every outside action. Previously the nested call ran at `auto`, and a write got
    # through without the owner's approval.
    for declared, want in (('full', 'gated'), ('safe', 'suggest'), ('readonly', 'suggest')):
        hub_calls.clear()
        out = await call_bound(('gated', declared))
        check(
            f'a gated step: the nested call of a plugin that declared {declared} runs at hub level'
            f' {want}',
            out == 'sent g' and hub_calls[-1]['mode'] == want,
            (out, hub_calls),
        )
    hub_calls.clear()
    out = await make_call(readonly_tool, ctx, 'gated')({})
    check(
        'a gated step: a read-only plugin tool runs and its nested calls only read',
        out == 'sent hi' and hub_calls[-1]['mode'] == 'suggest',
        (out, hub_calls),
    )
    hub_calls.clear()
    # The inner binding is a plugin tool reached from inside the gated call.
    await call_bound(('gated', 'full'), inner=('full', 'full'))
    check(
        'a gated step: a call nested one level further down stays gated',
        hub_calls[-1]['mode'] == 'gated',
        hub_calls,
    )


async def inside_model_turn(ctx, safe_tool):
    # During a model's turn (a bot's here) the plugin still reads the tool's own result: no view
    # shaped for a model, no DELIVERY line, and the nested send is not stored as the bot's send.
    import send_receipt
    import tool_result_shaper
    import turn_context

    audiences = []
    raw = '{"success": true, "messageId": "m-1"}'

    async def discover_send(mode, vault_root=None, **kw):
        hub_calls.append({'mode': mode})

        async def inner(args):
            audiences.append(tool_result_shaper.audience())
            return raw

        return [], {'inner_send': {'call': send_receipt.wrap(inner, 'inner_send')}}

    use_discover(discover_send)
    started = time.time()
    turn = dict(turn_context.make('zalo_personal', 'u1', 'private', 'c1'), bot_id='bot1')
    turn_token = turn_context.bind(turn)
    try:
        with tool_result_shaper.for_model():
            out = await make_call(safe_tool, ctx, 'full')({})
            still_model = tool_result_shaper.audience() == 'model'
    finally:
        turn_context.reset(turn_token)
    use_discover(fake_discover)
    check(
        "in a model's turn a nested call reads the tool's own result, without a DELIVERY line",
        out == raw and audiences == [''] and still_model,
        (out, audiences),
    )
    check(
        "a nested send is not stored as the bot turn's own send",
        send_receipt.take('bot1', 'c1', started) == [],
    )


async def webhook_handlers(ctx):
    # A webhook event handler calls at the hook's level capped by its min_mode, sync ones too.
    def sync_handler(env, c):
        return {
            'status': 'completed',
            'detail': c.call_tool_sync('inner_send', {'text': 'from thread'}),
        }

    async def async_handler(env, c):
        return {
            'status': 'completed',
            'detail': await c.call_tool('inner_send', {'text': 'from async'}),
        }

    run_ctx = {
        'delivery_id': 'dlv_1',
        'event_id': 'ev_1',
        'hook_id': 'wh_1',
        'action_id': 'p',
        'received_at': 0,
        'brain': '/b1',
    }
    action = {'id': 'p', 'kind': 'plugin', 'plugin': 'demo', 'handler': 'x'}
    cases = (
        (sync_handler, 'sync', 'sent from thread', 'safe'),
        (async_handler, 'async', 'sent from async', 'readonly'),
    )
    for handler, flavour, want, min_mode in cases:
        hub_calls.clear()
        found = {
            'handler': handler,
            'ctx': ctx,
            'min_mode': min_mode,
            'schema': None,
            'ai': False,
            'idempotent': True,
        }
        outcome = await wa.run_plugin(action, run_ctx, found, 'full')
        check(
            f"a webhook handler ({flavour}) calls tools at the hook's level capped by its min_mode",
            outcome.status == 'completed'
            and outcome.detail == want
            and hub_calls[-1]['mode'] == plugin_tool_calls._HUB_MODE[min_mode],
            (outcome, hub_calls),
        )
    check('no level stays bound after the calls', plugin_tool_calls._RUN.get() is None)


async def plugins():
    ctx = plugins_host.PluginContext('demo', 'user', Path(tempfile.mkdtemp()), '/b1')

    async def outer(args, c):
        return await c.call_tool(args.get('name', 'inner_send'), {'text': 'hi'})

    ctx.register_tool('ro_tool', 'reads', outer, min_mode='readonly')
    ctx.register_tool('safe_tool', 'writes', outer, min_mode='safe')
    readonly_tool, safe_tool = ctx._tools
    await nested_levels(ctx, readonly_tool, safe_tool)
    await self_call_stops(ctx)
    await gated_steps(ctx, readonly_tool)
    await inside_model_turn(ctx, safe_tool)
    await webhook_handlers(ctx)


def rendering_alone():
    # A template is parsed JSON; the data is only ever a value inside it.
    ctx = {
        'payload': {'q': '"}]', 'o': {'a': 1}},
        'fields': {'phone': '0912'},
        'event': {'id': 'e'},
        'delivery': {'id': 'd'},
    }
    tree = {'a': ['{{payload.q}}', {'b': 'x {{payload.q}}'}]}
    check(
        'render_tree: data that looks like JSON stays a single string value',
        wr.render_tree(tree, ctx) == {'a': ['"}]', {'b': 'x "}]'}]},
    )
    check(
        'the older {name} form still reads a mapped field written in the template',
        wr.render_value('tel {phone}', ctx) == 'tel 0912',
    )


asyncio.run(main())
asyncio.run(plugins())
rendering_alone()

if failures:
    print(f'\nFAIL - test_webhook_direct_tool: {len(failures)} lỗi')
    sys.exit(1)
print('\nOK - test_webhook_direct_tool: tất cả pass')
