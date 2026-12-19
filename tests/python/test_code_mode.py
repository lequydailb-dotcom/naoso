"""naota_code runs a small read-only script against the connections and hands back only its output.

Run with: python tests/run.py code_mode

Promises this file holds the tool to:
  - connection tools are reachable only via call(); declared reads pass, and so do writes made
    through the api_request gateway of a custom API connection with Full access, within a
    per-run and per-connection budget;
  - each call takes the tool's guarded route and the model never sees the raw tool result;
  - no file reads, sockets, child processes, keys or imports beyond the allowlist;
  - call count, run time and answer size all have limits, and a failing script reports its
    error instead of crashing the server;
  - the tool disappears when settings turn it off and for customer bots.
"""

import _paths  # noqa: F401
import asyncio
import contextlib
import json
import os
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-code-mode-'))
os.environ['NAOTA_SECRET_FOR_TEST'] = 'sk-should-never-leak'

import code_mode  # noqa: E402
import config  # noqa: E402
import team_gate  # noqa: E402
import mcp_catalog  # noqa: E402
import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402
import mcp_store  # noqa: E402
import team_gate  # noqa: E402

failures = []


def check(label, passed, detail=None):
    shown = '' if passed or detail is None else f'  [{detail}]'
    print(('ok   ' if passed else 'FAIL ') + label + shown)
    if not passed:
        failures.append(label)


def run_sync(awaitable):
    return asyncio.run(awaitable)


@contextlib.contextmanager
def env_set(name, value):
    """Set one variable for the length of a block; none of them exist before this file runs."""
    os.environ[name] = value
    try:
        yield
    finally:
        os.environ.pop(name, None)


def reset_write_window():
    code_mode._window.clear()


def forget_cached_tools():
    mcp_hub._cache.clear()


# --- the pretend shop and accounting API behind the connections ---

received = []
ORDER_PAGES = {
    1: [{'id': 1, 'customer': 'c1', 'total': 100}, {'id': 2, 'customer': 'c2', 'total': 250}],
    2: [{'id': 3, 'customer': 'c1', 'total': 50}],
    3: [],
}
CUSTOMERS = {'c1': {'name': 'An', 'city': 'Hanoi'}, 'c2': {'name': 'Binh', 'city': 'Hue'}}


class FakeShopPool:
    """Stands in for the MCP pool: logs each call, then answers the way the real sources would."""

    async def call_tool(self, spec, tool, args):
        args = dict(args or {})
        received.append((tool, args))
        if tool == 'api_request':
            if args.get('path') == '/slow':
                await asyncio.sleep(30)  # longer than any wall limit set below
            return json.dumps({'status': 201, 'body': {'ok': True}})
        if tool == 'list_orders':
            page = int(args.get('page') or 1)
            return json.dumps({'data': ORDER_PAGES.get(page, []), 'page': page, 'total_pages': 2})
        if tool == 'get_customer':
            person = CUSTOMERS.get(args.get('id'))
            return json.dumps(person) if person else 'ERROR: customer not found'
        if tool == 'get_big':
            return 'x' * (code_mode.CALL_RESULT_MAX + 10)
        if tool == 'create_order':
            return json.dumps({'created': True})
        return 'OK'


def connection(conn_id, connector_id, label, namespace):
    return {
        'id': conn_id,
        'connector_id': connector_id,
        'label': label,
        'slug': namespace,
        'namespace': namespace,
        'perm': 'full',
        'deny_tools': [],
    }


SHOP_CONN = connection('shop1', 'custom-test-shop', 'Shop', 'shop')
SHOP_TOOLS = {
    'list_orders': {'page': {'type': 'integer'}},
    'get_customer': {'id': {'type': 'string'}},
    'get_big': {},
    'create_order': {'name': {'type': 'string'}},
}
# The http-api card: a single gateway tool, and the HTTP method it is given decides read or write.
API_CONN = connection('api1', 'http-api', 'Accounting API', 'acct')
API_TOOLS = {'api_request': {'method': {'type': 'string'}, 'path': {'type': 'string'}, 'body': {}}}


def tool_card(conn, name, props):
    namespace = conn['namespace']
    return {
        'fn': f'{namespace}__{name}',
        'server': namespace,
        'name': name,
        'description': name.replace('_', ' '),
        'schema': {'type': 'object', 'properties': props},
        'conn_id': conn['id'],
        'connector_id': conn['connector_id'],
        'namespace': namespace,
        'label': conn['label'],
    }


async def fake_discover(conns, bo_qua=None):
    cards, routing = [], {}
    for conn, catalog in ((SHOP_CONN, SHOP_TOOLS), (API_CONN, API_TOOLS)):
        endpoint = {
            'transport': 'http',
            'url': f'https://{conn["namespace"]}.test/mcp',
            'headers': {},
        }
        for name, props in catalog.items():
            card = tool_card(conn, name, props)
            routing[card['fn']] = {'spec': endpoint, 'tool': name, 'conn': dict(conn)}
            cards.append(card)
    return cards, routing


SHOP_ENTRY = {
    'id': 'custom-test-shop',
    'name': 'Shop',
    'tool_meta': {'read': ['list_*', 'get_*'], 'write': ['create_*']},
}
catalog_lookup = mcp_catalog.get
mcp_catalog.get = lambda cid: SHOP_ENTRY if cid == 'custom-test-shop' else catalog_lookup(cid)
mcp_store.resolved = lambda enabled_only=True: [
    dict(conn, transport='http', url=f'https://{conn["namespace"]}.test/mcp', headers={}, env={})
    for conn in (SHOP_CONN, API_CONN)
]
mcp_client.discover_resolved = fake_discover
mcp_client.pool = FakeShopPool()
mcp_hub._builtin_tools = lambda *a, **k: ([], {})
settings = {'mcp': {'lazy_tools': 'off'}}
config.read_settings = lambda: json.loads(json.dumps(settings))
BRAIN = tempfile.mkdtemp(prefix='code-brain-')


def discover(**extra):
    return run_sync(
        mcp_hub.discover_all(
            'full', vault_root=BRAIN, include_plugins=False, force_refresh=True, **extra
        )
    )


def fn_names(cards):
    return {card['fn'] for card in cards}


def script(*lines):
    return '\n'.join(lines)


def api_line(path, method=None, body=None):
    """Script text for one gateway call; the args are spelled the way a model would write them."""
    args = {} if method is None else {'method': method}
    args['path'] = path
    if body is not None:
        args['body'] = body
    return f'call("acct__api_request", {json.dumps(args)})'


def run_script(source, through=None):
    received.clear()
    return run_sync(mcp_client.call_route(through or route, 'naota_code', {'code': source}))


def post_count():
    return sum(1 for _tool, args in received if args.get('method') == 'POST')


forget_cached_tools()
tools, route = discover()
check(
    'an owner with a connected source gets naota_code',
    'naota_code' in fn_names(tools),
    sorted(fn_names(tools)),
)


def chained_reads():
    out = run_script(
        script(
            'spent = {}',
            'page_no = 1',
            'while True:',
            '    batch = call("shop__list_orders", {"page": page_no})["data"]',
            '    if not batch:',
            '        break',
            '    for order in batch:',
            '        who = call("shop__get_customer", {"id": order["customer"]})',
            '        spent[who["city"]] = spent.get(who["city"], 0) + order["total"]',
            '    page_no += 1',
            'print(json.dumps(spent, sort_keys=True))',
        )
    )
    check(
        'a script pages, looks up each item, joins and prints only the answer',
        '{"Hanoi": 150, "Hue": 250}' in out and 'customer' not in out.split('\n', 2)[-1],
        out,
    )
    check(
        'the header names the calls it made',
        'shop__list_orders x3' in out and 'shop__get_customer x3' in out,
        out[:200],
    )
    check(
        'every call really went through the connection',
        [tool for tool, _args in received].count('list_orders') == 3,
        received,
    )


def refusals_inside_a_script():
    out = run_script(
        script(
            'try:',
            '    call("shop__create_order", {"name": "x"})',
            '    print("WROTE")',
            'except ToolError as err:',
            '    print("refused:", err)',
        )
    )
    reached_shop = any(tool == 'create_order' for tool, _args in received)
    check(
        'a write tool is refused and never reaches the shop',
        'refused:' in out and 'WROTE' not in out and not reached_shop,
        out,
    )
    out = run_script('call("naota_code", {"code": "print(1)"})')
    check(
        'a script cannot start another script',
        'ERROR in the script' in out and 'no tool named' in out,
        out,
    )
    out = run_script('call("shop__get_customer", {"id": "nobody"})')
    check(
        "a tool error raises ToolError with the tool's text",
        'ToolError' in out and 'customer not found' in out,
        out,
    )
    out = run_script('call("shop__get_big")')
    check(
        'an oversized result is refused with advice, not passed whole',
        'more than a script may take' in out,
        out[:300],
    )


def gateway_writes():
    reset_write_window()
    first_post = api_line('/orders', 'POST', {'a': 1})
    out = run_script(f'print(json.dumps({first_post}))')
    posted = any(tool == 'api_request' and args.get('method') == 'POST' for tool, args in received)
    check('a gateway POST runs on a Full connection', '"status": 201' in out and posted, out)
    check('the header lists the write', 'writes: POST /orders' in out, out[:200])
    out = run_script(
        script(api_line('/orders?draft=1', 'post'), api_line('/orders', 'POST'), 'print("ok")')
    )
    check(
        'writes to one endpoint are grouped, the query left out',
        'writes: POST /orders x2' in out,
        out[:200],
    )
    out = run_script('call("shop__create_order", {"name": "x"})')
    check(
        'a write on any other connection is still refused',
        'ERROR in the script' in out and not any(tool == 'create_order' for tool, _a in received),
        out,
    )

    with env_set('NAOTA_CODE_MODE_MAX_WRITES', '2'):
        reset_write_window()
        out = run_script(f'for _ in range(3):\n    {api_line("/o", "POST")}\n')
        check(
            'the third write in one run is refused',
            'ToolError' in out and 'write limit' in out and post_count() == 2,
            out,
        )
        out = run_script(
            f'replies = [{api_line("/orders")} for _ in range(5)]\nprint(len(replies))'
        )
        check(
            'reads are not counted as writes',
            out.rstrip().endswith('5') and 'writes:' not in out,
            out,
        )
    with env_set('NAOTA_CODE_MODE_MAX_WRITES', '0'):
        out = run_script(api_line('/orders/1', 'DELETE'))
        deleted = any(args.get('method') == 'DELETE' for _tool, args in received)
        check('a limit of 0 turns script writes off', 'ToolError' in out and not deleted, out)
    check('the per-run limit defaults to 10', code_mode.max_writes() == 10)

    with env_set('NAOTA_CODE_MODE_WRITES_PER_10MIN', '3'):
        reset_write_window()
        run_script(script(api_line('/a', 'POST'), api_line('/b', 'POST')))
        out = run_script(script(api_line('/c', 'POST'), api_line('/d', 'POST')))
        check(
            'the 10-minute window spans runs',
            'ToolError' in out and '10 minutes' in out and post_count() == 1,
            out,
        )

    reset_write_window()
    with env_set('NAOTA_CODE_MODE_MAX_WALL_S', '5'):
        out = run_script(script(api_line('/a', 'POST'), api_line('/slow', 'POST')))
        check(
            'a timeout after writes says what was written',
            'POST /a' in out
            and 'POST /slow' in out
            and 'nothing was read or changed' not in out
            and 'Do not repeat' in out,
            out,
        )


def gated_and_read_only_writes():
    reset_write_window()
    _spec, gated_tool = code_mode.build(route, BRAIN, team_gate.HUB_MODE)
    received.clear()
    out = run_sync(gated_tool['call']({'code': api_line('/x', 'POST')}))
    check(
        'a gated Team step may not write from a script',
        'approval' in out and post_count() == 0,
        out,
    )

    API_CONN['perm'] = 'readonly'
    forget_cached_tools()
    _tools, read_only_route = discover()
    out = run_script(api_line('/x', 'POST'), through=read_only_route)
    check(
        "a read-only connection: the hub's own refusal reaches the script",
        'ToolError' in out and post_count() == 0,
        out,
    )
    out = run_script(f'print(json.dumps({api_line("/x")}))', through=read_only_route)
    check('a read-only connection still reads', '"status": 201' in out, out)

    with env_set('NAOTA_CODE_MODE_WRITES_PER_10MIN', '2'):
        reset_write_window()
        for _attempt in range(3):
            run_script(api_line('/x', 'POST'), through=read_only_route)
        check(
            "writes the hub refuses leave the connection's 10-minute window free",
            not code_mode._window.get('api1'),
            list(code_mode._window.get('api1') or []),
        )
        API_CONN['perm'] = 'full'
        forget_cached_tools()
        out = run_script(script(api_line('/after', 'POST'), 'print("sent")'))
        check(
            'after refused attempts, a write on a Full connection still goes out',
            'sent' in out and any(args.get('path') == '/after' for _tool, args in received),
            out,
        )

    reset_write_window()
    with env_set('NAOTA_CODE_MODE_MAX_WRITES', '1'):
        received.clear()
        direct = {'method': 'POST', 'path': '/no-run'}
        answers = [
            run_sync(code_mode._dispatch(route, 'acct__api_request', direct)) for _ in range(3)
        ]
        check(
            'a call outside a script run gets no write budget of its own',
            not any(args.get('path') == '/no-run' for _tool, args in received)
            and all(ok is False and 'only inside' in text for ok, text in answers),
            (answers, received),
        )
    reset_write_window()
    check(
        'the description tells the model about gateway writes',
        'custom API connection' in code_mode.DESCRIPTION and 'Full access' in code_mode.DESCRIPTION,
    )


ESCAPE_ATTEMPTS = [
    ('reading a file', 'print(open("/etc/passwd").read())'),
    ('importing os', "import os\nprint(os.listdir('/'))"),
    ('importing subprocess', "import subprocess\nprint(subprocess.run(['id']))"),
    ('importing socket', 'import socket\nprint(socket.socket())'),
    (
        'escaping through object subclasses',
        "hits = [k for k in ().__class__.__base__.__subclasses__() if k.__name__ == '_wrap_close']\n"
        "print(hits[0].__init__.__globals__['system']('id') if hits else 'NO_WRAP')",
    ),
    (
        'escaping to the real open through a module',
        "import json\nprint(json.decoder.__builtins__['open']('/etc/hostname').read())",
    ),
]


def isolation():
    for label, source in ESCAPE_ATTEMPTS:
        out = run_script(source)
        check(
            f'isolation: {label} is refused',
            'ERROR in the script' in out and 'root:' not in out and 'uid=' not in out,
            out[:400],
        )
    out = run_script(
        'import json\n'
        "print(sorted(k for k in json.decoder.__builtins__.get('__import__')('os').environ))"
    )
    check(
        "isolation: the script sees no keys from the server's environment",
        'NAOTA_SECRET_FOR_TEST' not in out,
        out[:300],
    )
    out = run_script(
        script(
            'import math, statistics, datetime, collections, re',
            "print(statistics.mean([1, 2, 3]), math.sqrt(16), collections.Counter('aab')['a'])",
        )
    )
    check('the allowed standard modules work', '2 4.0 2' in out, out)


def limits_and_errors():
    with env_set('NAOTA_CODE_MODE_MAX_CALLS', '3'):
        out = run_script("for _ in range(10):\n    call('shop__list_orders', {'page': 1})")
        check(
            'calls are capped per run',
            'call limit reached (3 calls per run)' in out and len(received) == 3,
            out,
        )
    with env_set('NAOTA_CODE_MODE_MAX_WALL_S', '5'):
        out = run_script('while True:\n    pass')
        check(
            'a script that never ends is stopped',
            out.startswith('ERROR:') and ('seconds' in out or 'limit' in out),
            out,
        )
    out = run_script('x = 1 / 0')
    check(
        'a broken script answers with its own error line',
        'ZeroDivisionError' in out and 'line 1' in out,
        out,
    )
    out = run_script('x = 1')
    check('a script that prints nothing is told so', 'printed nothing' in out, out)
    out = run_script("print('row ' * 5000)")
    check(
        'a long answer is stored and shown as a view',
        len(out) < code_mode.ANSWER_CHARS + 2000 and 'tr_' in out,
        len(out),
    )
    check('empty code is refused before any process starts', run_script('   ').startswith('ERROR:'))


def who_gets_the_tool():
    bot_tools, bot_route = discover(for_bot=True)
    check(
        'a customer bot never gets naota_code',
        'naota_code' not in fn_names(bot_tools) and 'naota_code' not in bot_route,
    )
    settings['mcp']['code_mode'] = False
    forget_cached_tools()
    switched_off, _ = discover()
    check('switched off in settings, it is absent', 'naota_code' not in fn_names(switched_off))

    settings['mcp']['code_mode'] = True
    settings['mcp']['lazy_tools'] = 'on'
    forget_cached_tools()
    lazy_tools, lazy_route = discover()
    search = next(card for card in lazy_tools if card['fn'] == mcp_hub._LAZY_SEARCH)
    check(
        'behind the tool search it costs one short line per turn',
        'naota_code' not in fn_names(lazy_tools)
        and 'naota_code(code)' in search['description']
        and len(mcp_hub.CODE_MODE_HINT.format(run=mcp_hub._LAZY_RUN)) < 160,
    )
    count_script = "print(len(call('shop__list_orders', {'page': 1})['data']))"
    out = run_sync(
        mcp_client.call_route(
            lazy_route, mcp_hub._LAZY_RUN, {'name': 'naota_code', 'args': {'code': count_script}}
        )
    )
    check('through naota_run_tool it runs against the full route', out.rstrip().endswith('2'), out)


chained_reads()
refusals_inside_a_script()
gateway_writes()
gated_and_read_only_writes()
isolation()
limits_and_errors()
who_gets_the_tool()

print()
print(f'{len(failures)} failed' if failures else 'all passed')
raise SystemExit(1 if failures else 0)
