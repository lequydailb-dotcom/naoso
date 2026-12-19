"""`naota_run_tool` must not silently reroute a qualified call (`namespace__tool`) to some other
connector.

A bare tool name that only one connector offers can still be routed on its own. A qualified name,
on the other hand, tells which connector the model wanted; when that connector is missing the call
has to fail with a hint instead of landing on another shop that happens to have a tool by the same
name.

python tests/python/test_lazy_run_namespace_guard.py
"""

import _paths  # noqa: F401  (puts server/ on sys.path before the server imports below)
import asyncio
import os
import sys
import tempfile

os.environ['NAOTA_STATE_DIR'] = tempfile.mkdtemp(prefix='naota-ns-guard-')
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

import mcp_client  # noqa: E402
import mcp_hub  # noqa: E402

failures = []
# Every call that actually reached a connector, as (qualified tool name, args).
DISPATCHED = []


def verify(label, passed, detail=''):
    suffix = f'  [{str(detail)[:200]}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failures.append(label)


async def record_dispatch(route, name, args):
    entry = route[name]
    if 'call' in entry:
        return await entry['call'](args)
    DISPATCHED.append((name, dict(args)))
    return f'ran:{name}'


mcp_client.call_route = record_dispatch


def pool_entry(namespace, label, tool, description):
    return {
        'fn': f'{namespace}__{tool}',
        'name': tool,
        'namespace': namespace,
        'label': label,
        'description': description,
        'schema': {'type': 'object', 'properties': {}},
    }


# Only Shop B and Zalo are connected; Shop A is not there at all.
CONNECTED = (
    ('shop-b', 'Shop B', 'list_orders', 'List orders for Shop B', 'http://invalid/b'),
    ('zalo-main', 'Zalo Main', 'zalo_get_history', 'Get Zalo history', 'http://invalid/z'),
)
tool_pool = []
full_route = {}
for namespace, label, tool, description, url in CONNECTED:
    tool_pool.append(pool_entry(namespace, label, tool, description))
    full_route[f'{namespace}__{tool}'] = {'tool': tool, 'spec': {'transport': 'http', 'url': url}}
_tools, lazy_route = mcp_hub._lazy_tools_and_route([], {}, tool_pool, full_route, top_k=10)
run_tool = lazy_route['naota_run_tool']['call']


def run(name, args):
    return asyncio.run(run_tool({'name': name, 'args': args}))


# A bare name that only one connector has -------------------------------------
reply = run('zalo_get_history', {'limit': 5})
verify(
    'bare name with unique match still auto-routes',
    reply == 'ran:zalo-main__zalo_get_history',
    reply,
)
verify(
    'bare name dispatched to zalo-main',
    DISPATCHED == [('zalo-main__zalo_get_history', {'limit': 5})],
    DISPATCHED,
)

# A qualified name for a connector that is not there ---------------------------
DISPATCHED.clear()
reply = run('shop-a__list_orders', {'day': 'today'})
verify('qualified missing name returns ERROR', reply.startswith('ERROR:'), reply)
verify('qualified missing name suggests available copy', 'shop-b__list_orders' in reply, reply)
verify('qualified missing name never calls other connector', DISPATCHED == [], DISPATCHED)

# The qualified name of a connector that is there ------------------------------
reply = run('shop-b__list_orders', {'day': 'today'})
verify('exact qualified name runs normally', reply == 'ran:shop-b__list_orders', reply)
verify(
    'exact qualified name dispatched once',
    DISPATCHED == [('shop-b__list_orders', {'day': 'today'})],
    DISPATCHED,
)

print()
print('FAIL' if failures else 'PASS', f'({len(failures)} failed)')
raise SystemExit(1 if failures else 0)
