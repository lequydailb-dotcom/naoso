"""The lazy skill loader and the hub's naota_use_skill tool both read the task's pinned
skill baseline, and neither quietly falls back to the live, editable file."""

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

SCOPE_GONE = 'ERROR: task_skill_scope_unavailable'
NO_SCOPE_DECISION = ('none', 'task_scope_unavailable')
REPORT_REQUEST = {'name': 'report'}


def tool_description(tools, fn_name='naota_use_skill'):
    return next(tool['description'] for tool in tools if tool['fn'] == fn_name)


def load_function_from_main(name):
    """Compile one top-level function of server/main.py on its own, without importing main."""
    main_source = (ROOT / 'server' / 'main.py').read_text(encoding='utf-8')
    node = next(
        copy.deepcopy(item)
        for item in ast.walk(ast.parse(main_source))
        if isinstance(item, ast.FunctionDef) and item.name == name
    )
    module = ast.fix_missing_locations(ast.Module(body=[node], type_ignores=[]))
    return compile(module, '<actual-shadow-scheduler>', 'exec')


class TaskSkillConsumerTests(unittest.TestCase):
    # Borrow the real fixture so both files exercise the same stores and turn plumbing.
    setUp = fixture.TaskSkillScopeTests.setUp
    new_turn = fixture.TaskSkillScopeTests.new_turn
    reset_turns = fixture.TaskSkillScopeTests.reset_turns
    close_scopes = fixture.TaskSkillScopeTests.close_scopes
    open = fixture.TaskSkillScopeTests.open
    events = fixture.TaskSkillScopeTests.events

    def bound(self):
        """Open a scope and keep it bound until the test ends."""
        task_scope = self.open()
        self.addCleanup(self.m.reset, self.m.bind(task_scope))
        return task_scope

    def handler(self):
        _, builtin_routes = mcp_hub._builtin_tools('full', self.brain)
        return builtin_routes['naota_use_skill']['call']

    @contextmanager
    def bound_here(self):
        task_scope = self.open()
        binding = self.m.bind(task_scope)
        try:
            yield task_scope
        finally:
            self.m.reset(binding)

    def write_body(self, body):
        """Keep the skill header and replace only the body."""
        self.path.write_bytes(self.header + body)

    def edit_original(self, old, new):
        self.path.write_bytes(self.original.replace(old, new))

    def pin_events(self):
        return self.events('ordinary_task_skill_asset')

    def scope_events(self):
        return self.events('ordinary_task_skill_scope')

    def resolve_report(self):
        return LazySkillSource(self.registry).resolve(self.brain, 'report')

    def call_tool(self, use_skill, request=REPORT_REQUEST):
        return asyncio.run(use_skill(request))

    def test_lazy_loader_and_hub_return_the_same_pinned_bytes(self):
        use_skill = self.handler()
        registry_before = self.registry.revision(self.brain)
        task_scope = self.bound()
        loader = LazySkillSource(self.registry)
        refresh_guard = AssertionError('private source')
        with patch.object(self.registry, 'refresh_skills', side_effect=refresh_guard):
            decision = loader.resolve(self.brain, 'report')
            self.assertEqual(decision.action, 'load')
            # Change the file after the pin; the hub must still answer with the pinned text.
            self.write_body(b'New mutable body.')
            with patch('skill_usage.bump') as usage_bump:
                answer = self.call_tool(use_skill)
            usage_bump.assert_called_once_with(self.brain, 'report')
        self.assertEqual(answer, self.original.decode().replace('\r\n', '\n'))
        pinned_hash = hashlib.sha256(self.original).hexdigest()
        self.assertTrue(decision.context_item.source_ref.endswith(pinned_hash))
        self.assertEqual(decision.context_item.metadata['task_scope_hash'], task_scope.scope_hash)
        self.assertEqual(len(self.pin_events()), 1)
        self.assertEqual(self.registry.revision(self.brain), registry_before)

    def test_router_list_inside_a_task_uses_the_frozen_header_only(self):
        self.bound()
        self.edit_original(b'English report', b'Changed English title')
        full_reader_guard = AssertionError('mutable full reader')
        with patch.object(skill_router, 'list_skills', side_effect=full_reader_guard):
            listed = skill_router.list_enabled_meta(self.brain, 'en')
        self.assertEqual(listed[0]['name'], 'English report')
        self.assertTrue(listed[0]['enabled'])
        self.assertNotIn('Private original body', str(listed))
        self.assertEqual(self.pin_events(), [])

    def test_closed_scope_gives_no_fallback_and_no_usage_count(self):
        use_skill = self.handler()
        self.bound().close()
        live_read_guard = AssertionError('mutable read')
        with patch.object(skill_router, 'read_skill_asset', side_effect=live_read_guard):
            decision = self.resolve_report()
            with patch('skill_usage.bump') as usage_bump:
                answer = self.call_tool(use_skill)
        self.assertEqual((decision.action, decision.reason), NO_SCOPE_DECISION)
        self.assertEqual(answer, SCOPE_GONE)
        usage_bump.assert_not_called()

    def test_deleted_sealed_pin_does_not_bring_back_the_old_loader(self):
        use_skill = self.handler()
        pinned = self.bound().read('report')
        self.assets.blobs._path(self.owner.brain_id, pinned.content_hash).unlink()
        with patch('skill_usage.bump') as usage_bump:
            decision = self.resolve_report()
            answer = self.call_tool(use_skill)
        self.assertEqual((decision.action, decision.reason), NO_SCOPE_DECISION)
        self.assertEqual(answer, SCOPE_GONE)
        usage_bump.assert_not_called()

    def test_skill_with_no_body_resolves_to_an_explicit_empty_answer(self):
        self.write_body(b'')
        self.bound()
        decision = self.resolve_report()
        self.assertEqual((decision.action, decision.reason), ('none', 'body_empty'))

    def test_unclear_request_preloads_nothing_and_keeps_frozen_metadata(self):
        self.bound()
        decision = LazySkillSource(self.registry).resolve(
            self.brain, 'use skill unknown', min_score=1
        )
        # A vague request is left to the router's names and the turn's hints; nothing loads.
        self.assertEqual(decision.action, 'none')
        self.edit_original(b'Bao cao du lieu', b'Changed description')
        self.assertEqual(
            skill_router.list_enabled_meta(self.brain)[0]['description'], 'Bao cao du lieu'
        )

    def test_without_a_bound_task_the_hub_reads_the_current_file(self):
        use_skill = self.handler()
        self.write_body(b'Latest ordinary body.')
        with patch('skill_usage.bump'):
            answer = self.call_tool(use_skill)
        self.assertIn('Latest ordinary body.', answer)
        self.assertEqual(self.scope_events(), [])

    def test_hub_checks_the_scope_again_after_the_usage_update(self):
        use_skill = self.handler()
        task_scope = self.bound()

        def close_during_bump(*args):
            task_scope.close()

        with patch('skill_usage.bump', side_effect=close_during_bump):
            answer = self.call_tool(use_skill)
        self.assertEqual(answer, SCOPE_GONE)

    def test_task_discovery_uses_its_own_cache_and_never_the_global_one(self):
        options = {'vault_root': self.brain, 'include_plugins': False}

        async def scenario():
            await mcp_hub.discover_all(**options)
            shared_cache = dict(mcp_hub._cache)
            self.edit_original(b'Bao cao du lieu', b'Frozen task description')
            with self.bound_here() as task_scope:
                tools, routes = await mcp_hub.discover_all(**options)
                # The tool lists skill names; find= supplies descriptions. Both come from the pin.
                self.assertIn('report', tool_description(tools))
                found = await routes['naota_use_skill']['call']({'find': 'report du lieu'})
                self.assertIn('Frozen task description', found)
                self.assertEqual(
                    mcp_hub._cache,
                    shared_cache,
                    'private descriptor must never update global cache',
                )
                tools_again, routes_again = await mcp_hub.discover_all(**options)
                self.assertIs(tools_again, tools)
                self.assertIs(routes_again, routes)
                inventory, _ = mcp_hub.registry_inventory(**options)
                self.assertIn('report', tool_description(inventory))
                task_scope.close()
                with self.assertRaises(self.m.ScopeUnavailable):
                    await mcp_hub.discover_all(**options)

        def keep_lazy_input(tools, route, *args, **kwargs):
            return tools, route

        with (
            patch.object(mcp_hub, '_cache', {}),
            patch('mcp_store.resolved', return_value=[]),
            patch('mcp_client.discover_resolved', new=AsyncMock(return_value=([], {}))),
            patch('plugins_host.has_tool_hooks', return_value=False),
            patch.object(mcp_hub, '_apply_lazy', side_effect=keep_lazy_input),
        ):
            asyncio.run(scenario())

    def test_scope_closed_during_connector_discovery_publishes_nothing(
        self,
    ):
        async def scenario():
            with self.bound_here() as task_scope:

                async def close_mid_discovery(*args, **kwargs):
                    task_scope.close()
                    return [], {}

                with (
                    patch('mcp_client.discover_resolved', new=close_mid_discovery),
                    self.assertRaises(self.m.ScopeUnavailable),
                ):
                    await mcp_hub.discover_all(vault_root=self.brain, include_plugins=False)
                self.assertEqual(mcp_hub._cache, {})

        with (
            patch.object(mcp_hub, '_cache', {}),
            patch('mcp_store.resolved', return_value=[]),
            patch('plugins_host.has_tool_hooks', return_value=False),
        ):
            asyncio.run(scenario())

    def test_shadow_scheduler_skips_live_and_closed_task_data(self):
        scheduled = []

        def record_and_drop(coroutine):
            scheduled.append(True)
            coroutine.close()

        namespace = {'_track_shadow_task': record_and_drop}
        exec(load_function_from_main('_schedule_registry_shadow'), namespace)

        def schedule_once():
            namespace['_schedule_registry_shadow'](
                self.trace, str(self.brain), [], {}, 'query', 'openai', 'inert'
            )

        schedule_once()
        self.assertEqual(scheduled, [True])
        with self.bound_here() as task_scope:
            schedule_once()
            task_scope.close()
            schedule_once()
        self.assertEqual(
            scheduled, [True], 'neither live nor dead task data may enter global derived source'
        )


if __name__ == '__main__':
    unittest.main()
