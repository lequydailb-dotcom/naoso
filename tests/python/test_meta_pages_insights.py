"""fb_page_insights reads Page and post statistics with the Page token.

    python tests/run.py meta_pages_insights      (offline, the Graph API is faked)

What is pinned down: the tool is read only. Page insights take a period and a since/until window
(28 days by default, 90 at most). Post insights are lifetime, and the Page is worked out from the
post id. When Facebook refuses one metric, the rest are fetched one at a time and the refused one
is named. A permission error explains how to grant read_insights. Metric names are validated
before any call, and no Page token ever appears in the answer.
"""

from _paths import ROOT  # noqa: E402  (also puts server/ on sys.path)

import asyncio
import importlib.util
import json
import os
import sys
import tempfile
from datetime import date, timedelta

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-fbinsights-'))
try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

PLUGIN_DIR = ROOT / 'system' / 'plugins' / 'meta-pages-graph'
PERMISSION_FLAG = '*perm*'

failed = []


def check(label, passed, detail=''):
    note = f'  [{detail}]' if detail and not passed else ''
    print(f'{"ok   " if passed else "FAIL "}{label}{note}')
    if not passed:
        failed.append(label)


def load_plugin():
    spec = importlib.util.spec_from_file_location(
        'meta_pages_insights_test', str(PLUGIN_DIR / 'plugin.py')
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Registry:
    def __init__(self):
        self.tools = {}

    def register_tool(
        self, name, description, handler, schema=None, min_mode='readonly', check_fn=None, **extra
    ):
        self.tools[name] = {'min_mode': min_mode, 'description': description, 'schema': schema}


plugin = load_plugin()
registry = Registry()
plugin.register(registry)
insights_tool = registry.tools.get('fb_page_insights', {})
check('registered, read only', insights_tool.get('min_mode') == 'readonly')
manifest = (PLUGIN_DIR / 'plugin.yaml').read_text(encoding='utf-8')
check('listed in plugin.yaml', '  - fb_page_insights' in manifest)

graph_calls = []
refused = set()
ACCOUNTS = {
    'data': [
        {'id': 'P1', 'name': 'Shop A', 'access_token': 'PTOKA'},
        {'id': 'P2', 'name': 'Shop B', 'access_token': 'PTOKB'},
    ]
}


def graph_error(code, message):
    return {'error': {'message': message, 'code': code}}


def metric_rows(names, period):
    sample = [{'end_time': '2026-11-26T08:00:00+0000', 'value': 7}]
    return {
        'data': [{'name': n, 'period': period, 'title': n.upper(), 'values': sample} for n in names]
    }


async def user_token():
    return 'USERTOK'


async def graph_get(path, params, token):
    graph_calls.append((path, dict(params or {}), token))
    if path == 'me/accounts':
        return ACCOUNTS
    if not path.endswith('/insights'):
        return {'data': []}
    asked = str(params.get('metric') or '').split(',')
    if not refused.intersection(asked):
        return metric_rows(asked, params.get('period'))
    if PERMISSION_FLAG in refused:
        return graph_error(10, "(#10) This endpoint requires the 'read_insights' permission")
    return graph_error(100, '(#100) The value must be a valid insights metric')


plugin._token = user_token
plugin._get = graph_get


def ask(args):
    """Run the tool once, starting from an empty call log."""
    graph_calls.clear()
    return asyncio.run(plugin._insights(args, None))


def insight_calls():
    return [call for call in graph_calls if call[0].endswith('/insights')]


answer = json.loads(ask({'page': 'Shop A'}))
calls = insight_calls()
check(
    'Page insights: one call with the default metrics and the Page token',
    len(calls) == 1
    and calls[0][::2] == ('P1/insights', 'PTOKA')
    and calls[0][1]['metric'] == ','.join(plugin.PAGE_METRICS),
    calls,
)
today = date.today()
window = (answer['period'], answer['since'], answer['until'])
check(
    'default: daily, the last 28 days',
    window == ('day', (today - timedelta(days=28)).isoformat(), today.isoformat()),
    answer,
)
check(
    'rows carry metric, period and values',
    answer['metrics'][0]['values'][0]['value'] == 7 and answer['page']['name'] == 'Shop A',
)
check('no Page token in the answer', 'PTOKA' not in json.dumps(answer))

json.loads(ask({'post_id': 'P2_99'}))
calls = insight_calls()
lifetime = {'period': 'lifetime', 'metric': ','.join(plugin.POST_METRICS)}
check(
    'post insights: Page found from the post id, lifetime, post metrics',
    bool(calls) and calls[0] == ('P2_99/insights', lifetime, 'PTOKB'),
    calls,
)

refused.clear()
refused.add('page_follows')
answer = json.loads(ask({'page_id': 'P1'}))
kept = [name for name in plugin.PAGE_METRICS if name != 'page_follows']
check(
    'a refused metric: the others still come back, the refused one is named',
    [row['metric'] for row in answer['metrics']] == kept
    and answer.get('refused_metrics') == ['page_follows']
    and answer.get('note'),
    answer,
)

refused.clear()
refused.update({PERMISSION_FLAG, *plugin.PAGE_METRICS})
denied = ask({'page_id': 'P1'})
check(
    'no permission: an error that says how to grant read_insights',
    denied.startswith('ERROR') and 'read_insights' in denied and 'Read post insights' in denied,
    denied,
)
refused.clear()


def is_error(args):
    return ask(args).startswith('ERROR')


custom = json.loads(ask({'page_id': 'P1', 'metrics': ['page_fans_country']}))
check('custom metrics are used', custom['metrics'][0]['metric'] == 'page_fans_country')
check(
    'an invalid metric name is refused before any call',
    is_error({'page_id': 'P1', 'metrics': ['x;drop']}) and not graph_calls,
)
check(
    'more than 90 days is refused',
    is_error({'page_id': 'P1', 'since': '2026-01-01', 'until': '2026-06-01'}),
)
check('a bad date is refused', is_error({'page_id': 'P1', 'since': '26/11/2026'}))
check('a bad period is refused', is_error({'page_id': 'P1', 'period': 'month'}))
check('several Pages and none named: asks which', is_error({}))

check('tool text is English (prompt rule)', 'Read INSIGHTS' in insights_tool['description'])
with open(__file__, encoding='utf-8') as handle:
    check('no em dash in this file', chr(0x2014) not in handle.read())

if failed:
    print(f'\n{len(failed)} FAIL')
    sys.exit(1)
print('\nPASS')
