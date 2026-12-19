"""Which runner owns native evidence, checked against real SQL and usage accounting.

Only the observation2 adapters are synthetic. ``RunnerEvidenceCases`` is shared: other test
classes copy ``setUp``, ``guard``, ``recorder``, ``adapter``, ``run_attempt``, ``rows``,
``read``, ``call`` and three of the tests below. Those pieces therefore call only each
other and the module-level helpers here, never another method of this class.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_operation_runner import OperationRunner
from improvement_telemetry import NativeUsageRecorder
from improvement_trial_runner import TrialRunner
from improvement_claude import ClaudeTrialAdapter
from improvement_operation_adapter import ClaudeOperationAdapter
import test_improvement_trials as T
import test_improvement_operation_execution as O
import test_improvement_native_observation as G
import usage_store as US
import usage_index as UI

SUPPORTED = {'supported': True, 'capability_hash': 'c' * 64}
TRIAL_IDENTITY = ('trial_id', 'attempt', 'input_hash')
OPERATION_IDENTITY = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
ENGINEERING_VIEW = {
    'view_id': 'engineering-view',
    'view_hash': '8' * 64,
    'binding_hash': '9' * 64,
}
ALL_CLOSING_LATE = [(5, 1), (6, 1), (7, 1), (8, 1)]


def usage_state_patches(root):
    """Patches that keep every usage file and native log lookup inside ``root``."""
    events_file = root / 'native-runner-events.jsonl'
    return (
        (US, '_PATH', root / 'native-runner-usage.json'),
        (US, '_EVENTS_PATH', events_file),
        (US, '_TELEMETRY_ERRORS', {}),
        (UI, '_EVENTS_PATH', events_file),
        (UI, 'DB_PATH', root / 'native-runner-index.db'),
        (UI, '_claude_dir', lambda: str(root / 'empty-native')),
        (UI, '_codex_dir', lambda: str(root / 'empty-codex')),
    )


def usage_event(input_tokens):
    return {
        'type': 'usage',
        'usage': {
            'input_tokens': input_tokens,
            'output_tokens': None,
            'cache_read_input_tokens': 0,
            'cache_creation_input_tokens': 0,
        },
        'session_id': 'runner-session',
    }


def terminal_event(transient_error):
    return {
        'type': 'terminal',
        'is_error': transient_error,
        'api_error_status': 503 if transient_error else None,
        'subtype': 'error_during_execution' if transient_error else 'success',
    }


DRAINED_BODY = {
    'type': 'drained',
    'root_terminal': True,
    'debug_exit': True,
    'job_active': 0,
    'guards_closed': True,
    'reason': 'completed',
}


def observed_sequences(case):
    return [sequence for sequence, _ in case.observed]


def sent_packet(case, sequence):
    return next(packet for packet in case.sent if packet['sequence'] == sequence)


def late_flags(case, first_sequence):
    """(sequence, late) for every stored observation from ``first_sequence`` on."""
    return [
        (row['sequence'], row['late']) for row in case.rows() if row['sequence'] >= first_sequence
    ]


class RunnerEvidenceCases:
    def setUp(self):
        is_trial = self.kind == 'trial'
        self.fixture = T.TrialStoreTests() if is_trial else O.OperationExecutionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.owner = self.fixture.owner
        if is_trial:
            self.execution = self.fixture.trials
            self.row = self.fixture.reserve()
            real_materialization = self.execution._materialization

            def view_manifest(*args, **kwargs):
                # Present the trial as a version-4 view materialization.
                manifest = real_materialization(*args, **kwargs)
                return {**manifest, 'version': 4, 'effective_view': dict(ENGINEERING_VIEW)}

            self.enterContext(
                patch.object(self.execution, '_materialization', side_effect=view_manifest)
            )
        else:
            self.execution = self.fixture.execution()
            self.row = self.fixture.reserve(self.execution)
            real_materialize = self.execution.materialize

            def version_two_manifest(*args, **kwargs):
                return {**real_materialize(*args, **kwargs), 'version': 2}

            self.enterContext(
                patch.object(self.execution, 'materialize', side_effect=version_two_manifest)
            )
        self.identifier = self.row[self.kind + '_id']
        self.assets = self.execution.assets

        # State the synthetic adapter and recorder share with the tests.
        self.observed = []
        self.finished = []
        self.sent = []
        self.mode = 'normal'
        self.revoked = False
        self.mutate_interpretation = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.closing_joined = asyncio.Event()
        self.closing_release = asyncio.Event()
        self.closing_release.set()
        self.closed = False

        for module, attribute, value in usage_state_patches(self.assets.store.path.parent):
            self.enterContext(patch.object(module, attribute, value))
        if is_trial:
            self.runner = TrialRunner(
                self.execution,
                context_loader=lambda principal, request: copy.deepcopy(self.fixture.context),
                live_guard=self.guard,
                adapter_factory=self.adapter,
                recorder_factory=self.recorder,
            )
        else:
            self.runner = OperationRunner(
                self.execution, adapter_factory=self.adapter, recorder_factory=self.recorder
            )

    def guard(self, principal, request):
        """Live guard: echo the request's hashes, or a foreign grant once revoked."""
        snapshot = {key: request[key] for key in ('baseline_context_hash', 'target_generations')}
        for pin in ('scope_hash', 'grant_hash', 'engine_config_hash'):
            snapshot[pin] = request['pins'][pin]
        return {**snapshot, 'grant_hash': 'f' * 64} if self.revoked else snapshot

    def recorder(self, *args, **kwargs):
        real_recorder = NativeUsageRecorder(*args, **kwargs)
        test = self

        class SpyRecorder:
            def observe(self, event, *, sequence):
                real_recorder.observe(event, sequence=sequence)
                # Optionally scribble on the event after the real recorder has seen it.
                if test.mutate_interpretation and event.get('type') == 'usage':
                    event['usage']['input_tokens'] = 999
                test.observed.append((sequence, copy.deepcopy(event)))

            def finish(self, status):
                real_recorder.finish(status)
                test.finished.append(status)

        return SpyRecorder()

    def adapter(self, pin, *, before_engine_start, **kwargs):
        test = self

        class ScriptedAdapter:
            """Plays a fixed packet script; ``test.mode`` picks how it ends."""

            def verify(self):
                return dict(SUPPORTED)

            async def execute(self, request, receipt, *, on_closing_observations=None):
                test.assertTrue(
                    callable(on_closing_observations), 'native closing evidence callback missing'
                )
                identity_keys = TRIAL_IDENTITY if test.kind == 'trial' else OPERATION_IDENTITY
                identity = {key: receipt[key] for key in identity_keys}

                def worker(sequence, source_sequence, body):
                    return G.packet(
                        {**identity, **body},
                        sequence=sequence,
                        source='worker',
                        source_sequence=source_sequence,
                    )

                def send(packet):
                    test.sent.append(packet)
                    return packet

                def closing_usage(sequence, source_sequence):
                    return worker(
                        sequence,
                        source_sequence,
                        {'type': 'engine_event', 'event': usage_event(19)},
                    )

                closing_packets = []
                try:
                    if test.mode != 'missing_anchor':
                        yield send(G.offer())
                        yield send(
                            worker(2, 1, {'type': 'worker_ready', 'capability_hash': 'c' * 64})
                        )
                    await before_engine_start()
                    test.entered.set()
                    if test.mode == 'missing_anchor':
                        closing_packets = [closing_usage(9, 7)]
                        return
                    yield send(worker(3, 2, {'type': 'engine_start_requested'}))
                    yield send(worker(4, 3, {'type': 'engine_event', 'event': usage_event(11)}))
                    if test.mode == 'cancel':
                        await test.release.wait()
                    if test.mode == 'timeout':
                        closing_packets = [closing_usage(5, 4)]
                        raise TimeoutError('controlled adapter deadline')
                    if test.mode in ('revoked', 'policy_off'):
                        test.revoked = test.mode == 'revoked'
                        test.assets.set_policy(
                            test.owner, 'off', expected_version=0, event_key='native-runner-off'
                        )
                    terminal = worker(
                        6,
                        5,
                        {
                            'type': 'engine_event',
                            'event': terminal_event(test.mode == 'transient'),
                        },
                    )
                    completion = {'type': 'worker_complete', 'tool_denials': []}
                    if test.kind == 'trial':
                        completion['fixture_events'] = []
                    closing_packets = [
                        closing_usage(5, 4),
                        terminal,
                        worker(7, 6, completion),
                        G.packet(dict(DRAINED_BODY), sequence=8, source_sequence=2),
                    ]
                finally:
                    # Whatever happened, a closing batch is delivered once the test allows it.
                    if not closing_packets and test.mode != 'missing_anchor':
                        closing_packets = [closing_usage(5, 4)]
                    test.closing_joined.set()
                    await test.closing_release.wait()
                    test.sent.extend(copy.deepcopy(closing_packets))
                    test.closed = True
                    await on_closing_observations(tuple(closing_packets))

        return ScriptedAdapter()

    async def run_attempt(self):
        return await self.runner.run(self.owner, self.identifier)

    def rows(self):
        table = 'improvement_' + self.kind + '_observations'
        sql = 'SELECT * FROM ' + table + ' WHERE ' + self.kind + '_id=? ORDER BY sequence'
        with closing(self.execution.store._conn()) as connection:
            return connection.execute(sql, (self.identifier,)).fetchall()

    def read(self, sequence):
        if self.kind == 'trial':
            return self.execution.read_observation(self.owner, self.identifier, 1, sequence)
        return self.runner.evidence.read(self.owner, self.identifier, 1, sequence)

    def call(self):
        return self.execution.ledger.get(self.row['attempts'][0]['call_id'])

    async def test_active_raw_envelopes_and_closing_terminal_use_original_global_sequence(self):
        outcome = await self.run_attempt()
        self.assertTrue(self.closed)
        self.assertEqual(observed_sequences(self), [4, 5, 6])
        self.assertIn(
            'completed', self.finished, 'closing terminal was not consumed before evaluation'
        )
        stored = self.rows()
        self.assertEqual([row['sequence'] for row in stored], list(range(1, 9)))
        self.assertTrue(all(row['late'] == 0 for row in stored))
        self.assertEqual(self.read(5), sent_packet(self, 5))
        self.assertEqual(self.read(5)['body']['event']['usage']['output_tokens'], None)
        result = outcome.get('result')
        self.assertNotEqual(result.get('verdict') if result else None, 'pass')

    async def test_cancel_waits_for_closing_callback_and_keeps_usage_before_lock_release(self):
        self.mode = 'cancel'
        self.closing_release.clear()
        running = asyncio.create_task(self.run_attempt())
        try:
            await asyncio.wait_for(self.entered.wait(), 15)
            running.cancel()
            await asyncio.wait_for(self.closing_joined.wait(), 15)
            running.cancel()
            await asyncio.sleep(0.05)
            # Still held open by the closing callback, despite two cancellations.
            self.assertFalse(running.done())
        finally:
            self.closing_release.set()
            await asyncio.gather(running, return_exceptions=True)
        with self.assertRaises(asyncio.CancelledError):
            await running
        self.assertIn(5, observed_sequences(self))
        self.assertIsNotNone(self.call()['engine_at'])
        self.assertEqual(self.call()['counted'], 1)

    async def test_revoked_closing_batch_is_late_original_writer_history_not_current_success(self):
        self.mode = 'revoked'
        outcome = await self.run_attempt()
        self.assertNotEqual(outcome['status'], 'completed')
        self.assertEqual(observed_sequences(self), [4, 5, 6])
        self.assertEqual(late_flags(self, 5), ALL_CLOSING_LATE)
        self.assertEqual(self.read(5), sent_packet(self, 5))
        self.assertEqual(self.call()['status'], 'interrupted')
        self.assertEqual(self.call()['counted'], 1)

    async def test_sql_policy_off_with_unchanged_live_hashes_still_makes_closing_evidence_late(
        self,
    ):
        self.mode = 'policy_off'
        outcome = await self.run_attempt()
        self.assertFalse(self.revoked, 'fixture must retain unchanged live-guard hashes')
        self.assertNotEqual(outcome['status'], 'completed')
        self.assertEqual(late_flags(self, 5), ALL_CLOSING_LATE)
        self.assertIn(5, observed_sequences(self))

    async def test_active_storage_failure_retains_packet_and_all_closing_usage_then_late(self):
        if self.kind == 'trial':
            writer, method_name = self.execution, 'append_observation'
        else:
            writer, method_name = self.runner.evidence, 'append'
        real_append = getattr(writer, method_name)
        failures = []

        def fail_first_live_write_of_four(principal, identifier, value, **kwargs):
            if value['sequence'] == 4 and not kwargs.get('late') and not failures:
                failures.append(True)
                raise OSError('controlled actual writer unavailable')
            return real_append(principal, identifier, value, **kwargs)

        with patch.object(writer, method_name, side_effect=fail_first_live_write_of_four):
            outcome = await self.run_attempt()
        self.assertEqual(failures, [True])
        self.assertNotEqual(outcome['status'], 'completed')
        self.assertIn(4, observed_sequences(self))
        self.assertIn(5, observed_sequences(self))
        # The failed packet is kept byte for byte and stored later as late history.
        self.assertEqual(self.read(4), sent_packet(self, 4))
        self.assertEqual(late_flags(self, 4), [(4, 1), (5, 1)])

    async def test_absent_anchor_never_invents_history_but_preserves_marked_usage(self):
        self.mode = 'missing_anchor'
        outcome = await self.run_attempt()
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(outcome['status'], 'completed')
        self.assertEqual(
            [(sequence, event['usage']['input_tokens']) for sequence, event in self.observed],
            [(9, 19)],
        )
        self.assertEqual(self.call()['counted'], 1)
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_recorder_mutation_cannot_change_initial_pending_late_bytes(self):
        self.mutate_interpretation = True
        await self.test_active_storage_failure_retains_packet_and_all_closing_usage_then_late()

    async def test_adapter_timeout_settles_closing_usage_without_refund_or_success(self):
        self.mode = 'timeout'
        outcome = await self.run_attempt()
        self.assertEqual(outcome['attempts'][-1]['failure_reason'], 'timeout')
        self.assertEqual(observed_sequences(self), [4, 5])
        self.assertEqual(self.read(5)['body']['event']['usage']['input_tokens'], 19)
        self.assertEqual(self.call()['counted'], 1)
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_concrete_adapter_uses_same_loop_async_verify_and_real_active_authority(self):
        adapter_type = ClaudeTrialAdapter if self.kind == 'trial' else ClaudeOperationAdapter
        captured = {}
        runner_loop = asyncio.get_running_loop()
        store = self.execution.store
        test = self

        def bind(adapter, assets, principal, *, scope_hash, current, lock=None):
            captured.update(
                assets=assets, principal=principal, scope=scope_hash, current=current, lock=lock
            )

        async def verify_async(adapter):
            test.assertIs(asyncio.get_running_loop(), runner_loop)
            captured['same_loop'] = True
            async with captured['lock']:
                with store._Tx(store) as connection:
                    captured['decision'] = captured['current'](connection, None)
                # Switching the policy off must make the same callback refuse.
                test.assets.set_policy(
                    test.owner, 'off', expected_version=0, event_key='native-callback-policy-off'
                )
                with store._Tx(store) as connection:
                    try:
                        captured['current'](connection, {'engineering': 'host validated elsewhere'})
                    except (PermissionError, IM.ConflictError):
                        captured['revoked_refused'] = True
            raise OSError('stop after actual authority callback contract')

        self.runner.adapter_factory = lambda *args, **kwargs: adapter_type(*args, **kwargs)
        with (
            patch.object(adapter_type, 'bind_native_authority', bind, create=True),
            patch.object(adapter_type, 'verify_async', verify_async, create=True),
            patch.object(
                adapter_type,
                'verify',
                side_effect=AssertionError('concrete runner used sync verifier'),
            ),
        ):
            outcome = await self.run_attempt()
        self.assertTrue(captured.get('same_loop'), 'concrete adapter async verification not used')
        self.assertIs(captured['assets'], self.assets)
        self.assertIs(captured['principal'], self.owner)
        self.assertEqual(captured['decision'], 'allow')
        self.assertTrue(captured.get('revoked_refused'))

        subject_table = 'improvement_trials' if self.kind == 'trial' else 'improvement_operations'
        with closing(store._conn()) as connection:
            stored = connection.execute(
                'SELECT request_hash FROM ' + subject_table + ' WHERE id=?', (self.identifier,)
            ).fetchone()
        if self.kind == 'trial':
            engine_config = self.fixture.request['engine_config']
        else:
            engine_config = self.execution.host.selected_engine()
        expected_scope = IM._hash(
            {
                'version': 1,
                'kind': self.kind,
                'brain_id': self.owner.brain_id,
                'subject_id': self.identifier,
                'attempt': 1,
                'request_hash': stored['request_hash'],
                'engine_config_hash': IM._hash(engine_config),
            }
        )
        self.assertEqual(captured['scope'], expected_scope)
        self.assertEqual(outcome['status'], 'not_run')
        self.assertEqual(self.call()['status'], 'refunded')


class TrialNativeRunnerEvidenceTests(RunnerEvidenceCases, unittest.IsolatedAsyncioTestCase):
    kind = 'trial'


class OperationNativeRunnerEvidenceTests(RunnerEvidenceCases, unittest.IsolatedAsyncioTestCase):
    kind = 'operation'

    async def test_closing_transient_terminal_keeps_initial_infrastructure_failure(self):
        self.mode = 'transient'
        outcome = await self.run_attempt()
        self.assertEqual(outcome['status'], 'interrupted')
        self.assertEqual(outcome['attempts'][-1]['failure_reason'], 'native_transient_error')
        self.assertEqual(self.read(6)['body']['event']['api_error_status'], 503)


if __name__ == '__main__':
    unittest.main()
