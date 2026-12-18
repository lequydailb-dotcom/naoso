"""TaskSkillTurn: when an owner turn opens a task skill scope, and how it closes it.

Everything runs on local SQL and files; no model is called. The longest test
lifts the real run_turn coroutine out of main.py and gives it a stub _do_turn,
which proves the owner wiring and the finally block. It does not cover engine
choice, provider dispatch, native or HTTP propagation, or account readiness.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ast
import asyncio
import contextvars
import copy
import importlib
import importlib.util
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import context_runtime as CR
from lazy_skill_runtime import LazySkillSource
import mcp_hub
import skill_router
import test_improvement_task_skill_scope as fixture
import turn_context as TC

SNAPSHOT_ON = {'context_runtime': {'task_skill_snapshot': {'enabled': True}}}
INERT_API_KEY = 'inert-unit-key-never-sent'

# Settings that must leave the snapshot off, each with no route changes.
SNAPSHOT_OFF_SETTINGS = (
    {},
    {'context_runtime': {}},
    {'context_runtime': False},
    {'context_runtime': {'task_skill_snapshot': None}},
    {'context_runtime': {'task_skill_snapshot': {'enabled': False}}},
    {'context_runtime': {'task_skill_snapshot': {'enabled': 1}}},
    {'context_runtime': {'task_skill_snapshot': {'enabled': 'true'}}},
)
# Routes that must skip the snapshot even with it switched on.
NON_HUB_ROUTES = (
    {'provider_kind': 'cli'},
    {'provider_kind': 'oauth'},
    {'tool_provider': False},
    {'hub_enabled': False},
    {'api_key': ''},
    {'api_key': None},
)


def do_nothing(*args, **kwargs):
    return None


class JobSkillTurnTests(unittest.IsolatedAsyncioTestCase):
    new_turn = fixture.JobSkillRealmTests.new_turn
    restart_rounds = fixture.JobSkillRealmTests.restart_rounds
    close_realms = fixture.JobSkillRealmTests.close_realms
    events = fixture.JobSkillRealmTests.events

    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_task_skill_turn'),
            'actual host task-skill turn lifecycle missing',
        )
        self.turn_module = importlib.import_module('improvement_task_skill_turn')
        fixture.JobSkillRealmTests.setUp(self)
        self.lifecycle = self.turn_module.TaskSkillTurn()
        self.addCleanup(self.lifecycle.close)

    def start_options(self, turn_token):
        return {
            'provider_kind': 'api',
            'tool_provider': True,
            'hub_enabled': True,
            'api_key': INERT_API_KEY,
            'root': self.brain,
            'turn_token': turn_token,
            'runtime': self.runtime,
            'trace': self.trace,
            'assets_factory': lambda: self.assets,
        }

    async def start(self, settings=None, **changes):
        options = self.start_options(self.turn)
        options.update(changes)
        if settings is None:
            settings = SNAPSHOT_ON
        return await self.lifecycle.start(settings, **options)

    async def cancel_twice(self, task):
        task.cancel()
        await asyncio.sleep(0.03)
        task.cancel()
        await asyncio.sleep(0.03)

    # Which turns get a scope ---------------------------------------------------

    async def test_disabled_absent_malformed_native_and_nonhub_routes_do_no_factory_import_or_capture(
        self,
    ):
        cases = [(settings, {}) for settings in SNAPSHOT_OFF_SETTINGS]
        cases += [(SNAPSHOT_ON, route) for route in NON_HUB_ROUTES]
        real_import = __import__

        def import_without_scope(name, *args, **kwargs):
            if name == 'improvement_task_skill_scope':
                raise AssertionError('disabled path imported scope')
            return real_import(name, *args, **kwargs)

        with (
            patch('builtins.__import__', side_effect=import_without_scope),
            patch.object(
                self.m,
                '_inventory',
                side_effect=AssertionError('disabled path scanned owner files'),
            ),
        ):
            for settings, route in cases:
                with self.subTest(settings=settings, changes=route):
                    scope = await self.start(
                        settings,
                        assets_factory=lambda: self.fail('disabled path constructed M0'),
                        **route,
                    )
                    self.assertIsNone(scope)
        self.assertIsNone(self.m.current(self.brain))
        self.assertEqual(self.events('ordinary_task_skill_scope'), [])

    async def test_actual_selected_api_binds_on_event_loop_and_lazy_hub_metadata_share_pin(self):
        _, endpoints = mcp_hub._builtin_tools('full', self.brain)
        use_skill = endpoints['naota_use_skill']['call']
        scope = await self.start()
        self.assertIs(
            self.m.current(self.brain), scope, 'thread-local bind would not propagate to event loop'
        )
        with patch.object(
            self.registry, 'refresh_skills', side_effect=AssertionError('global task projection')
        ):
            choice = await asyncio.to_thread(
                LazySkillSource(self.registry).resolve, self.brain, 'report'
            )
        self.assertEqual(choice.action, 'load')
        self.path.write_bytes(self.header + b'New mutable ordinary body.')
        with patch('skill_usage.bump') as usage_bump:
            body = await use_skill({'name': 'report'})
        self.assertEqual(body, self.original.decode().replace('\r\n', '\n'))
        self.assertTrue(choice.context_item.source_ref.endswith(scope.read('report').content_hash))
        self.assertEqual(
            skill_router.list_enabled_meta(self.brain, 'en')[0]['name'], 'English report'
        )
        self.assertEqual(len(self.events('ordinary_task_skill_asset')), 1)
        usage_bump.assert_called_once_with(self.brain, 'report')

    # Closing and failing -------------------------------------------------------

    async def test_close_invalidates_copied_context_before_reset_and_is_idempotent(self):
        scope = await self.start()
        copied_context = contextvars.copy_context()
        self.lifecycle.close()
        self.lifecycle.close()
        self.assertIsNone(self.m.current(self.brain))
        with self.assertRaises(self.m.ScopeUnavailable):
            copied_context.run(self.m.current, self.brain)
        self.assertTrue(scope._closed)

    async def test_scope_open_failure_propagates_without_binding_or_mutable_fallback(self):
        with patch.object(
            self.m.TaskSkillScope,
            'open',
            side_effect=self.m.ScopeUnavailable('controlled-open-failure'),
        ):
            with self.assertRaises(self.m.ScopeUnavailable):
                await self.start()
        self.assertIsNone(self.m.current(self.brain))
        self.assertEqual(self.events('ordinary_task_skill_scope'), [])

    async def test_factory_failure_keeps_context_unbound(self):
        def failing_factory():
            raise ValueError('controlled-factory-failure')

        with self.assertRaises(ValueError):
            await self.start(assets_factory=failing_factory)
        self.assertIsNone(self.m.current(self.brain))
        self.lifecycle.close()

    # Cancelling while the capture thread is still working ----------------------

    async def test_cancelled_slow_capture_settles_real_thread_and_closes_owner_before_reraising(
        self,
    ):
        entered, released, settled = threading.Event(), threading.Event(), threading.Event()
        opened = []
        real_open = self.m.TaskSkillScope.open

        def slow_open(*args, **kwargs):
            scope = real_open(*args, **kwargs)
            opened.append(scope)
            entered.set()
            try:
                if not released.wait(5):
                    raise AssertionError('test did not release actual capture thread')
                return scope
            finally:
                settled.set()

        with patch.object(self.m.TaskSkillScope, 'open', side_effect=slow_open):
            task = asyncio.create_task(self.start())
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 3))
                await self.cancel_twice(task)
                self.assertFalse(task.done(), 'caller cancellation must not abandon capture worker')
                self.assertFalse(settled.is_set())
                released.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), 3)
                self.assertTrue(settled.is_set())
                self.assertEqual(len(opened), 1)
                self.assertTrue(
                    opened[0]._closed, 'cancelled start must retain and close returned owner'
                )
                with self.assertRaises(self.m.ScopeUnavailable):
                    opened[0].read('report')
                self.assertIsNone(self.m.current(self.brain))
            finally:
                released.set()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

    async def test_cancelled_failing_capture_settles_but_keeps_caller_cancellation(self):
        entered, released, settled = threading.Event(), threading.Event(), threading.Event()

        def factory_failing_after_release():
            entered.set()
            try:
                if not released.wait(5):
                    raise AssertionError('capture worker not released')
                raise ValueError('controlled-capture-failure-after-stop')
            finally:
                settled.set()

        task = asyncio.create_task(self.start(assets_factory=factory_failing_after_release))
        try:
            self.assertTrue(await asyncio.to_thread(entered.wait, 3))
            task.cancel()
            await asyncio.sleep(0.02)
            task.cancel()
            await asyncio.sleep(0.02)
            self.assertFalse(task.done())
            self.assertFalse(settled.is_set())
            released.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 3)
            self.assertTrue(settled.is_set())
            self.assertFalse(self.lifecycle._starting)
            self.assertIsNone(self.m.current(self.brain))
        finally:
            released.set()
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)

    # The real run_turn from main.py --------------------------------------------

    def compiled_run_turn(self):
        main_tree = ast.parse((ROOT / 'server' / 'main.py').read_text(encoding='utf-8'))
        matches = [
            node
            for node in ast.walk(main_tree)
            if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_turn'
        ]
        self.assertEqual(len(matches), 1)
        run_turn = copy.deepcopy(matches[0])
        run_turn.decorator_list = []
        module = ast.fix_missing_locations(ast.Module(body=[run_turn], type_ignores=[]))
        return compile(module, '<actual-main-run-turn>', 'exec')

    def run_turn_globals(self, do_turn, send_raw):
        """Stand-ins for every main.py global run_turn touches besides the scope code."""
        return {
            'context_runtime': CR,
            'turn_context': TC,
            'asyncio': asyncio,
            'time': time,
            'TaskSkillTurn': self.turn_module.TaskSkillTurn,
            'improvement_task_skill_turn': self.turn_module,
            '_resonance_turn_agent': lambda *args: None,
            '_session_assistant': lambda *args: '',
            'store': SimpleNamespace(get_session=lambda *_: {}),
            'cfgmod': SimpleNamespace(read_settings=lambda: {'recall': {'enabled': False}}),
            'WEB_CHAT_PREFIX': 'web:',
            '_brain_root': lambda *_: str(self.brain),
            'luot_dang_chay': SimpleNamespace(
                bat_dau=lambda *a, **kw: 'fixture-job', ket_thuc=do_nothing
            ),
            'steer_inbox': SimpleNamespace(
                INBOX=SimpleNamespace(open=lambda *a: 'fixture-steer', close=lambda *a: [])
            ),
            '_engine_outcome_reset': do_nothing,
            '_do_turn': do_turn,
            '_resonance_after_turn': do_nothing,
            '_record_quality_shadow': do_nothing,
            '_CONTEXT_RUNTIME': self.runtime,
            'send_raw': send_raw,
            '_engine_outcome_exception': do_nothing,
            '_engine_outcome_turn': do_nothing,
            'localefmt': SimpleNamespace(chu=lambda first, *_: first),
            'tien_trinh_nen': SimpleNamespace(bo_tag=do_nothing),
            '_engine_outcome_pop': lambda *_: {},
            '_CHAT_RUNTIME': SimpleNamespace(finish_job=do_nothing),
        }

    async def test_actual_main_run_turn_passes_owned_tokens_and_closes_on_success_error_or_stop(
        self,
    ):
        run_turn_code = self.compiled_run_turn()
        real_reset = TC.reset
        for outcome in ('success', 'error', 'cancel'):
            with self.subTest(outcome=outcome):
                if outcome != 'success':
                    self.trace, self.turn = self.new_turn()
                scopes, frames, order = [], [], []

                async def do_turn(*args, **kwargs):
                    lifecycle, token = kwargs['_task_skills'], kwargs['_turn_token']
                    self.assertIs(token._binding, TC._CURRENT.get())
                    self.assertIs(CR.current_trace(), self.trace)
                    scope = await lifecycle.start(SNAPSHOT_ON, **self.start_options(token))
                    scopes.append(scope)
                    self.assertIs(self.m.current(self.brain), scope)
                    if outcome == 'error':
                        raise ValueError('controlled-turn-error')
                    if outcome == 'cancel':
                        raise asyncio.CancelledError()
                    return 'inert answer'

                async def send_raw(frame):
                    frames.append(frame)

                def reset_after_scope_closed(token):
                    self.assertTrue(
                        scopes and scopes[0]._closed,
                        'scope must close before actual host turn reset',
                    )
                    order.append('turn_reset')
                    real_reset(token)

                namespace = self.run_turn_globals(do_turn, send_raw)
                exec(run_turn_code, namespace)
                with patch.object(TC, 'reset', side_effect=reset_after_scope_closed):
                    await namespace['run_turn'](
                        'session-owner',
                        'fixture request',
                        str(self.brain),
                        'fixture-tag',
                        self.trace,
                        user_mid=100,
                        user_text='fixture request',
                    )
                self.assertEqual(order, ['turn_reset'])
                self.assertTrue(scopes[0]._closed)
                self.assertIsNone(self.m.current(self.brain))
                self.assertEqual(frames[-1]['type'], 'turn_done')


if __name__ == '__main__':
    unittest.main()
