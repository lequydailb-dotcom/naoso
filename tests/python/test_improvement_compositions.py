"""The real owned compose publication, with storage controls that are openly synthetic.

What is real in the positive cases: consent, Records, Execution, Runner, Tasks, Profile,
evidence, Results, M0, Fernet and the candidate readers. What is synthetic and never
executed: the completed cells of the two-arm fixture, the native packets of the fake
adapter, verifier availability, the format2 selector and the narrow
``profile_qualification`` predicate. So these tests prove nothing about a real CLI, an
image ACK, account, model or config readiness, or any business gain. The default case,
where qualification stays UNKNOWN, runs the same full workflow without that predicate and
must publish no composition. No product or read gate is skipped.

``CompositionTests`` is shared: other files copy ``setUp``, ``new_fixture``,
``close_services``, ``output``, ``adapter``, ``service``, ``compose``, ``rows`` and
``assert_no_composition``. Those call only each other and the module-level helpers.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import importlib
import importlib.util
import json
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import improvement_store as IM
from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
from improvement_native_trace_checks import validate_native_trace
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_profile import OperationProfile
from improvement_operation_runner import OperationRunner
from improvement_operation_tasks import OperationTasks
import usage_index as UI
import usage_store as US
import test_improvement_compose_admission as admission
import test_improvement_native_trace_checks as N
from test_improvement_operation_profile2 import EngineeringOperationBinding

CAPABILITY = 'c' * 64
SUPPORTED = {'supported': True, 'capability_hash': CAPABILITY}
SESSION_ID = 'synthetic-compose-storage'
COMPOSED_TEXT = 'Retain owner rules.\nCheck every subtotal against its controlling source.\n'
LATE_CONTROLS = ('grant', 'source', 'domain', 'product')


def isolated_usage(root):
    """(module, attribute, value) patches that keep usage accounting under ``root``."""
    journal = root / 'compose-usage.jsonl'
    return (
        (US, '_PATH', root / 'compose-usage.json'),
        (US, '_EVENTS_PATH', journal),
        (US, '_TELEMETRY_ERRORS', {}),
        (UI, '_EVENTS_PATH', journal),
        (UI, 'DB_PATH', root / 'compose-usage.db'),
        (UI, '_claude_dir', lambda: str(root / 'empty-claude')),
        (UI, '_codex_dir', lambda: str(root / 'empty-codex')),
    )


def lease_check(execution, owner, operation_id):
    """The ``current`` callback for image decisions: the operation must still hold its lease."""

    def current(connection, joined):
        record = execution._row(connection, owner, operation_id)
        attempt = execution._attempt(connection, record)
        execution._leased(
            connection,
            owner,
            record['id'],
            record['generation'],
            attempt['lease_token'],
            time.time(),
        )
        execution._current(connection, owner, record)
        return 'allow'

    return current


def bind_engineering_profile(profile, receipt):
    with patch('improvement_native_profile.NativeProfileBinding', EngineeringOperationBinding):
        profile.bind_native_runtime(
            object(), environment={'engineering': 'unexecuted binding seam only'}
        )
    profile.options(
        SimpleNamespace(cwd=receipt['path'], session_id=None, _on_stderr=lambda _: None)
    )


def synthetic_signals(profile, model, raw_result):
    """What the profile records from an init, an empty assistant turn and a final result."""
    from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage

    messages = (
        SystemMessage('init', {'session_id': SESSION_ID, 'tools': N.TOOLS[:1]}),
        AssistantMessage([], model=model, session_id=SESSION_ID),
        ResultMessage('success', 1, 1, False, 1, SESSION_ID, result=raw_result),
    )
    signals = profile.observe(messages[0])
    for message in messages[1:]:
        signals += profile.observe(message)
    return signals


class CompositionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.assertIsNotNone(
            importlib.util.find_spec('improvement_compositions'),
            'Actual owned ComposerService publication is absent',
        )
        self.module = importlib.import_module('improvement_compositions')
        self.services = []
        self.addAsyncCleanup(self.close_services)
        self.new_fixture()

    async def close_services(self):
        for service in reversed(self.services):
            await service.close()

    def new_fixture(self):
        self.f = admission.ComposeAdmissionTests()
        self.f.setUp()

        def clean_owner_fixture(fixture=self.f):
            self.assertTrue(fixture.doCleanups(), 'Actual owner fixture cleanup failed')

        self.addCleanup(clean_owner_fixture)
        self.owner = self.f.owner
        self.assets = self.f.assets
        self.store = self.f.store
        self.execution = self.f.execution
        self.saved = self.f.saved
        self.permissions = self.f.f.service
        with closing(self.store._conn()):
            self.data = json.loads(
                self.assets.blobs.read(self.owner.brain_id, self.saved['input_hash'])
            )
        self.pin = copy.deepcopy(self.f.f.f.host_files.engine)
        self.queries = 0
        self.adapter_closes = 0
        self.receipts = []
        # By default the model answers "keep the base"; tests swap in other output.
        self.raw = json.dumps(self.output(keep=True), ensure_ascii=False)
        for module, attribute, value in isolated_usage(self.store.path.parent):
            self.enterContext(patch.object(module, attribute, value))

    def output(self, *, keep=False):
        data = self.data
        decisions = []
        for candidate in data['candidates']:
            tuning = next(
                group for group in data['tuning'] if group['variant'] == candidate['candidate_id']
            )
            first = tuning['observations'][0]
            decisions.append(
                {
                    'candidate_id': candidate['candidate_id'],
                    'target_id': data['baseline']['target_id'],
                    'status': 'dropped' if keep else 'revised',
                    'reason': 'Synthetic unexecuted composition hypothesis.',
                    'observations': [{'ref': first['ref'], 'location': first['location']}],
                }
            )
        answer = {'version': 1, 'kind': 'keep_base' if keep else 'compose', 'decisions': decisions}
        if not keep:
            composed = copy.deepcopy(data['candidates'][0]['patch'])
            composed['replacement'] = COMPOSED_TEXT
            composed['evidence_refs'] = [copy.deepcopy(data['tuning'][0]['observations'][0]['ref'])]
            answer['patch'] = composed
        return answer

    def adapter(self, pin, *, workspace, before_engine_start):
        test = self
        test.assertEqual(pin, self.pin)

        class SyntheticAdapter:
            def verify(self):
                return dict(SUPPORTED)

            async def execute(self, request, receipt, *, on_closing_observations=None):
                manifest = workspace.validate(receipt)
                test.assertEqual(manifest['version'], 2)
                test.assertEqual(manifest['request']['kind'], 'compose')
                test.assertTrue(callable(on_closing_observations))
                test.receipts.append(copy.deepcopy(receipt))
                profile = OperationProfile(
                    pin, workspace, receipt, CAPABILITY, before_query=before_engine_start
                )
                bind_engineering_profile(profile, receipt)
                # This only records the accounting marker through the real owner. It is
                # not a native ACK and no SDK client or provider is ever called.
                await profile.before_query()
                test.queries += 1
                data_hash = manifest['request']['input_hash']
                try:
                    provisional = N.trace(
                        'operation', receipt, pin, system_prompt=profile.system_prompt
                    )
                    profile._native_binding.delivery = N.delivery(
                        'operation', receipt, provisional, profile.user_prompt(), data_hash
                    )
                    signals = synthetic_signals(profile, pin['model'], test.raw)
                    packets = N.trace('operation', receipt, pin, signals, profile.system_prompt)
                    ready = next(
                        packet['body']
                        for packet in packets
                        if packet['body']['type'] == 'worker_ready'
                    )
                    ready['capability_hash'] = CAPABILITY
                    validated = validate_native_trace(
                        packets,
                        kind='operation',
                        receipt=receipt,
                        pin=pin,
                        capability_hash=CAPABILITY,
                        system_prompt=profile.system_prompt,
                        user_prompt=profile.user_prompt(),
                        data_hash=data_hash,
                    )
                    scope = attempt_scope(
                        kind='operation',
                        brain_id=test.owner.brain_id,
                        receipt=receipt,
                        config_pin=pin,
                        capability_hash=CAPABILITY,
                    )
                    current = lease_check(test.execution, test.owner, receipt['operation_id'])
                    decisions = NativeImageDecisionStore(test.assets)
                    for joined in validated['joins']:
                        decisions.persist(test.owner, joined, scope_hash=scope, current=current)
                    for packet in packets:
                        yield packet
                    # Run the real closing callback, but with nothing in it: every packet
                    # has already gone to the runner, and none may arrive twice.
                    await on_closing_observations(())
                finally:
                    test.adapter_closes += 1

        return SyntheticAdapter()

    def service(self, *, qualified_storage=True, format2=True):
        if format2:
            self.enterContext(patch('improvement_native_formats.input_version', return_value=2))
        self.enterContext(
            patch.object(ClaudeOperationAdapter, 'verify', return_value=dict(SUPPORTED))
        )
        if qualified_storage:
            # A narrow, deterministic predicate. There is no registry entry, no capability
            # change, no observer swap and no product gate bypass.
            def storage_qualification(pin, platform):
                self.assertEqual(pin, self.pin)
                self.assertIn(platform, ('win32', 'linux', 'darwin'))
                return 'f' * 64

            self.enterContext(
                patch(
                    'improvement_native_qualifications.profile_qualification',
                    side_effect=storage_qualification,
                )
            )
        runner = OperationRunner(self.execution, adapter_factory=self.adapter)
        service = self.module.ComposerService(
            self.execution, OperationTasks(self.execution, runner)
        )
        self.services.append(service)
        return service

    async def compose(
        self, service, *, key='owner-compose-publication', owner=None, authorization=None
    ):
        return await service.compose(
            self.owner if owner is None else owner,
            self.saved['authorization_id'] if authorization is None else authorization,
            expected_generation=self.saved['experiment_generation'],
            event_key=key,
        )

    def rows(self, table):
        return self.f.f.rows(table)

    def assert_no_composition(self):
        self.assertEqual(self.rows('improvement_compositions'), [])
        ordinals = [row['ordinal'] for row in self.rows('improvement_skill_candidates')]
        self.assertEqual(ordinals, [1, 2])

    def skill_bytes(self):
        return self.f.f.f.host_files.skill.read_bytes()

    def assert_nothing_dispatched(self):
        self.assertEqual(self.rows('improvement_operations'), [])
        self.assertEqual(self.queries, 0)
        self.f.assert_no_new_call()
        self.assert_no_composition()

    def check_verdicts(self, service, operation_id):
        report = service.products.read(self.owner, operation_id, 1)
        self.assertEqual(report['version'], 2)
        return {check['id']: check['verdict'] for check in report['checks']}

    async def test_false_verification_legacy_format_foreign_account_owner_and_off_refuse_before_operation_or_call(
        self,
    ):
        service = self.service(format2=False)
        verify = (ClaudeOperationAdapter, 'verify')
        with patch.object(*verify, side_effect=AssertionError('Legacy format reached verifier')):
            with self.assertRaisesRegex(ValueError, 'compose_native_input2_required'):
                await self.compose(service, key='compose-legacy-format-refused')
        with patch('improvement_native_formats.input_version', return_value=2):
            with patch.object(*verify, return_value={'supported': False}):
                with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                    await self.compose(service, key='compose-false-verification-refused')
            foreign = self.f.f.f.host_files.other
            with self.assertRaises(admission.DENIED):
                await self.compose(service, key='compose-foreign-refused', owner=foreign)
            self.assets.set_policy(
                self.owner, 'off', expected_version=0, event_key='compose-disabled-before-admission'
            )
            with patch.object(*verify, side_effect=AssertionError('Off reached verifier')):
                with self.assertRaises(admission.DENIED):
                    await self.compose(service, key='compose-off-refused')
        self.assert_nothing_dispatched()

    async def test_default_unknown_native_qualification_refuses_full_workflow_publication(self):
        service = self.service(qualified_storage=False)
        try:
            result = await self.compose(service)
        except admission.DENIED:
            result = None
        if result is not None:
            self.assertEqual(result['status'], 'native_incomplete', result)
        (operation,) = self.rows('improvement_operations')
        self.assertEqual(operation['status'], 'completed')
        self.assertEqual(
            self.check_verdicts(service, operation['id'])['native_qualification'], 'unknown'
        )
        self.assertEqual(self.queries, 1)
        self.assert_no_composition()

    async def test_actual_one_shot_retain_base_cold_replay_and_new_signal_cannot_compose_again(
        self,
    ):
        service = self.service()
        skill_before = self.skill_bytes()
        result = await self.compose(service)
        self.assertEqual(result['status'], 'keep_base', result)
        self.assertEqual(result['candidates'], [])
        self.assertIs(result['business_proof'], False)
        (composition,) = self.rows('improvement_compositions')
        self.assertEqual(composition['id'], result['composition_id'])
        self.assertEqual(composition['outcome'], 'keep_base')
        self.assertIsNone(composition['candidate_id'])
        self.assertEqual(self.queries, 1)
        self.assertEqual(self.adapter_closes, 1)
        self.assertEqual(self.skill_bytes(), skill_before)
        self.assertEqual(len(self.rows('improvement_operations')), 1)
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='compose-off-after-published-outcome'
        )
        # A second service over the same tasks and execution: the replay has to come from
        # durable state, not from the first service's in-memory join.
        cold = self.module.ComposerService(self.execution, service.tasks)
        self.services.append(cold)
        no_decrypt = AssertionError('Cold replay must not decrypt')
        with patch.object(self.assets.blobs, 'read', side_effect=no_decrypt):
            self.assertEqual(await self.compose(cold), result)
        self.assertEqual(self.queries, 1)
        with self.assertRaises(admission.DENIED):
            await self.compose(service, key='compose-second-event-is-not-new-consent')
        self.assertEqual(len(self.rows('improvement_compositions')), 1)

    async def test_actual_proposal_three_has_typed_v2_provenance_without_edit_or_semantic_authority(
        self,
    ):
        service = self.service()
        self.raw = json.dumps(self.output(), ensure_ascii=False)
        skill_before = self.skill_bytes()
        result = await self.compose(service)
        self.assertEqual(result['status'], 'candidate_staged', result)
        self.assertEqual(len(result['candidates']), 1)
        self.assertFalse(result['business_proof'])

        candidates = self.rows('improvement_skill_candidates')
        self.assertEqual([row['ordinal'] for row in candidates], [1, 2, 3])
        staged = candidates[-1]
        self.assertEqual(staged['id'], result['candidates'][0]['candidate_id'])
        self.assertEqual(staged['semantic_status'], 'unreviewed')
        self.assertIsNone(staged['authority_id'])
        self.assertIsNone(staged['authority_generation'])

        (composition,) = self.rows('improvement_compositions')
        expected_links = {
            'authorization_id': self.saved['authorization_id'],
            'input_hash': self.saved['input_hash'],
            'basis_hash': self.saved['basis_hash'],
            'candidate_id': staged['id'],
            'outcome': 'candidate',
        }
        for column, wanted in expected_links.items():
            self.assertEqual(composition[column], wanted)

        verdicts = self.check_verdicts(service, result['operation_id'])
        self.assertEqual(
            verdicts['native_qualification'],
            'pass',
            'Explicit synthetic qualification predicate only',
        )
        self.assertEqual(verdicts['actual_reasoning'], 'unknown')
        self.assertEqual(verdicts['actual_input_use'], 'unknown')
        artifact = service.products.artifact(self.owner, result['operation_id'], 1)
        self.assertEqual(artifact.decode(), self.raw)

        with closing(self.store._conn()) as connection:
            result_row = connection.execute(
                'SELECT * FROM improvement_operation_results WHERE id=?',
                (composition['result_id'],),
            ).fetchone()
            self.assertEqual(
                composition['output_hash'],
                result_row['blob_hash'],
                'Output link names the report, not raw artifact',
            )
            authoring = self.execution.plans.authoring
            state = authoring._state(
                connection,
                self.owner,
                staged['experiment_id'],
                staged['target_id'],
                staged['base_revision_id'],
                staged['base_hash'],
            )
            observed, raw_target = authoring.observe(self.owner, state['target'])
            proposal = authoring.read_proposal(
                connection, self.owner, staged, state, observed, raw_target
            )
        provenance = proposal['provenance']
        self.assertEqual(provenance['version'], 2)
        self.assertEqual(provenance['composition_id'], composition['id'])
        self.assertIsNone(provenance['owner_request_event'])
        self.assertEqual(provenance['dependency_status'], 'unresolved')
        self.assertEqual(proposal['patch'], self.output()['patch'])
        self.assertEqual(self.skill_bytes(), skill_before)
        self.assertEqual((self.queries, self.adapter_closes), (1, 1))
        self.assertEqual(
            len(self.rows('improvement_generated_candidates')),
            0,
            'Compose is not a forged third proposal',
        )

    async def test_malformed_output_has_no_repair_second_compose_or_partial_proposal(self):
        service = self.service()
        self.raw = '```json\n{"version":1,"kind":"compose"}\n```'
        result = await self.compose(service)
        self.assertEqual(result['status'], 'invalid_output', result)
        self.assertEqual(result['candidates'], [])
        self.assertEqual(self.queries, 1)
        kinds = [row['kind'] for row in self.rows('improvement_operations')]
        self.assertEqual(kinds, ['compose'])
        self.assert_no_composition()
        # Replaying returns the same answer; a new event key does not buy a second sample.
        self.assertEqual(await self.compose(service), result)
        with self.assertRaises(admission.DENIED):
            await self.compose(service, key='invalid-compose-cannot-resample')
        self.assertEqual(self.queries, 1)

    async def test_revoke_pending_before_verification_cannot_create_or_restore_a_compose(self):
        service = self.service()
        self.permissions.revoke(
            self.owner,
            self.saved['authorization_id'],
            expected_generation=1,
            event_key='compose-consent-revoked-before-service',
        )
        no_verify = AssertionError('Revoked consent reached verifier')
        with patch.object(ClaudeOperationAdapter, 'verify', side_effect=no_verify):
            with self.assertRaises(admission.DENIED):
                await self.compose(service)
        self.assert_nothing_dispatched()

    def apply_late_change(self, control, connection, product, protected, original_bytes):
        """Change one thing the final publication transaction must notice."""
        if control == 'grant':
            connection.execute(
                "UPDATE improvement_compose_grants SET status='revoked',generation=2,revoked_at=? "
                'WHERE authorization_id=?',
                (time.time(), self.saved['authorization_id']),
            )
        elif control == 'source':
            protected.write_bytes(
                original_bytes + b'\nLate protected owner-source refusal control.\n'
            )
        elif control == 'domain':
            self.assets._event(
                connection,
                self.owner,
                'native-qualification:' + 'a' * 64,
                'native_qualification_session',
                {'run_hash': 'a' * 64},
                {'unanchored_control_fixture': True},
            )
        else:
            connection.execute(
                "UPDATE agent_calls SET mirror_ref='foreign-compose-product' WHERE id=?",
                (product['call']['id'],),
            )

    async def test_late_grant_source_domain_or_actual_product_drift_rolls_back_publication(self):
        for position, control in enumerate(LATE_CONTROLS):
            with self.subTest(control=control):
                if position:
                    self.new_fixture()
                service = self.service()
                self.raw = json.dumps(self.output(), ensure_ascii=False)
                real_fence = service._product_fence
                protected = self.f.f.f.host_files.protected
                original_bytes = protected.read_bytes()
                applied = []

                def fence_then_change(connection, principal, product):
                    fenced = real_fence(connection, principal, product)
                    if not applied:
                        applied.append(control)
                        self.apply_late_change(
                            control, connection, product, protected, original_bytes
                        )
                    return fenced

                try:
                    with (
                        patch.object(service, '_product_fence', side_effect=fence_then_change),
                        self.assertRaises(admission.DENIED),
                    ):
                        await self.compose(service)
                    self.assertEqual(
                        applied,
                        [control],
                        'Control must reach the actual product/final-Tx boundary',
                    )
                    self.assertEqual(self.queries, 1)
                    self.assert_no_composition()
                    grant = self.permissions.get(self.owner, self.saved['authorization_id'])
                    self.assertEqual(
                        grant['status'],
                        'active',
                        'Injected SQL authority mutation must roll back with publication',
                    )
                    event_kinds = [row['operation'] for row in self.rows('improvement_events')]
                    self.assertNotIn('native_qualification_session', event_kinds)
                    mirror_refs = [row['mirror_ref'] for row in self.rows('agent_calls')]
                    self.assertNotIn('foreign-compose-product', mirror_refs)
                finally:
                    protected.write_bytes(original_bytes)
                    await service.close()


if __name__ == '__main__':
    unittest.main()
