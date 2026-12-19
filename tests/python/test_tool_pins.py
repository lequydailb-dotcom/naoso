"""Pinned tools: what a brain actually uses is offered without a search round (tool_pins.py,
10/11/2026).

    python tests/run.py tool_pins

Locked down here:
1. Counting is free during a call (memory only) and outlives a restart through one small file.
2. A tool is pinned after enough recent calls AND a real share of them. It stays pinned until it
   drops well below that bar, loses weight on every day without a call, and never breaks the
   size bounds.
3. A brain's list changes at most once a day and keeps its order, so the start of the prompt
   stays stable.
4. In the hub a pinned tool is listed directly and called with no search, still wrapped by the
   permission layer. A pin the current level lacks is just not listed. An owner's brain and its
   customer bot keep separate lists, and the cache key follows the pins. The Naota Gate (an
   outside AI) gets no pins and its calls are not counted, while every tool still works through
   the search.
5. The limit is one knob of Naota Core's loop: the rule adds a place when a tool is waiting, the
   owner turns pinning off with 0, and no rule turns it back on.

No network, no engine.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401
import asyncio
import json
import os
import tempfile
import time

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-tool-pins-'))
os.environ['NAOTA_AUTO_BACKGROUND_PAUSED'] = '1'

import config  # noqa: E402
import core_loop as cl  # noqa: E402
import job_scorecard as sc  # noqa: E402
import mcp_hub  # noqa: E402
import tool_pins as tp  # noqa: E402

failed = []


def check(label, passed, info=''):
    tail = ('  ' + str(info)) if info and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + tail)
    if not passed:
        failed.append(label)


DAY = 86400
# an hour past midnight, so "the same day" can only mean one thing
T0 = (int(time.time()) // DAY) * DAY + 3600
BRAIN = '/tmp/brains/Minh Quy'
K = tp.key(BRAIN)


def call_many(key, counts, size, **kw):
    for fn, times in counts:
        for _ in range(times):
            tp.note_run(key, fn, size, **kw)


def forget_memory():
    """What a server restart does to the in-memory state."""
    tp._loaded[0] = False
    tp._state.update({'limit': tp.LIMIT_DEFAULT, 'brains': {}})


def brain_state():
    return tp._state['brains'][K]


# --- 1. keys and counting
tp.reset_for_tests()
check('without a brain there is no counter', tp.key('') == '' and tp.key(None) == '')
check('one brain spelled two ways shares a counter', tp.key(BRAIN + '/') == K)
check(
    'the customer bot of a brain counts separately',
    tp.key(BRAIN, bot=True) == K + tp.BOT_SUFFIX != K,
)
check(
    "the owner sees the brain's folder name",
    tp.brain_name(K) == 'Minh Quy' == tp.brain_name(K + tp.BOT_SUFFIX),
)
tp.note_run('', 'x__a', 100)
tp.note_search('')
check('a call without a brain is not counted', tp.status() == [])
check('an uncounted brain has no pins', tp.pinned(K) == () and tp.pinned('') == ())

# --- 2. the pure choice
sizes = dict.fromkeys('abcdefghij', 400)
runs = {'a': 40, 'b': 30, 'c': 20, 'd': 6, 'e': 4, 'f': 1}
pins, waiting = tp.pick(runs, sizes, [], 4)
check('the most used tools are pinned, strongest first', pins == ['a', 'b', 'c', 'd'], pins)
check(
    'a tool below the call bar is left out, and nothing waits if nothing else qualified',
    'e' not in pins and waiting == '',
)
pins, waiting = tp.pick(runs, sizes, [], 2)
check(
    'when every place is taken the next qualified tool waits',
    (pins, waiting) == (['a', 'b'], 'c'),
    (pins, waiting),
)
check('a limit of 0 pins nothing', tp.pick(runs, sizes, ['a'], 0) == ([], ''))
check('without calls there are no pins', tp.pick({}, sizes, ['a'], 4) == ([], ''))
check(
    'enough calls but too small a share does not earn a pin',
    tp.pick({'a': 500, 'b': 6}, sizes, [], 4)[0] == ['a'],
)

check(
    'a pinned tool may sink below the bar down to half of it and keep its place',
    tp.pick({'a': 40, 'b': 30, 'c': 20, 'd': 3}, sizes, ['d', 'a'], 4)[0][:2] == ['d', 'a'],
)
check(
    'below half the bar it is dropped',
    'd' not in tp.pick({'a': 40, 'b': 30, 'c': 20, 'd': 2}, sizes, ['d', 'a'], 4)[0],
)
check(
    'existing pins keep their order and new ones are appended',
    tp.pick(runs, sizes, ['c', 'a'], 4)[0] == ['c', 'a', 'b', 'd'],
)

oversized = dict(sizes, a=tp.MAX_TOOL_CHARS + 1)
check(
    'a tool with an oversized schema is never pinned',
    tp.pick(runs, oversized, [], 4)[0] == ['b', 'c', 'd'],
)
unknown_a = {name: size for name, size in sizes.items() if name != 'a'}
check('a tool whose size is unknown is never pinned', 'a' not in tp.pick(runs, unknown_a, [], 4)[0])
heavy = dict.fromkeys('abcd', 1800)
pins, waiting = tp.pick(runs, heavy, [], 4)
check(
    'all pins together fit in the character budget',
    sum(heavy[name] for name in pins) <= tp.BUDGET_CHARS and pins == ['a', 'b'],
    pins,
)
check("a tool shut out by the budget is not counted as 'waiting for a place'", waiting == '')

with_z = dict(sizes, z=400)
check(
    'when full, a tool with twice the calls of the weakest pin takes its place',
    tp.pick({'a': 40, 'b': 30, 'c': 10, 'z': 25}, with_z, ['a', 'b', 'c'], 3)[0] == ['a', 'b', 'z'],
)
pins, waiting = tp.pick({'a': 40, 'b': 30, 'c': 20, 'z': 25}, with_z, ['a', 'b', 'c'], 3)
check(
    'a tool only slightly ahead does not evict a pin, it waits',
    pins == ['a', 'b', 'c'] and waiting == 'z',
)
check(
    'a lower limit keeps the strongest pins',
    tp.pick(runs, sizes, ['d', 'c', 'b', 'a'], 2)[0] == ['b', 'a'],
)

# --- 3. tick: lists follow use, change at most daily, and outlive a restart
tp.reset_for_tests()
announced = []
tp.on_change = announced.append
call_many(
    K, [('zalo__list_join', 20), ('zalo__history', 14), ('pos__order', 6), ('rare__tool', 1)], 500
)
tp.note_search(K)
check('nothing is pinned until the loop has looked', tp.pinned(K) == ())
changes = tp.tick(now=T0)
check(
    'the first look pins what the brain uses most',
    tp.pinned(K) == ('zalo__list_join', 'zalo__history', 'pos__order') and len(changes) == 1,
    tp.pinned(K),
)
change = changes[0]
check(
    'the change names the brain and the tools that were added',
    change['brain'] == 'Minh Quy'
    and change['added'] == list(tp.pinned(K))
    and change['removed'] == []
    and not change['bot'],
)
check('the change is announced a single time', announced == changes)

call_many(K, [('ads__insights', 30)], 500, direct=False)
check(
    'a list never changes twice in one day',
    tp.tick(now=T0 + 3600) == [] and 'ads__insights' not in tp.pinned(K),
)
changes = tp.tick(now=T0 + DAY + 60)
check(
    'one day later the new habit is pinned behind the old pins',
    tp.pinned(K) == ('zalo__list_join', 'zalo__history', 'pos__order', 'ads__insights')
    and changes[0]['added'] == ['ads__insights'],
    tp.pinned(K),
)

state_file = tp._path()
check(
    'the tick writes the counts to disk, the call does not',
    state_file.is_file()
    and json.loads(state_file.read_text(encoding='utf-8'))['brains'][K]['pins']
    == list(tp.pinned(K)),
)
kept = tp.pinned(K)
forget_memory()
check('after a restart the pins are read back', tp.pinned(K) == kept)

report = tp.status()
check(
    'status shows the pins and the counters for each brain',
    len(report) == 1
    and report[0]['brain'] == 'Minh Quy'
    and report[0]['pinned'] == list(kept)
    and report[0]['searches'] > 0
    and report[0]['calls_after_search'] > 0
    and report[0]['audience'] == 'owner',
    report,
)

# A tool no one calls any more fades out by itself.
next_day = T0 + DAY + 60
for day in range(1, 40):
    call_many(K, [('zalo__list_join', 3)], 500, direct=True)
    tp.tick(now=next_day + day * DAY)
check(
    'tools that stop being called lose their pin over time',
    tp.pinned(K) == ('zalo__list_join',),
    tp.pinned(K),
)
check('calls to a pinned tool count as direct', tp.status()[0]['calls_direct'] > 0)

# A corrupt file only resets the counting.
state_file.write_text('{not json', encoding='utf-8')
forget_memory()
check(
    'a corrupt state file does not break a call',
    tp.pinned(K) == () and tp.note_run(K, 'a__b', 10) is None,
)

# --- 4. the hub: a pinned tool is listed directly and called without a search
calls = []


def wrapped(fn):
    async def call(args):
        calls.append((fn, args))
        return f'OK[{fn}]'

    return call


FIXTURE = [
    ('naota_read_file', 'naota', 'đọc file'),
    ('pos__pos_order', 'pos', 'Đơn hàng POS'),
    ('pos__pos_stock', 'pos', 'Tồn kho'),
    ('ads__ads_insights', 'ads', 'Hiệu suất quảng cáo'),
]


def fixture():
    tools, route = [], {}
    for fn, ns, desc in FIXTURE:
        name = fn.split('__', 1)[-1]
        tools.append(
            {
                'fn': fn,
                'server': ns,
                'name': name,
                'description': desc,
                'schema': {'type': 'object', 'properties': {'x': {'type': 'string'}}},
                'conn_id': 'c1',
                'connector_id': 'pos',
                'namespace': ns,
                'label': ns,
            }
        )
        if ns == 'naota':
            route[fn] = {'call': wrapped(fn)}
        else:
            route[fn] = {'call': wrapped(fn), 'conn': {'id': 'c1', 'namespace': ns}, 'tool': name}
    return tools, route


def lazy_setting(value):
    config.read_settings = lambda: {'mcp': {'lazy_tools': value}}  # type: ignore[assignment]


def names(tools):
    return [t['fn'] for t in tools]


def via_run(route, name, args=None):
    return asyncio.run(route[mcp_hub._LAZY_RUN]['call']({'name': name, 'args': args or {}}))


def via_search(route, query):
    return asyncio.run(route[mcp_hub._LAZY_SEARCH]['call']({'query': query}))


META = [mcp_hub._LAZY_SEARCH, mcp_hub._LAZY_RUN]
lazy_setting(True)
tp.reset_for_tests()
tools, route = fixture()
listed, lazy_route = mcp_hub._apply_lazy(tools, route, pins_key=K, pins=())
check(
    'with no pins the lazy tier is unchanged: core tools plus the two meta tools',
    names(listed) == ['naota_read_file'] + META,
    names(listed),
)

result = via_run(lazy_route, 'pos__pos_order', {'x': '1'})
via_search(lazy_route, 'đơn hàng')
row = tp.status()[0]
check(
    'a tool found by search and run is counted, together with its size',
    result == 'OK[pos__pos_order]'
    and (row['calls_after_search'], row['searches']) == (1, 1)
    and brain_state()['sizes']['pos__pos_order'] == mcp_hub._tool_chars(tools[1]),
    row,
)
via_run(lazy_route, 'naota_read_file')
via_run(lazy_route, 'no__such')
check(
    'core tools and unknown names called through run are not counted',
    tp.status()[0]['calls_after_search'] == 1,
)

_, anonymous = mcp_hub._apply_lazy(tools, route)
via_run(anonymous, 'pos__pos_stock')
via_search(anonymous, 'tồn kho')
row = tp.status()[0]
check(
    'a caller that does not name a brain counts nothing',
    row['calls_after_search'] == 1 and tp.status()[0]['searches'] == 1,
)

pins = ('pos__pos_order', 'gone__tool')
listed, lazy_route = mcp_hub._apply_lazy(tools, route, pins_key=K, pins=pins)
check(
    'a pinned tool is listed directly, after the core tools and before the meta tools',
    names(listed) == ['naota_read_file', 'pos__pos_order'] + META,
    names(listed),
)
check(
    'a pin missing from this list (other permission level, source removed) is just not listed',
    'gone__tool' not in names(listed) and 'gone__tool' not in lazy_route,
)
calls.clear()
pinned_entry = lazy_route['pos__pos_order']
result = asyncio.run(pinned_entry['call']({'x': '2'}))
check(
    'a direct call uses the same wrapped call, with no search',
    result == 'OK[pos__pos_order]' and calls == [('pos__pos_order', {'x': '2'})],
)
check(
    'the route entry keeps what the permission layer looks at',
    pinned_entry['conn']['namespace'] == 'pos' and pinned_entry['tool'] == 'pos_order',
)
check('the direct call counts as one saved search round', tp.status()[0]['calls_direct'] == 1)
check(
    'the pinned tool can still be searched and run as before',
    'pos__pos_order' in via_search(lazy_route, 'đơn hàng POS')
    and via_run(lazy_route, 'pos__pos_order') == 'OK[pos__pos_order]',
)
check(
    'the original route is left untouched',
    route['pos__pos_order']['call'] is not pinned_entry['call'],
)

fat_tools, fat_route = fixture()
fat_tools[1] = dict(fat_tools[1], description='x' * (tp.MAX_TOOL_CHARS + 1))
listed, _ = mcp_hub._apply_lazy(
    fat_tools, fat_route, pins_key=K, pins=('pos__pos_order', 'pos__pos_stock')
)
check(
    'a pin whose description outgrew the bound is hidden, the next pin still shows',
    names(listed) == ['naota_read_file', 'pos__pos_stock'] + META,
)
wide_tools, wide_route = fixture()
three = ('pos__pos_order', 'pos__pos_stock', 'ads__ads_insights')
for i in (1, 2, 3):
    wide_tools[i] = dict(wide_tools[i], description='y' * 1900)
listed, _ = mcp_hub._apply_lazy(wide_tools, wide_route, pins_key=K, pins=three)
shown = [t for t in listed if t['fn'] in three]
check(
    'the pins in one request never go over the character budget',
    len(shown) == 2 and sum(mcp_hub._tool_chars(t) for t in shown) <= tp.BUDGET_CHARS,
)

lazy_setting('off')
listed, lazy_route = mcp_hub._apply_lazy(tools, route, pins_key=K, pins=pins)
check(
    'with the lazy tier off nothing changes, since every tool is listed anyway',
    listed is tools and lazy_route is route,
)

# The full path once on a real (empty) brain: count via run, let the loop look, list again.
lazy_setting(True)
tp.reset_for_tests()
vault = tempfile.mkdtemp(prefix='naota-pins-brain-')


async def full_path():
    first, first_route = await mcp_hub.discover_all('full', vault_root=vault)
    for _ in range(6):
        await first_route[mcp_hub._LAZY_RUN]['call']({'name': 'naota_connections', 'args': {}})
    tp.tick()
    again, again_route = await mcp_hub.discover_all('full', vault_root=vault)
    bot, _bot_route = await mcp_hub.discover_all('full', vault_root=vault, for_bot=True)
    return names(first), names(again), names(bot), again_route


f1, f2, f3, r2 = asyncio.run(full_path())
check(
    'a tool the brain keeps using is listed directly on the next turn, no cache wait',
    'naota_connections' not in f1 and 'naota_connections' in f2 and 'naota_connections' in r2,
    (f1, f2),
)
check(
    'core tools still lead and the meta tools still close the list',
    f2[: len(f1) - 2] == f1[:-2] and f2[-2:] == META,
    f2,
)
check("the brain's customer bot keeps a list of its own", 'naota_connections' not in f3, f3)

# The Naota Gate: an outside AI used to receive the brain's pins, so claude.ai showed one Zalo
# account's tools (zalo-<account>__zalo_send_message...) beside the system's. The Gate now has
# no pins and its calls leave the brain's counter alone; every tool is still reachable by search.
vault_key = tp.key(vault)
GATE = {'source': 'Claude', 'base_url': 'https://naota.example'}


def connection_runs():
    counts = (tp._state['brains'].get(vault_key) or {}).get('runs') or {}
    return float(counts.get('naota_connections', 0.0))


def rpc(rid, method, params=None, gate=None):
    message = {'jsonrpc': '2.0', 'id': rid, 'method': method}
    if params is not None:
        message['params'] = params
    extra = {'gate': gate} if gate else {}
    return mcp_hub._handle_one(message, 'full', vault_root=vault, **extra)


async def gate_path():
    plain, plain_route = await mcp_hub.discover_all('full', vault_root=vault, use_pins=False)
    gate_list = await rpc(1, 'tools/list', gate=GATE)
    owner_list = await rpc(2, 'tools/list')
    start = connection_runs()
    run_args = {'name': mcp_hub._LAZY_RUN, 'arguments': {'name': 'naota_connections', 'args': {}}}
    ran = await rpc(3, 'tools/call', run_args, gate=GATE)
    after_gate = connection_runs()
    await r2[mcp_hub._LAZY_RUN]['call']({'name': 'naota_connections', 'args': {}})
    return (
        names(plain),
        plain_route,
        [t['name'] for t in gate_list['result']['tools']],
        [t['name'] for t in owner_list['result']['tools']],
        ran,
        start,
        after_gate,
        connection_runs(),
    )


plain, plain_route, gate_names, owner_names, ran, n0, n1, n2 = asyncio.run(gate_path())
check(
    'without pins the list is the bare lazy tier: core tools then the two meta tools',
    'naota_connections' not in plain and 'naota_connections' not in plain_route and plain == f1,
    (plain, f1),
)
check(
    "the Gate lists none of the brain's pins, yet its own chat tools and the search are there",
    'naota_connections' not in gate_names
    and 'naota_chat_send' in gate_names
    and all(meta in gate_names for meta in META),
    gate_names,
)
check("the owner's own list still has the pin", 'naota_connections' in owner_names, owner_names)
check(
    'through the Gate the tool still runs via search and run',
    ran['result'].get('isError') is False
    and 'ERROR' not in ran['result']['content'][0]['text'][:40],
    ran,
)
check(
    "Gate calls do not count toward the brain's pins, the owner's call still does",
    n1 == n0 and n2 == n0 + 1,
    (n0, n1, n2),
)

hub_src = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
discover_src = hub_src.split('async def discover_all(', 1)[1].split('\ndef _stale_servable(', 1)[0]
# the cache key and the lazy call run over several lines, so squash all whitespace to one space
discover_src = ' '.join(discover_src.split())
check(
    'discover_all keys its cache on the pins, keeping the session id last',
    "pins, str(coding_session or ''), )" in discover_src
    and 'tool_pins.key(vault_root, bot=for_bot)' in discover_src,
)
check(
    'discover_all gives the lazy tier the same pins',
    'pins_key=pins_key, pins=pins, )' in discover_src,
)

# --- 5. the limit is a knob of Naota Core's loop
sc.reset_for_tests()
cl.reset_for_tests()
tp.reset_for_tests()
tp.on_change = None
knob = cl.register(
    cl.Knob(
        id='tools.pin_limit',
        title_vi='Số công cụ ghim sẵn tối đa mỗi brain',
        title_en='Tools one brain may pin',
        lo=tp.LIMIT_LO,
        hi=tp.LIMIT_HI,
        default=tp.LIMIT_DEFAULT,
        read=tp.limit,
        write=tp.set_limit,
        rule=tp.limit_rule,
    )
)


def proposed(limit):
    return (tp.limit_rule(limit) or (0,))[0]


def after_days(limit, days):
    tp.set_limit(limit)
    tp.tick(now=T0 + days * DAY)


check('the limit begins at its default', tp.limit() == tp.LIMIT_DEFAULT == 4)
call_many(K, [(f'src__tool{i}', n) for i, n in enumerate((40, 30, 20, 15, 12, 10))], 300)
tp.tick(now=T0)
check(
    'a brain pins up to the limit and the next qualified tool waits',
    len(tp.pinned(K)) == 4 and brain_state()['waiting'] == 'src__tool4',
    tp.pinned(K),
)
check('with a tool waiting, the rule asks for one more place', proposed(4) == 5)
moved = cl.tick(now=T0)
check(
    'the rule grants one more place and says why',
    tp.limit() == 5
    and len(moved) == 1
    and all(word in moved[0]['why'] for word in ('src__tool4', 'Minh Quy')),
    moved,
)
tp.tick(now=T0 + 600)
check(
    'the extra place is filled on the next look, not a day later',
    tp.pinned(K)[-1] == 'src__tool4' and len(tp.pinned(K)) == 5,
)

owner_move = cl.change('tools.pin_limit', 0, 'owner', 'chủ bảo đừng ghim')
check(
    'the owner turns pinning off with 0, immediately',
    owner_move and tp.limit() == 0 and tp.pinned(K) == (),
)
check('at 0 the rule suggests nothing', tp.limit_rule(0) is None)
check(
    'for a month no rule moves a knob the owner set',
    cl.tick(now=time.time() + 5 * cl.COOLDOWN_S) == []
    and tp.limit() == 0
    and cl._held['tools.pin_limit'] > time.time() + cl.HOLD_AFTER_OWNER_S - 60,
)
for table in (cl._KNOBS, cl._held, cl._last_move):
    table.clear()
cl._loaded[0] = False
cl.register(knob)
cl.status()
check(
    "the owner's hold survives a restart",
    cl._held.get('tools.pin_limit', 0) > time.time() + cl.HOLD_AFTER_OWNER_S - 120,
)

cl._held.clear()
after_days(6, 3)
check(
    'every qualified tool has a place and the limit is used up: the rule suggests nothing',
    len(tp.pinned(K)) == 6 and tp.limit_rule(6) is None,
    tp.pinned(K),
)
after_days(8, 5)
check(
    'above the default with places left empty, the rule hands one back',
    len(tp.pinned(K)) == 6 and tp.limit_rule(8) == (7, 'không brain nào dùng hết số chỗ ghim'),
    tp.pinned(K),
)
after_days(4, 7)
check('at the default it never lowers itself', len(tp.pinned(K)) == 4 and proposed(4) == 5)
brain_state()['waiting'] = 'src__toolx'
top = tp.limit_rule(tp.LIMIT_HI)
check(
    'at the top of the range a waiting tool does not get the rule to ask for more',
    top is None or top[0] < tp.LIMIT_HI,
    top,
)

# --- 6. what the owner sees
import job_tune  # noqa: E402
import main  # noqa: E402

tune = json.loads(job_tune.run({'op': 'status'}))
check(
    'naota_tune status lists pinned tools per brain and how to turn them off',
    tune.get('ok')
    and tune['pinned_tools']
    and tune['pinned_tools'][0]['brain'] == 'Minh Quy'
    and 'tools.pin_limit' in tune['pinned_tools_note'],
    tune.get('pinned_tools'),
)
check('the server registers the knob', any(k.id == 'tools.pin_limit' for k in cl.knobs()))
answer = json.loads(job_tune.run({'op': 'set', 'knob': 'tools.pin_limit', 'value': 0}))
check('the owner switches pinning off from chat', answer.get('ok') and tp.limit() == 0, answer)

notices = []


async def fake_notify(owner_chat, text, **kw):
    notices.append((text, kw))


def pins_event(added, removed, pins):
    return {
        'key': K,
        'brain': 'Minh Quy',
        'bot': False,
        'added': added,
        'removed': removed,
        'pins': pins,
    }


async def announce_two():
    main._pins_changed(
        pins_event(['zalo__list_join', 'pos__order'], [], ['zalo__list_join', 'pos__order'])
    )
    main._pins_changed(pins_event([], ['old__tool'], []))
    await asyncio.sleep(0)


real_notify = main._notify_owner
main._notify_owner = fake_notify
asyncio.run(announce_two())
main._notify_owner = real_notify
text = notices[0][0] if notices else ''
check(
    'new pins get one quiet notice naming the brain, the tools and how to stop it',
    len(notices) == 1
    and all(part in text for part in ('Minh Quy', 'zalo__list_join', 'đừng ghim công cụ nữa'))
    and notices[0][1].get('level') == 'info',
    notices,
)
check('a tool that merely left the list is not announced', len(notices) == 1)
check(
    'the notice has no long dash',
    chr(0x2014) not in notices[0][0] and chr(0x2013) not in notices[0][0],
)

print()
if failed:
    print(f'THẤT BẠI {len(failed)}: {failed}')
    raise SystemExit(1)
print('OK - test_tool_pins: tất cả pass')
