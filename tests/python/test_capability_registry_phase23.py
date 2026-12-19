"""Phases 2 and 3 of the context runtime: the capability registry and the deterministic resolver.

Every tool a brain can reach is indexed by the registry. The resolver chooses tools for a query
behind hard filters (mode, effect, source type, health), and it must never keep the query text.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import json
import sqlite3
import time

from capability_registry import CapabilityRegistry
from capability_resolver import ActorPolicy, DeterministicResolver
from context_runtime import ObserveRuntime
import mcp_hub

FIRST = 'brain-a'
SECOND = 'brain-b'
QUERY_SCHEMA = {'type': 'object', 'properties': {'q': {'type': 'string'}}}


def make_tool(fn, description, aliases=()):
    return dict(
        fn=fn,
        name=fn,
        server='synthetic',
        description=description,
        aliases=list(aliases),
        schema=QUERY_SCHEMA,
    )


def make_route(source_type, source_id, effect, required_mode, health='healthy'):
    return dict(
        source_type=source_type,
        source_id=source_id,
        effect=effect,
        required_mode=required_mode,
        health=health,
    )


SNAPSHOT = [
    # (fn, description, aliases, route)
    (
        'calendar_list',
        'Xem lịch và danh sách sự kiện hôm nay',
        ('xem lịch', 'đọc lịch'),
        ('mcp', 'calendar-demo', 'read', 'readonly'),
    ),
    (
        'calendar_delete',
        'Xóa sự kiện khỏi lịch',
        ('xóa lịch', 'hủy sự kiện'),
        ('mcp', 'calendar-demo', 'danger', 'full'),
    ),
    (
        'vault_write',
        'Ghi note vào vault',
        ('ghi note',),
        ('builtin', 'naota-core', 'write', 'safe'),
    ),
]


def snapshot():
    """Three tools from two sources: calendar read and delete over MCP, plus one vault write."""
    tools = [make_tool(fn, text, aliases) for fn, text, aliases, _ in SNAPSHOT]
    routes = {fn: make_route(*where) for fn, _, _, where in SNAPSHOT}
    return tools, routes


def filled_registry(path, brain=FIRST):
    reg = CapabilityRegistry(path)
    reg.refresh_tools(brain, *snapshot())
    return reg


def capability_ids(rows):
    return [row['capability_id'] for row in rows]


def picked_names(report):
    return [row['name'] for row in report['selected']]


def test_refresh_is_incremental_stable_and_per_brain(tmp_path) -> None:
    reg = CapabilityRegistry(tmp_path)
    tools, routes = snapshot()
    first = reg.refresh_tools(FIRST, tools, routes)
    counts = (first['capability_count'], first['source_count'], first['changed_sources'])
    assert counts == (3, 2, 2)
    calendar = capability_ids(reg.search('lịch', FIRST))
    revision = first['revision']

    # The same input again changes nothing.
    again = reg.refresh_tools(FIRST, tools, routes)
    assert (again['changed_sources'], again['revision']) == (0, revision)
    reg.close()

    # Reopened, the registry still has the data, and only inside its own brain.
    reopened = CapabilityRegistry(tmp_path)
    assert capability_ids(reopened.search('lịch', FIRST)) == calendar
    assert reopened.revision(FIRST) == revision
    assert reopened.search('lịch', SECOND) == []

    # Changing one description touches exactly one source.
    changed = [dict(t) for t in tools]
    changed[2]['description'] = 'Ghi note hoặc báo cáo vào vault'
    later = reopened.refresh_tools(FIRST, changed, routes)
    assert later['changed_sources'] == 1
    assert later['revision'] != revision
    health = reopened.integrity_check(FIRST)
    assert (health['ok'], health['capabilities'], health['duplicate_names']) == (True, 3, 0)


def test_builtin_adapter_agrees_with_the_hub(tmp_path) -> None:
    vault = tmp_path / 'vault'
    vault.mkdir()
    tools, routes = mcp_hub._builtin_tools('full', str(vault))
    assert len(tools) > 0
    assert set(routes) == {t['fn'] for t in tools}
    assert {meta['source_type'] for meta in routes.values()} == {'builtin'}
    assert routes['naota_write_file']['effect'] == 'write'

    reg = CapabilityRegistry(tmp_path / 'state')
    assert reg.refresh_tools(str(vault), tools, routes)['capability_count'] == len(tools)
    assert reg.integrity_check(str(vault))['capabilities'] == len(tools)


def test_dropping_a_source_leaves_other_brains_alone(tmp_path) -> None:
    reg = filled_registry(tmp_path)
    tools, routes = snapshot()
    reg.refresh_tools(SECOND, tools, routes)

    # The first brain loses the calendar source; the second keeps it.
    only_vault = [t for t in tools if t['fn'] == 'vault_write']
    reg.refresh_tools(FIRST, only_vault, {'vault_write': routes['vault_write']})
    assert reg.search('lịch', FIRST) == []
    assert reg.search('lịch', SECOND)


def test_model_revision_moves_only_with_metadata(tmp_path) -> None:
    reg = CapabilityRegistry(tmp_path)

    def profile(tools_ok):
        meta = {'supports_tools': tools_ok}
        return reg.refresh_model_profile('groq', 'llama-demo', 'api', True, meta)

    assert profile(True) == profile(True)
    before = reg.model_revision()
    profile(False)
    assert before != reg.model_revision()


def test_gold_cases_hold_and_repeat_identically(tmp_path) -> None:
    picker = DeterministicResolver(filled_registry(tmp_path))
    gold_path = ROOT / 'tests/fixtures/capability_resolver_gold.json'
    for case in json.loads(gold_path.read_text(encoding='utf-8'))['cases']:
        label = case['id']
        actor = ActorPolicy(mode=case['actor_mode'], channel='dashboard')
        report = picker.resolve(case['query'], FIRST, actor)
        names = picked_names(report)
        assert names == picked_names(picker.resolve(case['query'], FIRST, actor)), label
        for name in case.get('expected', []):
            assert name in names, label
        for name in case.get('forbidden', []):
            assert name not in names, label
        if case.get('expected_miss'):
            assert report['miss_class'] == case['expected_miss'], label
        # The report may carry a hash of the query, never the query itself.
        assert report['query_hash']
        assert case['query'] not in json.dumps(report, ensure_ascii=False)


def test_no_popularity_bias_and_embedding_overlap_reported(tmp_path) -> None:
    reg = filled_registry(tmp_path)
    target = reg.search('ghi note', FIRST)[0]['capability_id']

    class FixedEmbedding:
        def search(self, query, brain, limit):
            return [(target, 0.99), ('cap_missing', 0.8)]

    picker = DeterministicResolver(reg, embedding=FixedEmbedding())
    report = picker.resolve('ghi note vào vault', FIRST, ActorPolicy(mode='safe'))
    assert picked_names(report)[0] == 'vault_write'
    assert (report['embedding_candidate_count'], report['embedding_lexical_overlap']) == (2, 1)


def test_filters_on_health_effect_and_source_type(tmp_path) -> None:
    tools, routes = snapshot()
    routes = {fn: dict(meta) for fn, meta in routes.items()}
    routes['calendar_list']['health'] = 'degraded'
    reg = CapabilityRegistry(tmp_path)
    reg.refresh_tools(FIRST, tools, routes)
    picker = DeterministicResolver(reg)

    def miss(query, **policy):
        return picker.resolve(query, FIRST, ActorPolicy(mode='full', **policy))['miss_class']

    assert miss('xem lịch') == 'health'
    assert miss('xóa lịch', allowed_effects=frozenset({'none', 'read'})) == 'side_effect'
    assert miss('xóa lịch', allowed_source_types=frozenset({'builtin'})) == 'source_type'


def test_shadow_refresh_stays_off_the_hot_path_and_is_fast(tmp_path) -> None:
    main_py = (SERVER / 'main.py').read_text(encoding='utf-8')
    for needle in ('_track_shadow_task(observe())', 'await asyncio.to_thread('):
        assert needle in main_py

    # Bury the real tools under 250 unrelated plugin tools.
    tools, routes = snapshot()
    for n in range(250):
        fn = 'unrelated_%03d' % n
        tools.append(make_tool(fn, f'Synthetic unrelated capability number {n}'))
        routes[fn] = make_route('plugin', f'p{n}', 'read', 'readonly')
    reg = CapabilityRegistry(tmp_path)
    reg.refresh_tools(FIRST, tools, routes)
    picker = DeterministicResolver(reg)

    t0 = time.perf_counter()
    tops = set()
    for _ in range(30):
        report = picker.resolve('ghi note vào vault', FIRST, ActorPolicy(mode='safe'))
        tops.add(picked_names(report)[0])
    took = time.perf_counter() - t0
    assert tops == {'vault_write'}
    assert took < 2.0


def test_shadow_trace_keeps_neither_query_nor_schema(tmp_path) -> None:
    report = DeterministicResolver(filled_registry(tmp_path / 'registry')).resolve(
        'PRIVATE QUERY MUST NOT PERSIST ghi note', FIRST, ActorPolicy(mode='safe')
    )
    observer = ObserveRuntime(
        tmp_path / 'runtime',
        settings_reader=lambda: {'context_runtime': {'mode': 'shadow', 'retention_days': 14}},
    )
    trace = observer.start_turn('sid', FIRST, 'dashboard')
    observer.record_shadow_resolution(trace, report)
    observer.finish(trace)
    observer.close()

    db_file = tmp_path / 'runtime' / 'runtime.db'
    raw = db_file.read_bytes()
    for secret in (b'PRIVATE QUERY MUST NOT PERSIST', b'"properties"'):
        assert secret not in raw
    row = (
        sqlite3.connect(db_file)
        .execute("SELECT payload_json FROM runtime_events WHERE event_type='resolver.shadow'")
        .fetchone()
    )
    payload = row[0]
    assert 'query_hash' in payload and 'selected_ids' in payload


def test_a_corrupt_registry_file_is_set_aside_and_rebuilt(tmp_path) -> None:
    db_file = tmp_path / 'capability_registry.db'
    db_file.write_bytes(b'not-a-sqlite-database')
    assert CapabilityRegistry(tmp_path).integrity_check(FIRST)['ok'] is True
    assert len(list(tmp_path.glob('capability_registry.db.corrupt-*'))) > 0


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
