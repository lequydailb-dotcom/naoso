"""Capability registry and deterministic resolver (phases 2 and 3 of context runtime).

The registry indexes every tool a brain can reach; the resolver picks tools for a query
under hard filters (mode, effect, source type, health) and must never store the query.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401

import json
import sqlite3
import time

from capability_registry import CapabilityRegistry, brain_scope
from capability_resolver import ActorPolicy, DeterministicResolver
from context_runtime import ObserveRuntime
import mcp_hub

BRAIN_A = 'brain-a'
BRAIN_B = 'brain-b'


def _tool(name, description, aliases=()):
    return {
        'aliases': list(aliases),
        'description': description,
        'fn': name,
        'name': name,
        'schema': {'type': 'object', 'properties': {'q': {'type': 'string'}}},
        'server': 'synthetic',
    }


def _route(source_type, source_id, effect, required_mode, health='healthy'):
    return {
        'effect': effect,
        'health': health,
        'required_mode': required_mode,
        'source_id': source_id,
        'source_type': source_type,
    }


def _snapshot():
    """Three tools from two sources: read and delete on a calendar MCP, one vault write."""
    tools = [
        _tool('calendar_list', 'Xem lịch và danh sách sự kiện hôm nay', ['xem lịch', 'đọc lịch']),
        _tool('calendar_delete', 'Xóa sự kiện khỏi lịch', ['xóa lịch', 'hủy sự kiện']),
        _tool('vault_write', 'Ghi note vào vault', ['ghi note']),
    ]
    route = {
        'calendar_list': _route('mcp', 'calendar-demo', 'read', 'readonly'),
        'calendar_delete': _route('mcp', 'calendar-demo', 'danger', 'full'),
        'vault_write': _route('builtin', 'naota-core', 'write', 'safe'),
    }
    return tools, route


def _loaded_registry(path, brain=BRAIN_A):
    registry = CapabilityRegistry(path)
    tools, route = _snapshot()
    registry.refresh_tools(brain, tools, route)
    return registry


def _runtime_settings():
    return {'context_runtime': {'mode': 'shadow', 'retention_days': 14}}


def _ids(results):
    return [item['capability_id'] for item in results]


def test_registry_refresh_is_incremental_stable_and_brain_scoped(tmp_path) -> None:
    registry = CapabilityRegistry(tmp_path)
    tools, route = _snapshot()
    initial = registry.refresh_tools(BRAIN_A, tools, route)
    assert initial['capability_count'] == 3
    assert initial['source_count'] == 2
    assert initial['changed_sources'] == 2
    calendar_ids = _ids(registry.search('lịch', BRAIN_A))
    first_revision = initial['revision']

    # Refreshing with identical input is a no-op.
    repeat = registry.refresh_tools(BRAIN_A, tools, route)
    assert repeat['changed_sources'] == 0
    assert repeat['revision'] == first_revision
    registry.close()

    # Data survives a reopen and stays inside its brain.
    reopened = CapabilityRegistry(tmp_path)
    assert _ids(reopened.search('lịch', BRAIN_A)) == calendar_ids
    assert reopened.revision(BRAIN_A) == first_revision
    assert reopened.search('lịch', BRAIN_B) == []

    # Editing one description touches exactly one source.
    edited = [dict(item) for item in tools]
    edited[2] = dict(edited[2], description='Ghi note hoặc báo cáo vào vault')
    after_edit = reopened.refresh_tools(BRAIN_A, edited, route)
    assert after_edit['changed_sources'] == 1
    assert after_edit['revision'] != first_revision
    integrity = reopened.integrity_check(BRAIN_A)
    assert integrity['ok'] is True
    assert integrity['capabilities'] == 3
    assert integrity['duplicate_names'] == 0


def test_builtin_source_adapter_matches_hub_snapshot(tmp_path) -> None:
    vault = tmp_path / 'vault'
    vault.mkdir()
    tools, route = mcp_hub._builtin_tools('full', str(vault))
    assert tools
    assert set(route) == {tool['fn'] for tool in tools}
    assert all(meta['source_type'] == 'builtin' for meta in route.values())
    assert route['naota_write_file']['effect'] == 'write'

    registry = CapabilityRegistry(tmp_path / 'state')
    summary = registry.refresh_tools(str(vault), tools, route)
    assert summary['capability_count'] == len(tools)
    assert registry.integrity_check(str(vault))['capabilities'] == len(tools)


def test_removed_source_is_deactivated_without_touching_other_scope(tmp_path) -> None:
    registry = _loaded_registry(tmp_path)
    tools, route = _snapshot()
    registry.refresh_tools(BRAIN_B, tools, route)

    # brain-a drops the calendar source; brain-b must keep it.
    vault_only = [item for item in tools if item['fn'] == 'vault_write']
    registry.refresh_tools(BRAIN_A, vault_only, {'vault_write': route['vault_write']})
    assert registry.search('lịch', BRAIN_A) == []
    assert registry.search('lịch', BRAIN_B)


def test_model_profile_revision_is_stable_until_metadata_changes(tmp_path) -> None:
    registry = CapabilityRegistry(tmp_path)

    def refresh(supports_tools):
        return registry.refresh_model_profile(
            'groq', 'llama-demo', 'api', True, {'supports_tools': supports_tools}
        )

    assert refresh(True) == refresh(True)
    revision_before = registry.model_revision()
    refresh(False)
    assert registry.model_revision() != revision_before


def test_resolver_gold_hard_filters_and_is_deterministic(tmp_path) -> None:
    resolver = DeterministicResolver(_loaded_registry(tmp_path))
    gold_file = ROOT / 'tests/fixtures/capability_resolver_gold.json'
    gold = json.loads(gold_file.read_text(encoding='utf-8'))
    for case in gold['cases']:
        case_id = case['id']
        actor = ActorPolicy(mode=case['actor_mode'], channel='dashboard')
        first_run = resolver.resolve(case['query'], BRAIN_A, actor)
        second_run = resolver.resolve(case['query'], BRAIN_A, actor)
        picked = [item['name'] for item in first_run['selected']]
        assert picked == [item['name'] for item in second_run['selected']], case_id
        for wanted in case.get('expected', []):
            assert wanted in picked, case_id
        for banned in case.get('forbidden', []):
            assert banned not in picked, case_id
        if case.get('expected_miss'):
            assert first_run['miss_class'] == case['expected_miss'], case_id
        # Only a hash of the query may appear in the report.
        report_text = json.dumps(first_run, ensure_ascii=False)
        assert first_run['query_hash'] and case['query'] not in report_text


def test_resolver_has_no_popularity_bias_and_reports_embedding_overlap(tmp_path) -> None:
    registry = _loaded_registry(tmp_path)
    vault_write_id = registry.search('ghi note', BRAIN_A)[0]['capability_id']

    class StubEmbedding:
        def search(self, query, brain, limit):
            return [(vault_write_id, 0.99), ('cap_missing', 0.8)]

    resolver = DeterministicResolver(registry, embedding=StubEmbedding())
    report = resolver.resolve('ghi note vào vault', BRAIN_A, ActorPolicy(mode='safe'))
    assert report['selected'][0]['name'] == 'vault_write'
    assert report['embedding_candidate_count'] == 2
    assert report['embedding_lexical_overlap'] == 1


def test_hard_filters_cover_health_effect_and_source_type(tmp_path) -> None:
    registry = CapabilityRegistry(tmp_path)
    tools, route = _snapshot()
    degraded_route = {name: dict(meta) for name, meta in route.items()}
    degraded_route['calendar_list']['health'] = 'degraded'
    registry.refresh_tools(BRAIN_A, tools, degraded_route)
    resolver = DeterministicResolver(registry)

    read_only_effects = frozenset({'none', 'read'})
    builtin_only = frozenset({'builtin'})
    by_health = resolver.resolve('xem lịch', BRAIN_A, ActorPolicy(mode='full'))
    assert by_health['miss_class'] == 'health'
    by_effect = resolver.resolve(
        'xóa lịch', BRAIN_A, ActorPolicy(mode='full', allowed_effects=read_only_effects)
    )
    assert by_effect['miss_class'] == 'side_effect'
    by_source = resolver.resolve(
        'xóa lịch', BRAIN_A, ActorPolicy(mode='full', allowed_source_types=builtin_only)
    )
    assert by_source['miss_class'] == 'source_type'


def test_shadow_refresh_is_off_hot_path_and_resolver_latency_is_bounded(tmp_path) -> None:
    main_source = (SERVER / 'main.py').read_text(encoding='utf-8')
    assert '_track_shadow_task(observe())' in main_source
    assert 'await asyncio.to_thread(' in main_source

    # Pad the snapshot with 250 irrelevant plugin tools.
    tools, route = _snapshot()
    for number in range(250):
        filler_name = f'unrelated_{number:03d}'
        tools.append(_tool(filler_name, f'Synthetic unrelated capability number {number}'))
        route[filler_name] = _route('plugin', f'p{number}', 'read', 'readonly')
    registry = CapabilityRegistry(tmp_path)
    registry.refresh_tools(BRAIN_A, tools, route)
    resolver = DeterministicResolver(registry)

    started = time.perf_counter()
    reports = [
        resolver.resolve('ghi note vào vault', BRAIN_A, ActorPolicy(mode='safe')) for _ in range(30)
    ]
    elapsed = time.perf_counter() - started
    assert all(report['selected'][0]['name'] == 'vault_write' for report in reports)
    assert elapsed < 2.0


def test_shadow_report_persists_no_query_or_schema(tmp_path) -> None:
    registry = _loaded_registry(tmp_path / 'registry')
    report = DeterministicResolver(registry).resolve(
        'PRIVATE QUERY MUST NOT PERSIST ghi note', BRAIN_A, ActorPolicy(mode='safe')
    )
    runtime = ObserveRuntime(tmp_path / 'runtime', settings_reader=_runtime_settings)
    trace = runtime.start_turn('sid', BRAIN_A, 'dashboard')
    runtime.record_shadow_resolution(trace, report)
    runtime.finish(trace)
    runtime.close()

    db_path = tmp_path / 'runtime' / 'runtime.db'
    db_bytes = db_path.read_bytes()
    assert b'PRIVATE QUERY MUST NOT PERSIST' not in db_bytes
    assert b'"properties"' not in db_bytes
    conn = sqlite3.connect(db_path)
    stored_payload = conn.execute(
        "SELECT payload_json FROM runtime_events WHERE event_type='resolver.shadow'"
    ).fetchone()[0]
    assert 'query_hash' in stored_payload
    assert 'selected_ids' in stored_payload


def test_corrupt_registry_is_quarantined_and_rebuilt(tmp_path) -> None:
    (tmp_path / 'capability_registry.db').write_bytes(b'not-a-sqlite-database')
    registry = CapabilityRegistry(tmp_path)
    integrity = registry.integrity_check(BRAIN_A)
    assert integrity['ok'] is True
    assert list(tmp_path.glob('capability_registry.db.corrupt-*'))


if __name__ == '__main__':
    import sys

    try:
        import pytest
    except ImportError:
        print('bỏ qua: chưa cài pytest')
        sys.exit(0)
    sys.exit(pytest.main([__file__, '-q']))
