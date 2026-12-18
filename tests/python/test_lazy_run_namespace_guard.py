"""`naota_run_tool` must never quietly send a qualified call (`namespace__tool`) to a
different connector.

A bare tool name that matches exactly one connector may still be routed
automatically. A qualified name, though, says which connector the model meant;
if that one is absent the call must fail with a hint, not land on another shop
that happens to offer a tool of the same name.

python tests/python/test_lazy_run_namespace_guard.py
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ns-guard-')
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402

failed_labels = []
dispatched = []  # (qualified tool name, args) for every call that reached a connector


def verify(label, passed, detail=''):
    suffix = f'  [{str(detail)[:200]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed_labels.append(label)


async def recording_call_route(route, name, args):
    entry = route[name]
    if 'call' in entry:
        return await entry['call'](args)
    dispatched.append((name, dict(args)))
    return f'ran:{name}'


mcp_client.call_route = recording_call_route


def pool_tool(namespace, label, tool, description):
    return {
        'fn': f'{namespace}__{tool}',
        'name': tool,
        'namespace': namespace,
        'label': label,
        'description': description,
        'schema': {'type': 'object', 'properties': {}},
    }


def http_route(tool, url):
    return {'tool': tool, 'spec': {'transport': 'http', 'url': url}}


# Two connectors are present: Shop B and Zalo. There is no Shop A.
tool_pool = [
    pool_tool('shop-b', 'Shop B', 'list_orders', 'List orders for Shop B'),
    pool_tool('zalo-main', 'Zalo Main', 'zalo_get_history', 'Get Zalo history'),
]
full_route = {
    'shop-b__list_orders': http_route('list_orders', 'http://invalid/b'),
    'zalo-main__zalo_get_history': http_route('zalo_get_history', 'http://invalid/z'),
}
_tools, lazy_route = mcp_hub._lazy_tools_and_route([], {}, tool_pool, full_route, top_k=10)
run_tool = lazy_route['naota_run_tool']['call']


def run(name, args):
    return asyncio.run(run_tool({'name': name, 'args': args}))


# A bare name with a single match ----------------------------------------------
reply = run('zalo_get_history', {'limit': 5})
verify(
    'bare name with unique match still auto-routes',
    reply == 'ran:zalo-main__zalo_get_history',
    reply,
)
verify(
    'bare name dispatched to zalo-main',
    dispatched == [('zalo-main__zalo_get_history', {'limit': 5})],
    dispatched,
)

# A qualified name whose connector is absent ------------------------------------
dispatched.clear()
reply = run('shop-a__list_orders', {'day': 'today'})
verify('qualified missing name returns ERROR', reply.startswith('ERROR:'), reply)
verify('qualified missing name suggests available copy', 'shop-b__list_orders' in reply, reply)
verify('qualified missing name never calls other connector', dispatched == [], dispatched)

# The exact qualified name -------------------------------------------------------
reply = run('shop-b__list_orders', {'day': 'today'})
verify('exact qualified name runs normally', reply == 'ran:shop-b__list_orders', reply)
verify(
    'exact qualified name dispatched once',
    dispatched == [('shop-b__list_orders', {'day': 'today'})],
    dispatched,
)

print()
print('FAIL' if failed_labels else 'PASS', f'({len(failed_labels)} failed)')
raise SystemExit(1 if failed_labels else 0)
