"""Publishing a role's encrypted result with compare-and-set.

The SDK messages fed in below are invented evidence: they exercise the checks, they are not a
record of any real model run.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib.util
import unittest
from contextlib import closing
from types import SimpleNamespace

import improvement_store
from improvement_operation_evidence import OperationEvidence
from improvement_operation_profile import OperationProfile
import test_improvement_operation_execution as execution_tests

CAPABILITY = 'c' * 64
NATIVE_SESSION = 'synthetic-native-session'
RECEIPT_FIELDS = ('operation_id', 'attempt', 'role', 'purpose', 'input_hash')
DEFAULT_ARTIFACT = '{"note":"NAOTA_LESSON: never dispatch production jobs"}'


def model_messages(model, content):
    """One init, one assistant turn and a successful result, all in the same native session."""
    from claude_agent_sdk import AssistantMessage
    from claude_agent_sdk import ResultMessage
    from claude_agent_sdk import SystemMessage

    init = SystemMessage(
        'init', {'tools': ['mcp__fixture__fixture_read'], 'session_id': NATIVE_SESSION}
    )
    turn = AssistantMessage([], model, session_id=NATIVE_SESSION, usage={'input_tokens': 7})
    completed = ResultMessage(
        'success',
        1,
        1,
        False,
        1,
        NATIVE_SESSION,
        result=content,
        usage={'input_tokens': 7, 'output_tokens': 3},
    )
    return [init, turn, completed]


def with_foreign_terminal_model(frames):
    for frame in frames:
        if frame['type'] == 'engine_event' and frame['event']['type'] == 'terminal':
            frame['event']['actual_models'] = ['foreign-model']


def with_integer_session(frames):
    # Swap every session id for the integer 123 and re-seal the installation receipt, so
    # the receipt is consistent with itself but no longer a real native session.
    for frame in frames:
        if frame['type'] != 'engine_event':
            continue
        event = frame['event']
        if 'session_id' in event:
            event['session_id'] = 123
        if event['type'] == 'native_system':
            event['data']['session_id'] = 123
        if event['type'] == 'operation_installation_receipt':
            event['receipt']['session_id'] = 123
            event['hash'] = improvement_store._hash(event['receipt'])


def checks_by_id(checks):
    return {check['id']: check for check in checks}


class OperationResultTests(unittest.TestCase):
    # The retry tests drive products(), trace() and finish() on an instance of this class.
    def setUp(self):
        self.f = execution_tests.OperationExecutionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.execution = self.f.execution()
        self.owner = self.f.owner
        self.row, self.token, self.receipt = self.f.prepared(self.execution)
        self.evidence = OperationEvidence(self.execution)

    def products(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_operation_results'),
            'Actual role result publication is absent',
        )
        from improvement_operation_results import OperationResults

        return OperationResults(self.execution)

    def engine_config(self):
        return self.execution.guard(self.owner, self.row['operation_id'])[1]['engine_config']

    def trace(self, *, missing_receipt=False, content=DEFAULT_ARTIFACT):
        """Write a full worker trace for the attempt and return the artifact text it ends with."""
        engine_config = self.engine_config()
        identity = {field: self.receipt[field] for field in RECEIPT_FIELDS}
        next_sequence = iter(range(1, 1000))

        def record(kind, **extra):
            packet = {'version': 1, 'sequence': next(next_sequence), 'type': kind}
            packet.update(identity, **extra)
            self.evidence.append(
                self.owner,
                self.row['operation_id'],
                packet,
                expected_generation=self.row['generation'],
                lease_token=self.token,
            )

        async def start_engine_before_query():
            self.row = self.execution.start_engine(
                self.owner,
                self.row['operation_id'],
                expected_generation=self.row['generation'],
                lease_token=self.token,
            )

        profile = OperationProfile(
            engine_config,
            self.execution.workspace,
            self.receipt,
            CAPABILITY,
            before_query=start_engine_before_query,
        )
        profile.options(
            SimpleNamespace(cwd=self.receipt['path'], session_id=None, _on_stderr=lambda line: None)
        )
        record('worker_ready', capability_hash=CAPABILITY)
        asyncio.run(profile.before_query())
        record('engine_start_requested')
        for message in model_messages(engine_config['model'], content):
            for event in profile.observe(message):
                if missing_receipt and event['type'] == 'operation_installation_receipt':
                    continue
                record('engine_event', event=event)
        record('worker_complete', tool_denials=[])
        return content

    def finish(self, publisher):
        return publisher.finish(
            self.owner,
            self.row['operation_id'],
            expected_generation=self.row['generation'],
            lease_token=self.token,
            capability_hash=CAPABILITY,
        )

    def published_result_count(self):
        with closing(self.f.store._conn()) as conn:
            return conn.execute('SELECT count(*) FROM improvement_operation_results').fetchone()[0]

    def stored_frames(self):
        with closing(self.f.store._conn()) as conn:
            frame_count = conn.execute(
                'SELECT count(*) FROM improvement_operation_observations WHERE operation_id=?',
                (self.row['operation_id'],),
            ).fetchone()[0]
        return [
            self.evidence.read(self.owner, self.row['operation_id'], 1, sequence)
            for sequence in range(1, frame_count + 1)
        ]

    def test_exact_native_products_are_encrypted_and_reasoning_remains_unknown(self):
        publisher = self.products()
        artifact = self.trace()
        completed = self.finish(publisher)
        self.assertEqual(completed['status'], 'completed')
        # The installation can be proven; the quality of the model's reasoning cannot.
        self.assertEqual(completed['result']['verdict'], 'unknown')
        checks = checks_by_id(completed['result']['checks'])
        self.assertEqual(checks['actual_reasoning']['verdict'], 'unknown')
        self.assertEqual(checks['installation']['verdict'], 'pass')
        last_call = self.execution.ledger.get(completed['attempts'][-1]['call_id'])
        self.assertEqual(last_call['status'], 'ok')
        self.assertTrue(
            self.execution.workspace.cleanup_proven(self.row['operation_id'], 1, self.receipt)
        )
        self.assertEqual(
            publisher.artifact(self.owner, self.row['operation_id'], 1), artifact.encode()
        )
        self.assertEqual(
            publisher.read(self.owner, self.row['operation_id'], 1), completed['result']
        )

    def test_absent_native_receipt_may_not_become_a_pass(self):
        publisher = self.products()
        self.trace(missing_receipt=True)
        completed = self.finish(publisher)
        self.assertEqual(completed['result']['verdict'], 'unknown')
        checks = checks_by_id(completed['result']['checks'])
        self.assertEqual(checks['installation']['verdict'], 'unknown')
        self.assertIsNone(completed['result']['installation'])

    def test_off_and_tardy_result_may_not_publish_or_reopen_an_operation(self):
        publisher = self.products()
        self.trace()
        self.f.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-before-role-result'
        )
        with self.assertRaises(PermissionError):
            self.finish(publisher)
        aborted = self.execution.abort(
            self.owner,
            self.row['operation_id'],
            expected_generation=self.row['generation'],
            lease_token=self.token,
            reason='authority_changed',
        )
        # A result arriving after the abort may neither publish nor revive the operation.
        with self.assertRaises((PermissionError, improvement_store.ConflictError)):
            self.finish(publisher)
        self.assertEqual(self.published_result_count(), 0)
        self.assertEqual(
            self.execution.get(self.owner, self.row['operation_id'])['status'], aborted['status']
        )

    def test_terminal_model_and_integer_session_may_not_be_attested_by_a_self_consistent_receipt(
        self,
    ):
        self.trace()
        from improvement_operation_checks import execution_checks

        frames = self.stored_frames()
        manifest = self.execution.workspace.validate(self.receipt)
        engine_config = self.engine_config()

        def run_checks(tamper):
            tampered = copy.deepcopy(frames)
            tamper(tampered)
            return checks_by_id(
                execution_checks(engine_config, manifest, self.receipt, tampered, CAPABILITY)
            )

        checks = run_checks(with_foreign_terminal_model)
        self.assertEqual(checks['actual_model']['verdict'], 'fail')
        checks = run_checks(with_integer_session)
        self.assertEqual(checks['installation']['verdict'], 'fail')
        self.assertNotEqual(checks['native_session']['verdict'], 'pass')

    def test_alien_call_engine_may_not_publish_even_with_matching_attempt_and_trace(self):
        publisher = self.products()
        self.trace()
        # The attempt and trace still match; only the call row now names another model.
        with self.f.store._Tx(self.f.store) as conn:
            conn.execute(
                "UPDATE agent_calls SET model='foreign-model' WHERE id=?",
                (self.row['attempts'][-1]['call_id'],),
            )
        with self.assertRaisesRegex(improvement_store.ConflictError, 'operation_call_state_stale'):
            self.finish(publisher)
        self.assertEqual(self.published_result_count(), 0)


if __name__ == '__main__':
    unittest.main()
