"""Lifecycle of the task skill snapshot during an ordinary owner turn, using only local
SQL and files; no model is ever asked anything.

The main test pulls the real run_turn out of server/main.py through its AST and runs it
with a harmless _do_turn. That proves the owner wiring and the finally block. It does not
prove engine choice, provider dispatch, native or HTTP propagation, or account readiness.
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
INERT_KEY = 'inert-unit-key-never-sent'

# Settings that must leave the snapshot off, each paired with no route change.
SNAPSHOT_OFF_SETTINGS = (
    {},
    {'context_runtime': {}},
    {'context_runtime': False},
    {'context_runtime': {'task_skill_snapshot': None}},
    {'context_runtime': {'task_skill_snapshot': {'enabled': False}}},
    {'context_runtime': {'task_skill_snapshot': {'enabled': 1}}},
    {'context_runtime': {'task_skill_snapshot': {'enabled': 'true'}}},
)
# Routes that must skip the snapshot even with the setting on.
ROUTES_WITHOUT_SNAPSHOT = (
    {'provider_kind': 'cli'},
    {'provider_kind': 'oauth'},
    {'tool_provider': False},
    {'hub_enabled': False},
    {'api_key': ''},
    {'api_key': None},
)


def ignore(*args, **kwargs):
    return None


def compile_run_turn():
    """Compile main.run_turn alone, decorators removed, so it can run in a stub namespace."""
    tree = ast.parse((ROOT / 'server' / 'main.py').read_text(encoding='utf-8'))
    matches = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == 'run_turn'
    ]
    run_turn_node = copy.deepcopy(matches[0]) if len(matches) == 1 else None
    if run_turn_node is not None:
        run_turn_node.decorator_list = []
        module = ast.fix_missing_locations(ast.Module(body=[run_turn_node], type_ignores=[]))
        return matches, compile(module, '<actual-main-run-turn>', 'exec')
    return matches, None


class TaskSkillTurnTests(unittest.IsolatedAsyncioTestCase):
    new_turn = fixture.TaskSkillScopeTests.new_turn
    reset_turns = fixture.TaskSkillScopeTests.reset_turns
    close_scopes = fixture.TaskSkillScopeTests.close_scopes
    events = fixture.TaskSkillScopeTests.events

    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_task_skill_turn'),
            'actual host task-skill turn lifecycle missing',
        )
        self.turn_module = importlib.import_module('improvement_task_skill_turn')
        fixture.TaskSkillScopeTests.setUp(self)
        self.lifecycle = self.turn_module.TaskSkillTurn()
        self.addCleanup(self.lifecycle.close)

    def start_arguments(self, token=None):
        return dict(
            provider_kind='api',
            tool_provider=True,
            hub_enabled=True,
            api_key=INERT_KEY,
            root=self.brain,
            turn_token=self.turn if token is None else token,
            runtime=self.runtime,
            trace=self.trace,
            assets_factory=lambda: self.assets,
        )

    async def start(self, settings=None, **changes):
        arguments = self.start_arguments()
        arguments.update(changes)
        chosen = SNAPSHOT_ON if settings is None else settings
        return await self.lifecycle.start(chosen, **arguments)

    async def test_snapshot_off_or_unsupported_route_never_imports_or_scans(
        self,
    ):
        cases = [(settings, {}) for settings in SNAPSHOT_OFF_SETTINGS]
        cases += [(SNAPSHOT_ON, route) for route in ROUTES_WITHOUT_SNAPSHOT]
        builtin_import = __import__

        def refuse_scope_import(name, *args, **kwargs):
            if name == 'improvement_task_skill_scope':
                raise AssertionError('disabled path imported scope')
            return builtin_import(name, *args, **kwargs)

        scan_guard = AssertionError('disabled path scanned owner files')
        with (
            patch('builtins.__import__', side_effect=refuse_scope_import),
            patch.object(self.m, '_inventory', side_effect=scan_guard),
        ):
            for settings, route in cases:
                with self.subTest(settings=settings, changes=route):
                    started = await self.start(
                        settings,
                        assets_factory=lambda: self.fail('disabled path constructed M0'),
                        **route,
                    )
                    self.assertIsNone(started)
        self.assertIsNone(self.m.current(self.brain))
        self.assertEqual(self.events('ordinary_task_skill_scope'), [])

    async def test_api_turn_binds_on_the_event_loop_and_every_reader_shares_one_pin(self):
        _, builtin_routes = mcp_hub._builtin_tools('full', self.brain)
        use_skill = builtin_routes['naota_use_skill']['call']
        started = await self.start()
        self.assertIs(
            self.m.current(self.brain),
            started,
            'thread-local bind would not propagate to event loop',
        )
        projection_guard = AssertionError('global task projection')
        with patch.object(self.registry, 'refresh_skills', side_effect=projection_guard):
            loader = LazySkillSource(self.registry)
            decision = await asyncio.to_thread(loader.resolve, self.brain, 'report')
        self.assertEqual(decision.action, 'load')
        self.path.write_bytes(self.header + b'New mutable ordinary body.')
        with patch('skill_usage.bump') as usage_bump:
            answer = await use_skill({'name': 'report'})
        self.assertEqual(answer, self.original.decode().replace('\r\n', '\n'))
        pinned_hash = started.read('report').content_hash
        self.assertTrue(decision.context_item.source_ref.endswith(pinned_hash))
        english_meta = skill_router.list_enabled_meta(self.brain, 'en')
        self.assertEqual(english_meta[0]['name'], 'English report')
        self.assertEqual(len(self.events('ordinary_task_skill_asset')), 1)
        usage_bump.assert_called_once_with(self.brain, 'report')

    async def test_close_can_run_twice_and_kills_contexts_copied_earlier(self):
        started = await self.start()
        earlier_context = contextvars.copy_context()
        for _ in range(2):
            self.lifecycle.close()
        self.assertIsNone(self.m.current(self.brain))
        with self.assertRaises(self.m.ScopeUnavailable):
            earlier_context.run(self.m.current, self.brain)
        self.assertTrue(started._closed)

    async def test_failed_scope_open_is_raised_and_nothing_is_bound(self):
        open_failure = self.m.ScopeUnavailable('controlled-open-failure')
        with (
            patch.object(self.m.TaskSkillScope, 'open', side_effect=open_failure),
            self.assertRaises(self.m.ScopeUnavailable),
        ):
            await self.start()
        self.assertIsNone(self.m.current(self.brain))
        self.assertEqual(self.events('ordinary_task_skill_scope'), [])

    async def test_store_factory_error_leaves_nothing_bound(self):
        def broken_factory():
            raise ValueError('controlled-factory-failure')

        with self.assertRaises(ValueError):
            await self.start(assets_factory=broken_factory)
        self.assertIsNone(self.m.current(self.brain))
        self.lifecycle.close()

    async def test_cancel_during_a_slow_open_waits_for_the_worker_then_closes_its_scope(
        self,
    ):
        worker_entered = threading.Event()
        may_finish = threading.Event()
        worker_done = threading.Event()
        opened_scopes = []
        real_open = self.m.TaskSkillScope.open

        def slow_open(*args, **kwargs):
            opened = real_open(*args, **kwargs)
            opened_scopes.append(opened)
            worker_entered.set()
            try:
                if not may_finish.wait(5):
                    raise AssertionError('test did not release actual capture thread')
                return opened
            finally:
                worker_done.set()

        with patch.object(self.m.TaskSkillScope, 'open', side_effect=slow_open):
            start_task = asyncio.create_task(self.start())
            try:
                self.assertTrue(await asyncio.to_thread(worker_entered.wait, 3))
                # Cancel twice: the caller is impatient, the worker must still be awaited.
                for _ in range(2):
                    start_task.cancel()
                    await asyncio.sleep(0.03)
                self.assertFalse(
                    start_task.done(), 'caller cancellation must not abandon capture worker'
                )
                self.assertFalse(worker_done.is_set())
                may_finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(start_task), 3)
                self.assertTrue(worker_done.is_set())
                self.assertEqual(len(opened_scopes), 1)
                self.assertTrue(
                    opened_scopes[0]._closed, 'cancelled start must retain and close returned owner'
                )
                with self.assertRaises(self.m.ScopeUnavailable):
                    opened_scopes[0].read('report')
                self.assertIsNone(self.m.current(self.brain))
            finally:
                may_finish.set()
                await asyncio.wait_for(asyncio.gather(start_task, return_exceptions=True), 5)

    def run_turn_namespace(self, fake_do_turn, record_frame):
        """Stand-ins for every main.py global that run_turn touches."""
        return {
            'context_runtime': CR,
            'turn_context': TC,
            'asyncio': asyncio,
            'time': time,
            'TaskSkillTurn': self.turn_module.TaskSkillTurn,
            'improvement_task_skill_turn': self.turn_module,
            '_resonance_turn_agent': ignore,
            '_session_assistant': lambda *args: '',
            'store': SimpleNamespace(get_session=lambda *_: {}),
            'cfgmod': SimpleNamespace(read_settings=lambda: {'recall': {'enabled': False}}),
            'WEB_CHAT_PREFIX': 'web:',
            '_brain_root': lambda *_: str(self.brain),
            'luot_dang_chay': SimpleNamespace(
                bat_dau=lambda *a, **kw: 'fixture-job', ket_thuc=ignore
            ),
            'steer_inbox': SimpleNamespace(
                INBOX=SimpleNamespace(open=lambda *a: 'fixture-steer', close=lambda *a: [])
            ),
            '_engine_outcome_reset': ignore,
            '_do_turn': fake_do_turn,
            '_resonance_after_turn': ignore,
            '_record_quality_shadow': ignore,
            '_CONTEXT_RUNTIME': self.runtime,
            'send_raw': record_frame,
            '_engine_outcome_exception': ignore,
            '_engine_outcome_turn': ignore,
            'localefmt': SimpleNamespace(chu=lambda first, *_: first),
            'tien_trinh_nen': SimpleNamespace(bo_tag=ignore),
            '_engine_outcome_pop': lambda *_: {},
            '_CHAT_RUNTIME': SimpleNamespace(finish_job=ignore),
        }

    async def test_real_run_turn_hands_over_its_tokens_and_closes_the_scope_every_way(
        self,
    ):
        matches, run_turn_code = compile_run_turn()
        self.assertEqual(len(matches), 1)
        for outcome in ('success', 'error', 'cancel'):
            with self.subTest(outcome=outcome):
                if outcome != 'success':
                    self.trace, self.turn = self.new_turn()
                started_scopes = []
                sent_frames = []
                reset_log = []
                real_reset = TC.reset

                async def fake_do_turn(*args, **kwargs):
                    lifecycle = kwargs['_task_skills']
                    token = kwargs['_turn_token']
                    self.assertIs(token._binding, TC._CURRENT.get())
                    self.assertIs(CR.current_trace(), self.trace)
                    started = await lifecycle.start(SNAPSHOT_ON, **self.start_arguments(token))
                    started_scopes.append(started)
                    self.assertIs(self.m.current(self.brain), started)
                    if outcome == 'error':
                        raise ValueError('controlled-turn-error')
                    if outcome == 'cancel':
                        raise asyncio.CancelledError()
                    return 'inert answer'

                async def record_frame(frame):
                    sent_frames.append(frame)

                def reset_after_scope_closed(token):
                    self.assertTrue(
                        started_scopes and started_scopes[0]._closed,
                        'scope must close before actual host turn reset',
                    )
                    reset_log.append('turn_reset')
                    real_reset(token)

                namespace = self.run_turn_namespace(fake_do_turn, record_frame)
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
                self.assertEqual(reset_log, ['turn_reset'])
                self.assertTrue(started_scopes[0]._closed)
                self.assertIsNone(self.m.current(self.brain))
                self.assertEqual(sent_frames[-1]['type'], 'turn_done')

    async def test_cancel_during_a_failing_capture_still_reports_the_cancel(self):
        worker_entered = threading.Event()
        may_finish = threading.Event()
        worker_done = threading.Event()

        def factory_that_fails_late():
            worker_entered.set()
            try:
                if not may_finish.wait(5):
                    raise AssertionError('capture worker not released')
                raise ValueError('controlled-capture-failure-after-stop')
            finally:
                worker_done.set()

        start_task = asyncio.create_task(self.start(assets_factory=factory_that_fails_late))
        try:
            self.assertTrue(await asyncio.to_thread(worker_entered.wait, 3))
            for _ in range(2):
                start_task.cancel()
                await asyncio.sleep(0.02)
            self.assertFalse(start_task.done())
            self.assertFalse(worker_done.is_set())
            may_finish.set()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(start_task), 3)
            self.assertTrue(worker_done.is_set())
            self.assertFalse(self.lifecycle._starting)
            self.assertIsNone(self.m.current(self.brain))
        finally:
            may_finish.set()
            await asyncio.wait_for(asyncio.gather(start_task, return_exceptions=True), 5)


if __name__ == '__main__':
    unittest.main()
