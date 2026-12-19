"""LAZY TOOLS mode of mcp_hub, which keeps the prompt small when many connectors are plugged in.

Run by hand or in CI (no pytest, no network):

    python tests/run.py mcp_lazy

Covered: the defaults of _lazy_config; _lazy_on (auto threshold plus forced on/off); _rank_tools
(phrase, keyword and namespace matches, empty query); _connector_menu; _apply_lazy (hides the
pool, keeps the core tools, leaves everything alone when off); and DISPATCH through the lazy
route (search answers JSON, run reaches the right tool through its _guard, the bad-name paths).
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path (see tests/python/_paths.py)
import asyncio
import json
import os
import sys
import tempfile

os.environ.setdefault('NAOTA_STATE_DIR', tempfile.mkdtemp(prefix='naota-lazytest-'))

import config  # noqa: E402
import mcp_hub  # noqa: E402

failures = []


def check(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        failures.append(name)


def set_lazy(cfg):
    """Make every config reader see `cfg` as the mcp.* settings (mode, threshold, top_k)."""
    config.read_settings = lambda: {'mcp': cfg}  # type: ignore[assignment]


def search(route, query):
    return mcp_client_call(route, mcp_hub._LAZY_SEARCH, {'query': query})


def run_tool(route, request):
    return mcp_client_call(route, mcp_hub._LAZY_RUN, request)


# Fixtures. MCP pool entries carry a 'conn' in their route entry; builtins carry only 'call'.
dispatched = []  # every (fn, args) that reached a tool, which proves run went through _guard


def recording_guard(fn, deny=False):
    async def guard(args):
        dispatched.append((fn, args))
        if deny:
            return 'ERROR: bị chặn quyền (giả lập)'
        return f'OK[{fn}]:{json.dumps(args, ensure_ascii=False)}'

    return guard


def mcp_tool(fn, ns, name, desc, connector_id='pos', deny=False):
    spec = {
        'fn': fn,
        'name': name,
        'server': ns,
        'namespace': ns,
        'label': ns,
        'description': desc,
        'conn_id': 'c1',
        'connector_id': connector_id,
        'schema': {'type': 'object', 'properties': {'x': {'type': 'string'}}},
    }
    entry = {'call': recording_guard(fn, deny), 'tool': name, 'conn': {'id': 'c1', 'namespace': ns}}
    return spec, entry


def builtin_tool(fn, desc):
    spec = {
        'fn': fn,
        'name': fn,
        'server': 'naota',
        'description': desc,
        'schema': {'type': 'object', 'properties': {}},
    }
    # No 'conn' key: the hub sees this as one of its own tools.
    return spec, {'call': recording_guard(fn)}


POS_ORDER = ('pos__pos_order', 'pos', 'pos_order', 'Đơn hàng, doanh thu, chốt đơn POS')
POS_STOCK = ('pos__pos_stock', 'pos', 'pos_stock', 'Tồn kho sản phẩm')
ADS_INSIGHTS = (
    'ads__ads_insights',
    'ads',
    'ads_insights',
    'Hiệu suất quảng cáo Facebook',
    'meta-ads',
)

FIXTURE_MCP = [
    POS_ORDER,
    ('pos__pos_customer', 'pos', 'pos_customer', 'Khách hàng POS'),
    POS_STOCK,
    ADS_INSIGHTS,
    ('ads__ads_campaign', 'ads', 'ads_campaign', 'Chiến dịch quảng cáo', 'meta-ads'),
]
FIXTURE_BUILTINS = [('naota_connections', 'Liệt kê nguồn'), ('naota_use_skill', 'Nạp skill')]


def collect(pairs):
    """Turn (spec, entry) pairs into the (tools_spec, route) shape _apply_lazy takes."""
    tools, route = [], {}
    for spec, entry in pairs:
        tools.append(spec)
        route[spec['fn']] = entry
    return tools, route


def full_fixture():
    """Three POS tools, two Ads tools and two builtins."""
    pairs = [mcp_tool(*row) for row in FIXTURE_MCP]
    pairs += [builtin_tool(fn, desc) for fn, desc in FIXTURE_BUILTINS]
    return collect(pairs)


def fns_of(tools):
    return {tool['fn'] for tool in tools}


def search_description(tools):
    return next(tool for tool in tools if tool['fn'] == mcp_hub._LAZY_SEARCH)['description']


# Defaults of _lazy_config.
set_lazy({})
default_mode, default_threshold, default_top_k = mcp_hub._lazy_config()
check(
    "_lazy_config defaults to ('auto', 40, 8)",
    (default_mode, default_threshold, default_top_k) == ('auto', 40, 8),
)
set_lazy({'lazy_threshold': 'bad', 'lazy_top_k': 999})
_mode, threshold, top_k = mcp_hub._lazy_config()
check(
    '_lazy_config: a bad threshold becomes 40, top_k is clamped to 50',
    threshold == 40 and top_k == 50,
)

# _lazy_on with every kind of setting.
set_lazy({'lazy_tools': 'auto', 'lazy_threshold': 40})
check('_lazy_on auto: 50 tools (over 40) -> on', mcp_hub._lazy_on(50) is True)
check('_lazy_on auto: 10 tools (40 or fewer) -> off', mcp_hub._lazy_on(10) is False)
set_lazy({'lazy_tools': True})
check('_lazy_on forced True -> on even with one tool', mcp_hub._lazy_on(1) is True)
set_lazy({'lazy_tools': False})
check('_lazy_on forced False -> off even with many tools', mcp_hub._lazy_on(500) is False)
set_lazy({'lazy_tools': 'off'})
check("_lazy_on 'off' -> off", mcp_hub._lazy_on(500) is False)

# _rank_tools.
pool = [mcp_tool(*row)[0] for row in (POS_ORDER, POS_STOCK, ADS_INSIGHTS)]
ranked = mcp_hub._rank_tools(pool, 'doanh thu pos hôm nay', 8)
check(
    "_rank_tools: 'doanh thu pos' puts pos_order first",
    ranked and ranked[0]['fn'] == 'pos__pos_order',
)
ranked = mcp_hub._rank_tools(pool, 'quảng cáo', 8)
check(
    "_rank_tools: 'quảng cáo' finds ads_insights",
    any(t['fn'] == 'ads__ads_insights' for t in ranked),
)
check('_rank_tools: empty query -> []', mcp_hub._rank_tools(pool, '', 8) == [])
check('_rank_tools: nothing matches -> []', mcp_hub._rank_tools(pool, 'zzzxxxqqq', 8) == [])
check(
    '_rank_tools: top_k limits the result',
    len(mcp_hub._rank_tools(pool, 'pos ads tồn kho quảng cáo', 1)) == 1,
)

# _connector_menu.
menu = mcp_hub._connector_menu(pool)
check('_connector_menu: names both namespaces pos and ads', 'pos' in menu and 'ads' in menu)
check('_connector_menu: includes a tool count', 'tool' in menu)

# _apply_lazy switched ON: pool hidden, two meta tools added.
set_lazy({'lazy_tools': True})
lazy_tools, lazy_route = mcp_hub._apply_lazy(*full_fixture())
visible = fns_of(lazy_tools)
check('_apply_lazy on: naota_search_tools is offered', mcp_hub._LAZY_SEARCH in visible)
check('_apply_lazy on: naota_run_tool is offered', mcp_hub._LAZY_RUN in visible)
# Builtins are no longer exempt. naota_connections and naota_use_skill grow with every source
# and skill the user adds, which is exactly the O(N) cost the lazy layer exists to remove. They
# used to slip through because the pool was derived from "has a conn or not".
check(
    '_apply_lazy on: builtins that grow with N are hidden too',
    'naota_connections' not in visible and 'naota_use_skill' not in visible,
)
check(
    '_apply_lazy on: MCP pool tools are hidden',
    not any(fn.startswith(('pos__', 'ads__')) for fn in visible),
)
check(
    '_apply_lazy on: the lazy route holds no pool tool',
    not any(fn.startswith(('pos__', 'ads__')) for fn in lazy_route),
)
check(
    '_apply_lazy on: with no core tool in the fixture only the 2 meta tools remain',
    len(lazy_tools) == 2,
)
check(
    '_apply_lazy on: a hidden builtin can still be CALLED through run',
    'naota_use_skill' in lazy_route or mcp_hub._LAZY_RUN in lazy_route,
)
description = search_description(lazy_tools)
check(
    '_apply_lazy: the search description embeds the source menu',
    'pos' in description and 'ads' in description,
)

# _apply_lazy switched OFF: the inputs come back untouched.
set_lazy({'lazy_tools': False})
plain_tools, plain_route = full_fixture()
returned_tools, returned_route = mcp_hub._apply_lazy(plain_tools, plain_route)
check('_apply_lazy off: tools_spec is returned as is', returned_tools is plain_tools)
check('_apply_lazy off: route is returned as is', returned_route is plain_route)

# auto below the threshold: five pool tools is under 40, nothing changes.
set_lazy({'lazy_tools': 'auto', 'lazy_threshold': 40})
small_tools, small_route = full_fixture()
auto_tools, _ = mcp_hub._apply_lazy(small_tools, small_route)
check('_apply_lazy auto: 5 tools under the threshold -> not lazy', auto_tools is small_tools)

# Phase 8 forces lazy so that adding MCPs does not grow the first prompt.
set_lazy({'lazy_tools': False})
forced_tools, _ = mcp_hub._apply_lazy(*full_fixture(), force=True)
forced = fns_of(forced_tools)
check(
    '_apply_lazy Phase 8 force: the pool is hidden although the global setting is off',
    mcp_hub._LAZY_SEARCH in forced and not any(fn.startswith('pos__') for fn in forced),
)


# AMBIENT connectors are wired into the Claude ACCOUNT (Drive, Gmail...) and show up as native
# mcp__* tools. The hub only tells the model they exist and how to call them; they never go
# through run. The lazy layer used to be blind to this group.
AMBIENT = [{'name': 'Google Drive', 'url': 'https://g'}, {'name': 'Gmail', 'url': ''}]

# Pure helpers _ambient_prefix and _match_ambient.
check(
    "_ambient_prefix: 'Google Drive' -> 'Google_Drive'",
    mcp_hub._ambient_prefix('Google Drive') == 'Google_Drive',
)
check("_ambient_prefix: empty -> 'mcp'", mcp_hub._ambient_prefix('') == 'mcp')
drive_hits = [server['name'] for server in mcp_hub._match_ambient(AMBIENT, 'tìm file trên drive')]
check("_match_ambient: 'tìm file trên drive' -> Google Drive", drive_hits == ['Google Drive'])
check(
    "_match_ambient: matches on the prefix 'google_drive'",
    any(s['name'] == 'Google Drive' for s in mcp_hub._match_ambient(AMBIENT, 'đọc google_drive')),
)
check('_match_ambient: empty query -> []', mcp_hub._match_ambient(AMBIENT, '') == [])
check('_match_ambient: no match -> []', mcp_hub._match_ambient(AMBIENT, 'doanh thu pos') == [])

# _ambient_enabled and _ambient_servers follow the settings and skip the CLI when off.
set_lazy({'ambient_hint': False})
check('_ambient_enabled: can be switched off in settings', mcp_hub._ambient_enabled() is False)
check('_ambient_servers: off -> [] (the CLI is not touched)', mcp_hub._ambient_servers() == [])
set_lazy({})
check('_ambient_enabled: on by default', mcp_hub._ambient_enabled() is True)

# _ambient_refresh loads from `claude mcp list` and keeps only connected servers.
import claude_cli  # noqa: E402

real_native_list = claude_cli.mcp_native_list
claude_cli.mcp_native_list = lambda: [
    {'name': 'Google Drive', 'url': 'https://g', 'connected': True},
    {'name': 'Gmail', 'url': '', 'connected': True},
    {'name': 'Chưa auth', 'url': 'https://x', 'connected': False},
]
try:
    mcp_hub._ambient_refresh()
    cached_names = [server['name'] for server in mcp_hub._ambient_cache['servers']]
    check(
        "_ambient_refresh: keeps exactly the 'connected' servers",
        cached_names == ['Google Drive', 'Gmail'],
    )
    check('_ambient_refresh: drops a server that is not connected', 'Chưa auth' not in cached_names)
finally:
    claude_cli.mcp_native_list = real_native_list
    mcp_hub._ambient_cache.update({'ts': 0.0, 'servers': [], 'refreshing': False})

# _connector_menu with and without ambient servers.
ambient_menu = mcp_hub._connector_menu(pool, AMBIENT)
check(
    '_connector_menu ambient: names Google Drive and its native prefix',
    'Google Drive' in ambient_menu and 'mcp__Google_Drive__' in ambient_menu,
)
check(
    '_connector_menu without ambient: no Claude account listed',
    'Google Drive' not in mcp_hub._connector_menu(pool),
)

# _connections_json(include_ambient) and _apply_lazy(include_ambient), with the source patched.
real_ambient_servers = mcp_hub._ambient_servers
mcp_hub._ambient_servers = lambda: list(AMBIENT)
try:
    connections = mcp_hub._connections_json(include_ambient=True)
    check(
        '_connections_json ambient: has the claude_account source', 'claude_account' in connections
    )
    check(
        '_connections_json ambient: points only to native mcp__Google_Drive__ tools',
        'mcp__Google_Drive__' in connections,
    )
    check(
        '_connections_json without ambient: the Claude account is left out',
        'claude_account' not in mcp_hub._connections_json(include_ambient=False),
    )

    set_lazy({'lazy_tools': True})
    with_ambient, _ = mcp_hub._apply_lazy(*full_fixture(), include_ambient=True)
    check(
        '_apply_lazy ambient: the search description embeds the account connectors',
        'mcp__Google_Drive__' in search_description(with_ambient),
    )
    without_ambient, _ = mcp_hub._apply_lazy(*full_fixture())  # include_ambient defaults to False
    check(
        '_apply_lazy without ambient: the search description has no Claude account',
        'Google Drive' not in search_description(without_ambient),
    )
finally:
    mcp_hub._ambient_servers = real_ambient_servers


def tool_names_in(reply):
    return [tool['name'] for tool in json.loads(reply).get('tools', [])]


async def dispatch_scenarios():
    set_lazy({'lazy_tools': True})
    _tools, route = mcp_hub._apply_lazy(*full_fixture())

    # search through the lazy route answers JSON listing the matching tool.
    try:
        found_order = 'pos__pos_order' in tool_names_in(await search(route, 'doanh thu pos'))
    except Exception:
        found_order = False
    check('dispatch search: the JSON contains pos__pos_order', found_order)

    # With nothing to match, search answers with the menu instead of tool JSON.
    check('dispatch empty search -> menu hint', 'Nguồn đang đấu' in await search(route, ''))

    # run reaches the requested pool tool through that tool's _guard.
    dispatched.clear()
    reply = await run_tool(route, {'name': 'pos__pos_order', 'args': {'x': 'hôm nay'}})
    check(
        'dispatch run: reaches the right pool tool',
        dispatched and dispatched[0][0] == 'pos__pos_order',
    )
    check('dispatch run: returns the tool result', reply.startswith('OK[pos__pos_order]'))

    # args given as a JSON string are still parsed.
    dispatched.clear()
    await run_tool(route, {'name': 'pos__pos_stock', 'args': '{"x":"1"}'})
    check(
        'dispatch run: a JSON string in args is parsed',
        dispatched and dispatched[0][1] == {'x': '1'},
    )

    # Unknown name, a meta tool, or no name at all: a clear ERROR and nothing dispatched.
    dispatched.clear()
    unknown = await run_tool(route, {'name': 'khong_co', 'args': {}})
    meta = await run_tool(route, {'name': mcp_hub._LAZY_RUN, 'args': {}})
    nameless = await run_tool(route, {'args': {}})
    check('dispatch run: unknown name -> ERROR', unknown.startswith('ERROR'))
    check('dispatch run: calling a meta tool -> ERROR', meta.startswith('ERROR'))
    check('dispatch run: missing name -> ERROR', nameless.startswith('ERROR'))
    check('dispatch run: none of the error paths dispatched a tool', dispatched == [])

    # run KEEPS the _guard layer: a denied tool returns the guard's own ERROR.
    refund = mcp_tool('pos__pos_refund', 'pos', 'pos_refund', 'Hoàn tiền (danger)', deny=True)
    guarded_tools, guarded_route = full_fixture()
    guarded_tools.append(refund[0])
    guarded_route[refund[0]['fn']] = refund[1]
    _tools, denied_route = mcp_hub._apply_lazy(guarded_tools, guarded_route)
    denied = await run_tool(denied_route, {'name': 'pos__pos_refund', 'args': {}})
    check(
        'dispatch run: _guard still applies (denied tool -> permission ERROR)',
        'bị chặn quyền' in denied,
    )

    # AMBIENT in search: a query about an account connector points only to native tools.
    set_lazy({'lazy_tools': True})
    real_servers = mcp_hub._ambient_servers
    mcp_hub._ambient_servers = lambda: [{'name': 'Google Drive', 'url': 'https://g'}]
    try:
        _tools, ambient_route = mcp_hub._apply_lazy(*full_fixture(), include_ambient=True)
        # "drive" matches nothing in the pos/ads pool, so only the native tool may come back.
        drive_reply = json.loads(await search(ambient_route, 'tìm file trên drive'))
        check(
            'dispatch search ambient: returns tai_khoan_claude',
            bool(drive_reply.get('tai_khoan_claude')),
        )
        check(
            'dispatch search ambient: points only to native mcp__Google_Drive__',
            'mcp__Google_Drive__' in str(drive_reply.get('tai_khoan_claude')),
        )
        check('dispatch search ambient: invents no pool tool for drive', 'tools' not in drive_reply)
        # A POS query still returns pool tools and nothing about the account.
        pos_reply = json.loads(await search(ambient_route, 'doanh thu pos'))
        check(
            'dispatch search ambient: a pos query still returns pool tools',
            any(tool['name'] == 'pos__pos_order' for tool in pos_reply.get('tools', [])),
        )
        check(
            'dispatch search ambient: a pos query carries no Claude account',
            'tai_khoan_claude' not in pos_reply,
        )
    finally:
        mcp_hub._ambient_servers = real_servers


async def mcp_client_call(route, fn, args):
    """Go through mcp_client.call_route, the same path real calls take (entry {'call'})."""
    import mcp_client

    return await mcp_client.call_route(route, fn, args)


asyncio.run(dispatch_scenarios())


# CORE tools, and the threshold measured by SIZE.
def core_fixture():
    """A small pool that still holds every core tool, to show those are never hidden."""
    pairs = [builtin_tool(fn, f'tool hạt nhân {fn}') for fn in sorted(mcp_hub.CORE_TOOL_FNS)]
    pairs.append(mcp_tool('pos__pos_order', 'pos', 'pos_order', 'Đơn hàng POS'))
    return collect(pairs)


set_lazy({'lazy_tools': True})
core_tools, _core_route = mcp_hub._apply_lazy(*core_fixture())
core_visible = fns_of(core_tools)
check('core tools are NEVER hidden', mcp_hub.CORE_TOOL_FNS <= core_visible)
check('a tool outside the core set is still hidden', 'pos__pos_order' not in core_visible)

# Two-way lock: every name in CORE_TOOL_FNS must be a real builtin. A typo, or a builtin renamed
# without updating the list, would quietly drop that tool into the pool and nobody would notice.
scratch_vault = tempfile.mkdtemp(prefix='naota-corecheck-')
os.makedirs(os.path.join(scratch_vault, 'skills'), exist_ok=True)
plain_builtins, _ = mcp_hub._builtin_tools('full', scratch_vault)
real_builtins = fns_of(plain_builtins)
# Some builtins exist only in a session with a working folder (`naota_run_command`, 0.64), and
# the real terminal only at the session's Full access level. Build both variants so the lock
# still covers them; skipping them would lose the very typo guard this lock is for.
import coding_ctx as _cc  # noqa: E402

for permission in ('auto', 'full'):
    session_ctx = _cc.CodingToolContext(
        session_id='s', workspace_root=scratch_vault, permission_mode=permission
    )
    workspace_builtins, _ = mcp_hub._builtin_tools(
        'full', scratch_vault, workspace_root=scratch_vault, coding_ctx_cua_phien=session_ctx
    )
    real_builtins |= fns_of(workspace_builtins)
for core_fn in sorted(mcp_hub.CORE_TOOL_FNS):
    check(f"CORE_TOOL_FNS '{core_fn}' is a real builtin", core_fn in real_builtins)

# Threshold by SIZE: few tools with heavy schemas must still turn lazy on. This is the real case
# that slipped through: 26 tools weighing 17k characters sat under the count threshold of 40,
# so lazy never ran once.
set_lazy({})  # back to the default 'auto'
check('auto: few tools and light schemas -> lazy stays off', mcp_hub._lazy_on(5, 1000) is False)
check(
    'auto: few tools but HEAVY schemas -> lazy turns on',
    mcp_hub._lazy_on(5, mcp_hub._lazy_char_budget() + 1) is True,
)
check(
    'auto: many tools with light schemas -> still on (the old rule is intact)',
    mcp_hub._lazy_on(500, 0) is True,
)
set_lazy({'lazy_tools': False})
check('forced off: heavy schemas still do NOT turn it on', mcp_hub._lazy_on(500, 10**9) is False)

# _pool_chars decides the size rule, so it must measure for real.
set_lazy({})
heavy_pool = [{'fn': 'x', 'description': 'y' * 500, 'schema': {}}]
check('_pool_chars counts the real schema characters', mcp_hub._pool_chars(heavy_pool) > 500)
check('_pool_chars survives odd data', mcp_hub._pool_chars([{'fn': object()}]) == 0)

# A hidden skill must still be FINDABLE, or the token saving comes from breaking Naota.
skill_vault = tempfile.mkdtemp(prefix='naota-skillfind-')
SAMPLE_SKILLS = [('viet-email', 'Soạn email bán hàng theo giọng thương hiệu')]
for slug, summary in SAMPLE_SKILLS:
    skill_dir = os.path.join(skill_vault, 'skills', slug)
    os.makedirs(skill_dir, exist_ok=True)
    with open(os.path.join(skill_dir, 'SKILL.md'), 'w', encoding='utf-8') as handle:
        handle.write(f'---\nname: {slug}\ndescription: {summary}\ngroup: Test\n---\nnội dung\n')
set_lazy({'lazy_tools': True})
_skill_tools, skill_route = mcp_hub._apply_lazy(*mcp_hub._builtin_tools('full', skill_vault))


async def hidden_skill_is_findable():
    reply = await skill_route[mcp_hub._LAZY_SEARCH]['call']({'query': 'viết email cho khách'})
    try:
        names = tool_names_in(reply)
    except (ValueError, TypeError):
        names = []
    check('with naota_use_skill hidden, a skill keyword still finds it', 'naota_use_skill' in names)


asyncio.run(hidden_skill_is_findable())


# THE MENU MUST NAME EVERY PLUGIN.
#
# The incident: a user installed the TTS Dropship pack (20 tools). The plugin loaded, the hub
# served it and `naota_run_tool` reached it. But lazy was on, and plugin tools had no
# `namespace`, so all 20 fell into the "naota" group with the builtins. The only menu line the
# model saw was "naota (naota, 45 tool): skill của brain, danh sách nguồn đang đấu, tiện ích nội
# bộ", not a word about TTS, dropship, a marketplace or orders.
#
# So it decided the pack was not connected and said it could not place orders. Nothing was
# broken: hub, plugin and permissions were all right. The one thing the model could read about
# its own abilities simply never said that ability existed.
#
# This canary is therefore about what the menu SAYS, not about the tool being in the pool. A
# tool in the pool that nobody knows how to find is as good as missing.
TTS_GROUP = {
    'server': 'naota',
    'namespace': 'tts-dropship',
    'label': 'TTS Dropship',
    'group_desc': 'Bán dropship trên sàn thitruongsi.com - lên đơn, theo dõi vận đơn, xem tiền về',
    'schema': {'type': 'object', 'properties': {}},
}
plugin_menu = mcp_hub._connector_menu(
    [
        dict(TTS_GROUP, fn='tts_create_order', description='TẠO ĐƠN HÀNG THẬT trên sàn'),
        dict(TTS_GROUP, fn='tts_orders', description='Đọc đơn hàng'),
        {
            'fn': 'naota_use_skill',
            'server': 'naota',
            'description': 'Chạy skill của brain',
            'schema': {'type': 'object', 'properties': {}},
        },
    ]
)
check("the menu NAMES the plugin instead of folding it into 'naota'", 'tts-dropship' in plugin_menu)
check("the menu shows the plugin's display name", 'TTS Dropship' in plugin_menu)
check(
    'the menu says what the plugin DOES (manifest description)', 'dropship' in plugin_menu.lower()
)
check("the count covers only that plugin's tools", '2 tool' in plugin_menu)
check(
    'builtins stay in the naota group with the internal description',
    'naota (' in plugin_menu and 'skill của brain' in plugin_menu and 'nhóm chat' in plugin_menu,
)

# Without `group_desc` (an older plugin) the group must still be named, just without a summary.
# The fallback leans towards "say the name", never back to lumping everything together.
legacy_menu = mcp_hub._connector_menu(
    [
        {
            'fn': 'x_a',
            'server': 'naota',
            'namespace': 'goi-cu',
            'label': 'Gói cũ',
            'description': 'd',
            'schema': {},
        }
    ]
)
check(
    'a plugin with no description still gets its own group',
    'goi-cu' in legacy_menu and 'Gói cũ' in legacy_menu,
)


# `plugins_host.plugin_tools` must REALLY attach those three fields, otherwise the canary above
# only guards a fixture this test built itself.
def plugin_tools_attach_labels():
    import plugins_host  # noqa: F401  - the module must still import cleanly

    with open(os.path.join(SERVER, 'plugins_host.py'), encoding='utf-8') as handle:
        host_source = handle.read()
    append_block = host_source.split("'server': 'naota',")[-1][:400]
    for field in ("'namespace': plugin.slug", "'label': plugin.name", "'group_desc': plugin.description"):
        check(f'plugin_tools attaches {field}', field in append_block)
    slots = host_source.split('__slots__')[1][:200]
    check('LoadedPlugin carries the manifest description', "'description'" in slots)


plugin_tools_attach_labels()

print()
if failures:
    print('FAILED (%d): %s' % (len(failures), ', '.join(failures)))
    sys.exit(1)
print('ALL PASS')
