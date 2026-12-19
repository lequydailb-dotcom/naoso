"""Native evidence ownership by the trial and operation runners, on real SQL and usage files.

The observation2 adapter is the one scripted part. Other suites borrow pieces of
``RunnerEvidenceCases`` onto their own classes (``setUp``, ``guard``, ``recorder``,
``adapter``, ``run_attempt``, ``rows``, ``read``, ``call`` and three tests), so a
borrowed method may lean only on those same methods and on module-level helpers.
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

CAPABILITY = 'c' * 64
SUPPORTED = {'supported': True, 'capability_hash': CAPABILITY}
IDENTITY_KEYS = {
    'trial': ('trial_id', 'attempt', 'input_hash'),
    'operation': ('operation_id', 'attempt', 'role', 'purpose', 'input_hash'),
}
VIEW_PIN = {'view_id': 'engineering-view', 'view_hash': '8' * 64, 'binding_hash': '9' * 64}
# Sequences 5..8 all arrive in the closing batch; once authority is gone they are late.
CLOSING_ALL_LATE = [(sequence, 1) for sequence in range(5, 9)]
DRAINED = {
    'type': 'drained',
    'root_terminal': True,
    'debug_exit': True,
    'job_active': 0,
    'guards_closed': True,
    'reason': 'completed',
}


def _redirect_usage_state(case, root):
    """Point every usage file and native log lookup at the fixture directory."""
    events = root / 'native-runner-events.jsonl'
    redirects = (
        (US, '_PATH', root / 'native-runner-usage.json'),
        (US, '_EVENTS_PATH', events),
        (US, '_TELEMETRY_ERRORS', {}),
        (UI, '_EVENTS_PATH', events),
        (UI, 'DB_PATH', root / 'native-runner-index.db'),
        (UI, '_claude_dir', lambda: str(root / 'empty-native')),
        (UI, '_codex_dir', lambda: str(root / 'empty-codex')),
    )
    for module, name, value in redirects:
        case.enterContext(patch.object(module, name, value))


def _bump_manifest(case, target, method, extra):
    """Wrap ``target.method`` so every manifest it returns carries ``extra`` on top."""
    real = getattr(target, method)

    def bumped(*args, **kwargs):
        return {**real(*args, **kwargs), **extra}

    case.enterContext(patch.object(target, method, side_effect=bumped))


def _open_subject(case):
    """Build the fixture for ``case.kind`` and reserve one subject on it."""
    if case.kind == 'trial':
        case.fixture = T.TrialStoreTests()
        case.fixture.setUp()
        case.addCleanup(case.fixture.doCleanups)
        case.execution = case.fixture.trials
        case.row = case.fixture.reserve()
        # Present the trial as a version-4 view materialization.
        extra = {'version': 4, 'effective_view': dict(VIEW_PIN)}
        _bump_manifest(case, case.execution, '_materialization', extra)
    else:
        case.fixture = O.OperationExecutionTests()
        case.fixture.setUp()
        case.addCleanup(case.fixture.doCleanups)
        case.execution = case.fixture.execution()
        case.row = case.fixture.reserve(case.execution)
        _bump_manifest(case, case.execution, 'materialize', {'version': 2})


def _reset_script_state(case):
    """Flags and logs shared between the scripted adapter, the spy recorder and the tests."""
    case.observed, case.finished, case.sent = [], [], []
    case.mode = 'normal'
    case.revoked = False
    case.mutate_interpretation = False
    case.entered = asyncio.Event()
    case.release = asyncio.Event()
    case.closing_joined = asyncio.Event()
    case.closing_release = asyncio.Event()
    case.closing_release.set()
    case.closed = False


def _usage(input_tokens):
    counts = {
        'input_tokens': input_tokens,
        'output_tokens': None,
        'cache_read_input_tokens': 0,
        'cache_creation_input_tokens': 0,
    }
    return {'type': 'usage', 'usage': counts, 'session_id': 'runner-session'}


def _terminal(transient):
    if transient:
        return {
            'type': 'terminal',
            'is_error': True,
            'api_error_status': 503,
            'subtype': 'error_during_execution',
        }
    return {'type': 'terminal', 'is_error': False, 'api_error_status': None, 'subtype': 'success'}


class _PacketMaker:
    """Worker packets stamped with the attempt identity taken from the receipt."""

    def __init__(self, kind, receipt):
        self.identity = {key: receipt[key] for key in IDENTITY_KEYS[kind]}

    def worker(self, sequence, source_sequence, body):
        return G.packet(
            {**self.identity, **body},
            sequence=sequence,
            source='worker',
            source_sequence=source_sequence,
        )

    def engine_event(self, sequence, source_sequence, event):
        return self.worker(sequence, source_sequence, {'type': 'engine_event', 'event': event})

    def closing_usage(self, sequence=5, source_sequence=4):
        return self.engine_event(sequence, source_sequence, _usage(19))


def _closing_batch(case, make):
    """The full closing batch of a run that reached its terminal event."""
    complete = {'type': 'worker_complete', 'tool_denials': []}
    if case.kind == 'trial':
        complete['fixture_events'] = []
    return [
        make.closing_usage(),
        make.engine_event(6, 5, _terminal(case.mode == 'transient')),
        make.worker(7, 6, complete),
        G.packet(dict(DRAINED), sequence=8, source_sequence=2),
    ]


def _observed_order(case):
    return [sequence for sequence, _ in case.observed]


def _packet_sent(case, sequence):
    return next(item for item in case.sent if item['sequence'] == sequence)


def _late_from(case, first):
    """(sequence, late) for each stored observation at or after ``first``."""
    return [(row['sequence'], row['late']) for row in case.rows() if row['sequence'] >= first]


class RunnerEvidenceCases:
    def setUp(self):
        _open_subject(self)
        self.owner = self.fixture.owner
        self.identifier = self.row[self.kind + '_id']
        self.assets = self.execution.assets
        _reset_script_state(self)
        _redirect_usage_state(self, self.assets.store.path.parent)
        factories = {'adapter_factory': self.adapter, 'recorder_factory': self.recorder}
        if self.kind == 'trial':
            self.runner = TrialRunner(
                self.execution,
                context_loader=lambda principal, request: copy.deepcopy(self.fixture.context),
                live_guard=self.guard,
                **factories,
            )
        else:
            self.runner = OperationRunner(self.execution, **factories)

    def guard(self, principal, request):
        """Echo the request hashes back; once revoked, report somebody else's grant."""
        live = {name: request[name] for name in ('baseline_context_hash', 'target_generations')}
        pins = request['pins']
        live.update(
            {name: pins[name] for name in ('scope_hash', 'grant_hash', 'engine_config_hash')}
        )
        if self.revoked:
            live['grant_hash'] = 'f' * 64
        return live

    def recorder(self, *args, **kwargs):
        inner = NativeUsageRecorder(*args, **kwargs)
        case = self

        class SpyRecorder:
            def observe(self, event, *, sequence):
                inner.observe(event, sequence=sequence)
                # The real recorder has already seen the event; scribbling now must not
                # reach anything the runner stores.
                if case.mutate_interpretation and event.get('type') == 'usage':
                    event['usage']['input_tokens'] = 999
                case.observed.append((sequence, copy.deepcopy(event)))

            def finish(self, status):
                inner.finish(status)
                case.finished.append(status)

        return SpyRecorder()

    def adapter(self, pin, *, before_engine_start, **kwargs):
        case = self

        class ScriptedAdapter:
            """Replays one fixed packet script; ``case.mode`` decides how it ends."""

            def verify(self):
                return dict(SUPPORTED)

            async def execute(self, request, receipt, *, on_closing_observations=None):
                case.assertTrue(
                    callable(on_closing_observations), 'native closing evidence callback missing'
                )
                make = _PacketMaker(case.kind, receipt)
                anchored = case.mode != 'missing_anchor'
                batch = []

                def sent(packet):
                    case.sent.append(packet)
                    return packet

                try:
                    if anchored:
                        yield sent(G.offer())
                        yield sent(
                            make.worker(
                                2, 1, {'type': 'worker_ready', 'capability_hash': CAPABILITY}
                            )
                        )
                    await before_engine_start()
                    case.entered.set()
                    if not anchored:
                        batch = [make.closing_usage(9, 7)]
                        return
                    yield sent(make.worker(3, 2, {'type': 'engine_start_requested'}))
                    yield sent(make.engine_event(4, 3, _usage(11)))
                    if case.mode == 'cancel':
                        await case.release.wait()
                    if case.mode == 'timeout':
                        batch = [make.closing_usage()]
                        raise TimeoutError('controlled adapter deadline')
                    if case.mode in ('revoked', 'policy_off'):
                        case.revoked = case.mode == 'revoked'
                        case.assets.set_policy(
                            case.owner, 'off', expected_version=0, event_key='native-runner-off'
                        )
                    batch = _closing_batch(case, make)
                finally:
                    # However the script stopped, one closing batch goes out once allowed.
                    if not batch and anchored:
                        batch = [make.closing_usage()]
                    case.closing_joined.set()
                    await case.closing_release.wait()
                    case.sent.extend(copy.deepcopy(batch))
                    case.closed = True
                    await on_closing_observations(tuple(batch))

        return ScriptedAdapter()

    async def run_attempt(self):
        return await self.runner.run(self.owner, self.identifier)

    def rows(self):
        sql = 'SELECT * FROM improvement_%s_observations WHERE %s_id=? ORDER BY sequence' % (
            self.kind,
            self.kind,
        )
        with closing(self.execution.store._conn()) as connection:
            return connection.execute(sql, (self.identifier,)).fetchall()

    def read(self, sequence):
        if self.kind != 'trial':
            return self.runner.evidence.read(self.owner, self.identifier, 1, sequence)
        return self.execution.read_observation(self.owner, self.identifier, 1, sequence)

    def call(self):
        first_call = self.row['attempts'][0]['call_id']
        return self.execution.ledger.get(first_call)

    async def test_active_raw_envelopes_and_closing_terminal_use_original_global_sequence(self):
        outcome = await self.run_attempt()
        self.assertTrue(self.closed)
        self.assertEqual(_observed_order(self), [4, 5, 6])
        self.assertIn(
            'completed', self.finished, 'closing terminal was not consumed before evaluation'
        )
        stored = self.rows()
        self.assertEqual([row['sequence'] for row in stored], list(range(1, 9)))
        self.assertTrue(all(row['late'] == 0 for row in stored))
        self.assertEqual(self.read(5), _packet_sent(self, 5))
        self.assertEqual(self.read(5)['body']['event']['usage']['output_tokens'], None)
        result = outcome.get('result')
        verdict = result.get('verdict') if result else None
        self.assertNotEqual(verdict, 'pass')

    async def test_cancel_waits_for_closing_callback_and_keeps_usage_before_lock_release(self):
        self.mode = 'cancel'
        self.closing_release.clear()
        task = asyncio.create_task(self.run_attempt())
        try:
            await asyncio.wait_for(self.entered.wait(), 15)
            task.cancel()
            await asyncio.wait_for(self.closing_joined.wait(), 15)
            task.cancel()
            await asyncio.sleep(0.05)
            # Two cancellations in, the closing callback still keeps the run alive.
            self.assertFalse(task.done())
        finally:
            self.closing_release.set()
            await asyncio.gather(task, return_exceptions=True)
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIn(5, _observed_order(self))
        self.assertIsNotNone(self.call()['engine_at'])
        self.assertEqual(self.call()['counted'], 1)

    async def test_revoked_closing_batch_is_late_original_writer_history_not_current_success(self):
        self.mode = 'revoked'
        outcome = await self.run_attempt()
        self.assertNotEqual(outcome['status'], 'completed')
        self.assertEqual(_observed_order(self), [4, 5, 6])
        self.assertEqual(_late_from(self, 5), CLOSING_ALL_LATE)
        self.assertEqual(self.read(5), _packet_sent(self, 5))
        self.assertEqual(self.call()['status'], 'interrupted')
        self.assertEqual(self.call()['counted'], 1)

    async def test_sql_policy_off_with_unchanged_live_hashes_still_makes_closing_evidence_late(
        self,
    ):
        self.mode = 'policy_off'
        outcome = await self.run_attempt()
        self.assertFalse(self.revoked, 'fixture must retain unchanged live-guard hashes')
        self.assertNotEqual(outcome['status'], 'completed')
        self.assertEqual(_late_from(self, 5), CLOSING_ALL_LATE)
        self.assertIn(5, _observed_order(self))

    async def test_active_storage_failure_retains_packet_and_all_closing_usage_then_late(self):
        if self.kind == 'trial':
            writer, method = self.execution, 'append_observation'
        else:
            writer, method = self.runner.evidence, 'append'
        real_append = getattr(writer, method)
        failed = []

        def drop_first_live_packet_four(principal, identifier, value, **kwargs):
            if value['sequence'] == 4 and not kwargs.get('late') and not failed:
                failed.append(True)
                raise OSError('controlled actual writer unavailable')
            return real_append(principal, identifier, value, **kwargs)

        with patch.object(writer, method, side_effect=drop_first_live_packet_four):
            outcome = await self.run_attempt()
        self.assertEqual(failed, [True])
        self.assertNotEqual(outcome['status'], 'completed')
        for sequence in (4, 5):
            self.assertIn(sequence, _observed_order(self))
        # The packet that failed to store is kept as sent and lands later as late history.
        self.assertEqual(self.read(4), _packet_sent(self, 4))
        self.assertEqual(_late_from(self, 4), [(4, 1), (5, 1)])

    async def test_absent_anchor_never_invents_history_but_preserves_marked_usage(self):
        self.mode = 'missing_anchor'
        outcome = await self.run_attempt()
        self.assertEqual(self.rows(), [])
        self.assertNotEqual(outcome['status'], 'completed')
        tokens = [(sequence, event['usage']['input_tokens']) for sequence, event in self.observed]
        self.assertEqual(tokens, [(9, 19)])
        self.assertEqual(self.call()['counted'], 1)
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_recorder_mutation_cannot_change_initial_pending_late_bytes(self):
        self.mutate_interpretation = True
        await self.test_active_storage_failure_retains_packet_and_all_closing_usage_then_late()

    async def test_adapter_timeout_settles_closing_usage_without_refund_or_success(self):
        self.mode = 'timeout'
        outcome = await self.run_attempt()
        self.assertEqual(outcome['attempts'][-1]['failure_reason'], 'timeout')
        self.assertEqual(_observed_order(self), [4, 5])
        self.assertEqual(self.read(5)['body']['event']['usage']['input_tokens'], 19)
        self.assertEqual(self.call()['counted'], 1)
        self.assertEqual(self.call()['status'], 'interrupted')

    async def test_concrete_adapter_uses_same_loop_async_verify_and_real_active_authority(self):
        concrete = ClaudeTrialAdapter if self.kind == 'trial' else ClaudeOperationAdapter
        seen = {}
        loop = asyncio.get_running_loop()
        store = self.execution.store
        case = self

        def bind(adapter, assets, principal, *, scope_hash, current, lock=None):
            seen.update(
                assets=assets, principal=principal, scope=scope_hash, current=current, lock=lock
            )

        async def verify_async(adapter):
            case.assertIs(asyncio.get_running_loop(), loop)
            seen['same_loop'] = True
            async with seen['lock']:
                with store._Tx(store) as connection:
                    seen['decision'] = seen['current'](connection, None)
                # After the policy goes off, the very same callback has to refuse.
                case.assets.set_policy(
                    case.owner, 'off', expected_version=0, event_key='native-callback-policy-off'
                )
                with store._Tx(store) as connection:
                    try:
                        seen['current'](connection, {'engineering': 'host validated elsewhere'})
                    except (PermissionError, IM.ConflictError):
                        seen['revoked_refused'] = True
            raise OSError('stop after actual authority callback contract')

        self.runner.adapter_factory = lambda *args, **kwargs: concrete(*args, **kwargs)
        sync_verify = AssertionError('concrete runner used sync verifier')
        with (
            patch.object(concrete, 'bind_native_authority', bind, create=True),
            patch.object(concrete, 'verify_async', verify_async, create=True),
            patch.object(concrete, 'verify', side_effect=sync_verify),
        ):
            outcome = await self.run_attempt()
        self.assertTrue(seen.get('same_loop'), 'concrete adapter async verification not used')
        self.assertIs(seen['assets'], self.assets)
        self.assertIs(seen['principal'], self.owner)
        self.assertEqual(seen['decision'], 'allow')
        self.assertTrue(seen.get('revoked_refused'))

        table = 'improvement_trials' if self.kind == 'trial' else 'improvement_operations'
        with closing(store._conn()) as connection:
            subject = connection.execute(
                'SELECT request_hash FROM ' + table + ' WHERE id=?', (self.identifier,)
            ).fetchone()
        if self.kind == 'trial':
            engine = self.fixture.request['engine_config']
        else:
            engine = self.execution.host.selected_engine()
        scope_fields = {
            'version': 1,
            'kind': self.kind,
            'brain_id': self.owner.brain_id,
            'subject_id': self.identifier,
            'attempt': 1,
            'request_hash': subject['request_hash'],
            'engine_config_hash': IM._hash(engine),
        }
        self.assertEqual(seen['scope'], IM._hash(scope_fields))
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
