"""Consumers of a bound task skill scope: lazy loading, the router and the MCP hub.

All of them must read the same pinned baseline of a skill for the life of a task,
and when the scope is gone they report it as unavailable instead of quietly
reading the editable file again. The fixture comes from
test_improvement_task_skill_scope.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import ast
import copy
import hashlib
import unittest
from contextlib import contextmanager
from unittest.mock import patch, AsyncMock

import test_improvement_task_skill_scope as fixture
from lazy_skill_runtime import LazySkillSource
import mcp_hub
import skill_router

SCOPE_UNAVAILABLE = 'ERROR: task_skill_scope_unavailable'


class JobSkillConsumerTests(unittest.TestCase):
    setUp = fixture.JobSkillRealmTests.setUp
    new_turn = fixture.JobSkillRealmTests.new_turn
    restart_rounds = fixture.JobSkillRealmTests.restart_rounds
    close_realms = fixture.JobSkillRealmTests.close_realms
    open = fixture.JobSkillRealmTests.open
    events = fixture.JobSkillRealmTests.events

    def bound(self):
        """Open a scope and bind it for the rest of the test."""
        scope = self.open()
        self.addCleanup(self.m.reset, self.m.bind(scope))
        return scope

    def handler(self):
        _, endpoints = mcp_hub._builtin_tools('full', self.brain)
        return endpoints['naota_use_skill']['call']

    @contextmanager
    def attached_here(self):
        """Bind a fresh scope only for the body of the with block."""
        scope = self.open()
        token = self.m.bind(scope)
        try:
            yield scope
        finally:
            self.m.reset(token)

    def resolve(self, query='report', **options):
        return LazySkillSource(self.registry).resolve(self.brain, query, **options)

    def assert_unavailable(self, choice, hub_reply, usage_bump):
        self.assertEqual((choice.action, choice.reason), ('none', 'task_scope_unavailable'))
        self.assertEqual(hub_reply, SCOPE_UNAVAILABLE)
        usage_bump.assert_not_called()

    # Bound scope: everyone sees the pinned baseline -----------------------------

    def test_lazy_and_warmed_hub_share_raw_hash_without_global_registry_write(self):
        use_skill = self.handler()
        revision_before = self.registry.revision(self.brain)
        scope = self.bound()
        lazy = LazySkillSource(self.registry)
        with patch.object(
            self.registry, 'refresh_skills', side_effect=AssertionError('private source')
        ):
            choice = lazy.resolve(self.brain, 'report')
            self.assertEqual(choice.action, 'load')
            self.path.write_bytes(self.header + b'New mutable body.')
            with patch('skill_usage.bump') as usage_bump:
                hub_reply = asyncio.run(use_skill({'name': 'report'}))
            usage_bump.assert_called_once_with(self.brain, 'report')
        self.assertEqual(hub_reply, self.original.decode().replace('\r\n', '\n'))
        original_hash = hashlib.sha256(self.original).hexdigest()
        self.assertTrue(choice.context_item.source_ref.endswith(original_hash))
        self.assertEqual(choice.context_item.metadata['task_scope_hash'], scope.scope_hash)
        self.assertEqual(len(self.events('ordinary_task_skill_asset')), 1)
        self.assertEqual(self.registry.revision(self.brain), revision_before)

    def test_router_metadata_is_frozen_and_header_only_in_bound_task(self):
        self.bound()
        self.path.write_bytes(self.original.replace(b'English report', b'Changed English title'))
        with patch.object(
            skill_router, 'list_skills', side_effect=AssertionError('mutable full reader')
        ):
            listed = skill_router.list_enabled_meta(self.brain, 'en')
        self.assertEqual(listed[0]['name'], 'English report')
        self.assertTrue(listed[0]['enabled'])
        self.assertNotIn('Private original body', str(listed))
        self.assertEqual(self.events('ordinary_task_skill_asset'), [])

    def test_bound_empty_body_is_explicit_none_not_legacy_fallback(self):
        self.path.write_bytes(self.header)
        self.bound()
        choice = self.resolve()
        self.assertEqual((choice.action, choice.reason), ('none', 'body_empty'))

    def test_ambiguous_bound_selection_keeps_frozen_router_metadata(self):
        self.bound()
        choice = self.resolve('use skill unknown', min_score=1)
        # A vague request is not handed back to the old router: nothing gets
        # preloaded, and the router's skill names plus turn suggestions decide.
        self.assertEqual(choice.action, 'none')
        self.path.write_bytes(self.original.replace(b'Bao cao du lieu', b'Changed description'))
        self.assertEqual(
            skill_router.list_enabled_meta(self.brain)[0]['description'], 'Bao cao du lieu'
        )

    # A scope that is gone must not fall back -----------------------------------

    def test_closed_bound_lazy_scope_never_falls_back_and_hub_never_counts(self):
        use_skill = self.handler()
        self.bound().close()
        with patch.object(
            skill_router, 'read_skill_asset', side_effect=AssertionError('mutable read')
        ):
            choice = self.resolve()
            with patch('skill_usage.bump') as usage_bump:
                hub_reply = asyncio.run(use_skill({'name': 'report'}))
        self.assert_unavailable(choice, hub_reply, usage_bump)

    def test_missing_encrypted_pin_cannot_restore_legacy_loader(self):
        use_skill = self.handler()
        scope = self.bound()
        pinned = scope.read('report')
        self.assets.blobs._path(self.owner.brain_id, pinned.content_hash).unlink()
        with patch('skill_usage.bump') as usage_bump:
            choice = self.resolve()
            hub_reply = asyncio.run(use_skill({'name': 'report'}))
        self.assert_unavailable(choice, hub_reply, usage_bump)

    def test_hub_rechecks_scope_after_async_usage_before_returning_body(self):
        use_skill = self.handler()
        scope = self.bound()

        def close_scope_while_counting(*args):
            scope.close()

        with patch('skill_usage.bump', side_effect=close_scope_while_counting):
            hub_reply = asyncio.run(use_skill({'name': 'report'}))
        self.assertEqual(hub_reply, SCOPE_UNAVAILABLE)

    def test_unbound_warmed_hub_still_reads_new_ordinary_bytes(self):
        use_skill = self.handler()
        self.path.write_bytes(self.header + b'Latest ordinary body.')
        with patch('skill_usage.bump'):
            hub_reply = asyncio.run(use_skill({'name': 'report'}))
        self.assertIn('Latest ordinary body.', hub_reply)
        self.assertEqual(self.events('ordinary_task_skill_scope'), [])

    # Hub tool discovery ---------------------------------------------------------

    def test_actual_discovery_uses_private_task_cache_and_inventory_not_global_warm_metadata(self):
        discovery = {'vault_root': self.brain, 'include_plugins': False}

        def use_skill_description(tools):
            return next(tool['description'] for tool in tools if tool['fn'] == 'naota_use_skill')

        async def scenario():
            await mcp_hub.discover_all(**discovery)
            global_cache = dict(mcp_hub._cache)
            self.path.write_bytes(
                self.original.replace(b'Bao cao du lieu', b'Frozen task description')
            )
            with self.attached_here() as scope:
                tools, endpoints = await mcp_hub.discover_all(**discovery)
                # The tool text lists skill names; descriptions come back through
                # find=. Both must read the frozen scope.
                self.assertIn('report', use_skill_description(tools))
                found = await endpoints['naota_use_skill']['call']({'find': 'report du lieu'})
                self.assertIn('Frozen task description', found)
                self.assertEqual(
                    mcp_hub._cache,
                    global_cache,
                    'private descriptor must never update global cache',
                )
                tools_again, endpoints_again = await mcp_hub.discover_all(**discovery)
                self.assertIs(tools_again, tools)
                self.assertIs(endpoints_again, endpoints)
                inventory, _ = mcp_hub.registry_inventory(**discovery)
                self.assertIn('report', use_skill_description(inventory))
                scope.close()
                with self.assertRaises(self.m.ScopeUnavailable):
                    await mcp_hub.discover_all(**discovery)

        with (
            patch.object(mcp_hub, '_cache', {}),
            patch('mcp_store.resolved', return_value=[]),
            patch('mcp_client.discover_resolved', new=AsyncMock(return_value=([], {}))),
            patch('plugins_host.has_tool_hooks', return_value=False),
            patch.object(
                mcp_hub, '_apply_lazy', side_effect=lambda tools, route, *a, **kw: (tools, route)
            ),
        ):
            asyncio.run(scenario())

    def test_discovery_revoked_during_async_connector_read_cannot_publish_or_return_task_tools(
        self,
    ):
        async def scenario():
            with self.attached_here() as scope:

                async def close_scope_during_discovery(*args, **kwargs):
                    scope.close()
                    return [], {}

                with patch('mcp_client.discover_resolved', new=close_scope_during_discovery):
                    with self.assertRaises(self.m.ScopeUnavailable):
                        await mcp_hub.discover_all(vault_root=self.brain, include_plugins=False)
                self.assertEqual(mcp_hub._cache, {})

        with (
            patch.object(mcp_hub, '_cache', {}),
            patch('mcp_store.resolved', return_value=[]),
            patch('plugins_host.has_tool_hooks', return_value=False),
        ):
            asyncio.run(scenario())

    def test_actual_shadow_scheduler_suppresses_live_and_dead_task_projection_publication(self):
        # Compile the real _schedule_registry_shadow from main.py with only its
        # task-tracking hook replaced, and count how often it schedules work.
        main_tree = ast.parse((ROOT / 'server' / 'main.py').read_text(encoding='utf-8'))
        scheduler = next(
            copy.deepcopy(node)
            for node in ast.walk(main_tree)
            if isinstance(node, ast.FunctionDef) and node.name == '_schedule_registry_shadow'
        )
        scheduled = []

        def track_shadow_task(coroutine):
            scheduled.append(True)
            coroutine.close()

        namespace = {'_track_shadow_task': track_shadow_task}
        module = ast.fix_missing_locations(ast.Module(body=[scheduler], type_ignores=[]))
        exec(compile(module, '<actual-shadow-scheduler>', 'exec'), namespace)

        def schedule_shadow():
            namespace['_schedule_registry_shadow'](
                self.trace, str(self.brain), [], {}, 'query', 'openai', 'inert'
            )

        schedule_shadow()
        self.assertEqual(scheduled, [True])
        with self.attached_here() as scope:
            schedule_shadow()
            scope.close()
            schedule_shadow()
        self.assertEqual(
            scheduled, [True], 'neither live nor dead task data may enter global derived source'
        )


if __name__ == '__main__':
    unittest.main()
