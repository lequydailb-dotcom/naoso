"""Compose publication run through the real owned workflow, with openly fake storage seams.

Real in the positive cases: consent, Records, Execution, Runner, Tasks, Profile, the
evidence and Results stores, M0, Fernet and the candidate readers. Fake and never actually
executed: the finished cells of the two-arm fixture, the native packets the scripted
adapter emits, verifier availability, the format2 selector and the narrow
``profile_qualification`` predicate. Nothing here therefore says anything about a real CLI,
an image ACK, an account, model or config being ready, or about business value. The
default case leaves qualification UNKNOWN, runs the whole workflow without the predicate,
and has to end with no composition published. No product gate or read gate is bypassed.

Other files borrow ``setUp``, ``new_fixture``, ``close_services``, ``output``, ``adapter``,
``service``, ``compose``, ``rows`` and ``assert_no_composition`` from ``CompositionTests``,
so those methods may lean only on one another and on the helpers at module level.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import importlib.util
import json
import time
import unittest
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch

import test_improvement_compose_admission as admission
import test_improvement_native_trace_checks as N
import usage_index as UI
import usage_store as US
from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
from improvement_native_trace_checks import validate_native_trace
from improvement_operation_adapter import ClaudeOperationAdapter
from improvement_operation_profile import OperationProfile
from improvement_operation_runner import OperationRunner
from improvement_operation_tasks import OperationTasks
from test_improvement_operation_profile2 import EngineeringOperationBinding

COMPOSER_MODULE = 'improvement_compositions'
INPUT_VERSION = 'improvement_native_formats.input_version'
QUALIFICATION = 'improvement_native_qualifications.profile_qualification'
CAPABILITY = 'c' * 64
SUPPORTED = {'supported': True, 'capability_hash': CAPABILITY}
SESSION_ID = 'synthetic-compose-storage'
COMPOSED_TEXT = 'Retain owner rules.\nCheck every subtotal against its controlling source.\n'
LATE_CONTROLS = ('grant', 'source', 'domain', 'product')
KNOWN_PLATFORMS = ('win32', 'linux', 'darwin')
QUALIFIED_RUN_HASH = 'f' * 64
MALFORMED_ANSWER = '```json\n{"version":1,"kind":"compose"}\n```'


def isolated_usage(root):
    """Patch triples (module, attribute, value) keeping all usage bookkeeping under ``root``."""
    journal = root / 'compose-usage.jsonl'
    claude_logs = str(root / 'empty-claude')
    codex_logs = str(root / 'empty-codex')
    return (
        (US, '_PATH', root / 'compose-usage.json'),
        (US, '_EVENTS_PATH', journal),
        (US, '_TELEMETRY_ERRORS', {}),
        (UI, '_EVENTS_PATH', journal),
        (UI, 'DB_PATH', root / 'compose-usage.db'),
        (UI, '_claude_dir', lambda: claude_logs),
        (UI, '_codex_dir', lambda: codex_logs),
    )


def lease_check(execution, owner, operation_id):
    """Build the ``current`` hook for image decisions: the operation must still own its lease."""

    def still_leased(connection, joined):
        operation = execution._row(connection, owner, operation_id)
        lease_token = execution._attempt(connection, operation)['lease_token']
        identity = (operation['id'], operation['generation'], lease_token)
        execution._leased(connection, owner, *identity, time.time())
        execution._current(connection, owner, operation)
        return 'allow'

    return still_leased


def _require_clean(case, owner_fixture):
    case.assertTrue(owner_fixture.doCleanups(), 'Actual owner fixture cleanup failed')


def _fake_storage_qualification(case):
    """A narrow fixed predicate: no registry entry, no capability edit, no gate bypass."""

    def qualify(pin, platform):
        case.assertEqual(pin, case.pin)
        case.assertIn(platform, KNOWN_PLATFORMS)
        return QUALIFIED_RUN_HASH

    return qualify


def bind_engineering_profile(profile, receipt):
    binding_seam = patch(
        'improvement_native_profile.NativeProfileBinding', EngineeringOperationBinding
    )
    with binding_seam:
        profile.bind_native_runtime(
            object(), environment={'engineering': 'unexecuted binding seam only'}
        )
    sdk_options = SimpleNamespace(cwd=receipt['path'], session_id=None, _on_stderr=lambda _: None)
    profile.options(sdk_options)


def synthetic_signals(profile, model, raw_result):
    """Signals the profile records for an init message, an empty turn and a final result."""
    import claude_agent_sdk as sdk

    conversation = [
        sdk.SystemMessage('init', {'session_id': SESSION_ID, 'tools': N.TOOLS[:1]}),
        sdk.AssistantMessage([], model=model, session_id=SESSION_ID),
        sdk.ResultMessage('success', 1, 1, False, 1, SESSION_ID, result=raw_result),
    ]
    gathered = None
    for message in conversation:
        observed = profile.observe(message)
        gathered = observed if gathered is None else gathered + observed
    return gathered


class ScriptedComposeAdapter:
    """Pretends to be the native adapter and plays back one compose answer from ``case.raw``."""

    def __init__(self, case, pin, workspace, before_engine_start):
        self.case = case
        self.pin = pin
        self.workspace = workspace
        self.before_engine_start = before_engine_start

    def verify(self):
        return dict(SUPPORTED)

    def open_profile(self, receipt):
        profile = OperationProfile(
            self.pin, self.workspace, receipt, CAPABILITY, before_query=self.before_engine_start
        )
        bind_engineering_profile(profile, receipt)
        return profile

    def scripted_packets(self, profile, receipt, data_hash):
        pin = self.pin
        draft = N.trace('operation', receipt, pin, system_prompt=profile.system_prompt)
        user_prompt = profile.user_prompt()
        profile._native_binding.delivery = N.delivery(
            'operation', receipt, draft, user_prompt, data_hash
        )
        signals = synthetic_signals(profile, pin['model'], self.case.raw)
        packets = N.trace('operation', receipt, pin, signals, profile.system_prompt)
        bodies = (packet['body'] for packet in packets)
        ready = next(body for body in bodies if body['type'] == 'worker_ready')
        ready['capability_hash'] = CAPABILITY
        return packets

    def persist_image_decisions(self, profile, receipt, packets, data_hash):
        case = self.case
        checked = validate_native_trace(
            packets,
            kind='operation',
            receipt=receipt,
            pin=self.pin,
            capability_hash=CAPABILITY,
            system_prompt=profile.system_prompt,
            user_prompt=profile.user_prompt(),
            data_hash=data_hash,
        )
        scope_hash = attempt_scope(
            kind='operation',
            brain_id=case.owner.brain_id,
            receipt=receipt,
            config_pin=self.pin,
            capability_hash=CAPABILITY,
        )
        guard = lease_check(case.execution, case.owner, receipt['operation_id'])
        store = NativeImageDecisionStore(case.assets)
        for join in checked['joins']:
            store.persist(case.owner, join, scope_hash=scope_hash, current=guard)

    async def execute(self, request, receipt, *, on_closing_observations=None):
        case = self.case
        manifest = self.workspace.validate(receipt)
        case.assertEqual(manifest['version'], 2)
        case.assertEqual(manifest['request']['kind'], 'compose')
        case.assertTrue(callable(on_closing_observations))
        case.receipts.append(deepcopy(receipt))
        engine_profile = self.open_profile(receipt)
        # Only the accounting marker goes through the real owner here; this is not a
        # native ACK and no SDK client or provider is reached.
        await engine_profile.before_query()
        case.queries += 1
        data_hash = manifest['request']['input_hash']
        try:
            packets = self.scripted_packets(engine_profile, receipt, data_hash)
            self.persist_image_decisions(engine_profile, receipt, packets, data_hash)
            for frame in packets:
                yield frame
            # The real closing hook runs with an empty batch: the runner already holds every
            # packet and must never be handed one twice.
            await on_closing_observations(())
        finally:
            case.adapter_closes += 1


class CompositionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        found = importlib.util.find_spec(COMPOSER_MODULE)
        self.assertIsNotNone(found, 'Actual owned ComposerService publication is absent')
        self.module = importlib.import_module(COMPOSER_MODULE)
        self.services = []
        self.addAsyncCleanup(self.close_services)
        self.new_fixture()

    async def close_services(self):
        while self.services:
            await self.services.pop().close()

    def new_fixture(self):
        owner_case = admission.ComposeAdmissionTests()
        owner_case.setUp()
        self.f = owner_case
        self.addCleanup(_require_clean, self, owner_case)
        self.owner = owner_case.owner
        self.assets = owner_case.assets
        self.store = owner_case.store
        self.execution = owner_case.execution
        self.saved = owner_case.saved
        self.permissions = owner_case.f.service
        with closing(self.store._conn()):
            encrypted_input = self.assets.blobs.read(self.owner.brain_id, self.saved['input_hash'])
            self.data = json.loads(encrypted_input)
        self.pin = deepcopy(owner_case.f.f.host_files.engine)
        self.queries = 0
        self.adapter_closes = 0
        self.receipts = []
        # Unless a case says otherwise, the scripted model answers "keep the base".
        keep_base_answer = self.output(keep=True)
        self.raw = json.dumps(keep_base_answer, ensure_ascii=False)
        for module, attribute, value in isolated_usage(self.store.path.parent):
            self.enterContext(patch.object(module, attribute, value))

    def output(self, *, keep=False):
        """The model's answer: drop every candidate, or revise them into one composed patch."""
        inputs = self.data
        first_tuning = {}
        for group in inputs['tuning']:
            first_tuning.setdefault(group['variant'], group)
        per_candidate = []
        for candidate in inputs['candidates']:
            candidate_id = candidate['candidate_id']
            observation = first_tuning[candidate_id]['observations'][0]
            decision = {
                'candidate_id': candidate_id,
                'target_id': inputs['baseline']['target_id'],
                'status': 'dropped' if keep else 'revised',
                'reason': 'Synthetic unexecuted composition hypothesis.',
                'observations': [{'ref': observation['ref'], 'location': observation['location']}],
            }
            per_candidate.append(decision)
        kind = 'keep_base' if keep else 'compose'
        answer = {'version': 1, 'kind': kind, 'decisions': per_candidate}
        if keep:
            return answer
        merged = deepcopy(inputs['candidates'][0]['patch'])
        merged['replacement'] = COMPOSED_TEXT
        merged['evidence_refs'] = [deepcopy(inputs['tuning'][0]['observations'][0]['ref'])]
        answer['patch'] = merged
        return answer

    def adapter(self, pin, *, workspace, before_engine_start):
        self.assertEqual(pin, self.pin)
        return ScriptedComposeAdapter(self, pin, workspace, before_engine_start)

    def service(self, *, qualified_storage=True, format2=True):
        seams = []
        if format2:
            seams.append(patch(INPUT_VERSION, return_value=2))
        seams.append(patch.object(ClaudeOperationAdapter, 'verify', return_value=dict(SUPPORTED)))
        if qualified_storage:
            predicate = _fake_storage_qualification(self)
            seams.append(patch(QUALIFICATION, side_effect=predicate))
        for seam in seams:
            self.enterContext(seam)
        native_runner = OperationRunner(self.execution, adapter_factory=self.adapter)
        composer = self.module.ComposerService(
            self.execution, OperationTasks(self.execution, native_runner)
        )
        self.services.append(composer)
        return composer

    async def compose(
        self, service, *, key='owner-compose-publication', owner=None, authorization=None
    ):
        principal = self.owner if owner is None else owner
        if authorization is None:
            authorization = self.saved['authorization_id']
        generation = self.saved['experiment_generation']
        return await service.compose(
            principal, authorization, expected_generation=generation, event_key=key
        )

    def rows(self, table):
        return self.f.f.rows(table)

    def assert_no_composition(self):
        self.assertEqual(self.rows('improvement_compositions'), [])
        candidate_rows = self.rows('improvement_skill_candidates')
        self.assertEqual([row['ordinal'] for row in candidate_rows], [1, 2])

    # --- helpers used only by the cases in this file ---------------------------

    def script_answer(self, answer):
        self.raw = json.dumps(answer, ensure_ascii=False)

    def skill_bytes(self):
        return self.f.f.f.host_files.skill.read_bytes()

    def assert_engine_queries(self, expected):
        self.assertEqual(self.queries, expected)

    def assert_nothing_dispatched(self):
        self.assertEqual(self.rows('improvement_operations'), [])
        self.assert_engine_queries(0)
        self.f.assert_no_new_call()
        self.assert_no_composition()

    async def assert_denied(self, composer, **compose_options):
        with self.assertRaises(admission.DENIED):
            await self.compose(composer, **compose_options)

    async def assert_value_error(self, composer, message, key):
        with self.assertRaisesRegex(ValueError, message):
            await self.compose(composer, key=key)

    async def compose_or_none_if_denied(self, composer):
        try:
            return await self.compose(composer)
        except admission.DENIED:
            return None

    def check_verdicts(self, composer, operation_id):
        product = composer.products.read(self.owner, operation_id, 1)
        self.assertEqual(product['version'], 2)
        return {check['id']: check['verdict'] for check in product['checks']}

    def read_report_and_proposal(self, composition, staged):
        """Fetch the stored operation result row and the staged proposal as authoring sees it."""
        authoring_store = self.execution.plans.authoring
        with closing(self.store._conn()) as conn:
            report_row = conn.execute(
                'SELECT * FROM improvement_operation_results WHERE id=?',
                (composition['result_id'],),
            ).fetchone()
            state = authoring_store._state(
                conn,
                self.owner,
                staged['experiment_id'],
                staged['target_id'],
                staged['base_revision_id'],
                staged['base_hash'],
            )
            observed, raw_target = authoring_store.observe(self.owner, state['target'])
            proposal = authoring_store.read_proposal(
                conn, self.owner, staged, state, observed, raw_target
            )
        return report_row, proposal

    # --- cases -------------------------------------------------------------------

    async def test_every_early_refusal_happens_before_an_operation_or_call_exists(self):
        composer = self.service(format2=False)

        def verifier(**behaviour):
            return patch.object(ClaudeOperationAdapter, 'verify', **behaviour)

        legacy_guard = AssertionError('Legacy format reached verifier')
        with verifier(side_effect=legacy_guard):
            await self.assert_value_error(
                composer, 'compose_native_input2_required', 'compose-legacy-format-refused'
            )

        format2_input = patch(INPUT_VERSION, return_value=2)
        with format2_input:
            with verifier(return_value={'supported': False}):
                await self.assert_value_error(
                    composer, 'operation_native_unavailable', 'compose-false-verification-refused'
                )
            stranger = self.f.f.f.host_files.other
            await self.assert_denied(composer, key='compose-foreign-refused', owner=stranger)
            self.assets.set_policy(
                self.owner, 'off', expected_version=0, event_key='compose-disabled-before-admission'
            )
            with verifier(side_effect=AssertionError('Off reached verifier')):
                await self.assert_denied(composer, key='compose-off-refused')
        self.assert_nothing_dispatched()

    async def test_unknown_qualification_runs_the_workflow_but_publishes_nothing(self):
        composer = self.service(qualified_storage=False)
        outcome = await self.compose_or_none_if_denied(composer)
        if outcome is not None:
            self.assertEqual(outcome['status'], 'native_incomplete', outcome)
        (operation,) = self.rows('improvement_operations')
        self.assertEqual(operation['status'], 'completed')
        verdicts = self.check_verdicts(composer, operation['id'])
        self.assertEqual(verdicts['native_qualification'], 'unknown')
        self.assert_engine_queries(1)
        self.assert_no_composition()

    async def test_keep_base_publishes_once_and_replays_cold_without_a_new_compose(self):
        composer = self.service()
        original_skill = self.skill_bytes()
        published = await self.compose(composer)
        self.assertEqual(published['status'], 'keep_base', published)
        self.assertEqual(published['candidates'], [])
        self.assertIs(published['business_proof'], False)
        (published_row,) = self.rows('improvement_compositions')
        self.assertEqual(published_row['id'], published['composition_id'])
        self.assertEqual(published_row['outcome'], 'keep_base')
        self.assertIsNone(published_row['candidate_id'])
        self.assert_engine_queries(1)
        self.assertEqual(self.adapter_closes, 1)
        self.assertEqual(self.skill_bytes(), original_skill)
        self.assertEqual(len(self.rows('improvement_operations')), 1)
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='compose-off-after-published-outcome'
        )
        # A fresh composer sharing the same tasks and execution has no in-memory join to
        # lean on, so its replay must be read back from durable state.
        cold_service = self.module.ComposerService(self.execution, composer.tasks)
        self.services.append(cold_service)
        decrypt_guard = AssertionError('Cold replay must not decrypt')
        with patch.object(self.assets.blobs, 'read', side_effect=decrypt_guard):
            self.assertEqual(await self.compose(cold_service), published)
        self.assert_engine_queries(1)
        await self.assert_denied(composer, key='compose-second-event-is-not-new-consent')
        self.assertEqual(len(self.rows('improvement_compositions')), 1)

    async def test_staged_third_proposal_carries_v2_provenance_and_no_extra_authority(self):
        composer = self.service()
        self.script_answer(self.output())
        original_skill = self.skill_bytes()
        staged_result = await self.compose(composer)
        self.assertEqual(staged_result['status'], 'candidate_staged', staged_result)
        self.assertEqual(len(staged_result['candidates']), 1)
        self.assertFalse(staged_result['business_proof'])

        candidate_rows = self.rows('improvement_skill_candidates')
        self.assertEqual([row['ordinal'] for row in candidate_rows], [1, 2, 3])
        staged = candidate_rows[-1]
        self.assertEqual(staged['id'], staged_result['candidates'][0]['candidate_id'])
        self.assertEqual(staged['semantic_status'], 'unreviewed')
        self.assertIsNone(staged['authority_id'])
        self.assertIsNone(staged['authority_generation'])

        (composition,) = self.rows('improvement_compositions')
        links = {
            'authorization_id': self.saved['authorization_id'],
            'input_hash': self.saved['input_hash'],
            'basis_hash': self.saved['basis_hash'],
            'candidate_id': staged['id'],
            'outcome': 'candidate',
        }
        for column in links:
            self.assertEqual(composition[column], links[column])

        operation_id = staged_result['operation_id']
        verdicts = self.check_verdicts(composer, operation_id)
        self.assertEqual(
            verdicts['native_qualification'],
            'pass',
            'Explicit synthetic qualification predicate only',
        )
        self.assertEqual(verdicts['actual_reasoning'], 'unknown')
        self.assertEqual(verdicts['actual_input_use'], 'unknown')
        stored_artifact = composer.products.artifact(self.owner, operation_id, 1)
        self.assertEqual(stored_artifact.decode(), self.raw)

        report_row, staged_proposal = self.read_report_and_proposal(composition, staged)
        self.assertEqual(
            composition['output_hash'],
            report_row['blob_hash'],
            'Output link names the report, not raw artifact',
        )
        origin = staged_proposal['provenance']
        self.assertEqual(origin['version'], 2)
        self.assertEqual(origin['composition_id'], composition['id'])
        self.assertIsNone(origin['owner_request_event'])
        self.assertEqual(origin['dependency_status'], 'unresolved')
        self.assertEqual(staged_proposal['patch'], self.output()['patch'])
        self.assertEqual(self.skill_bytes(), original_skill)
        self.assertEqual((self.queries, self.adapter_closes), (1, 1))
        self.assertEqual(
            len(self.rows('improvement_generated_candidates')),
            0,
            'Compose is not a forged third proposal',
        )

    async def test_malformed_answer_is_final_with_no_repair_or_resample(self):
        composer = self.service()
        self.raw = MALFORMED_ANSWER
        rejected = await self.compose(composer)
        self.assertEqual(rejected['status'], 'invalid_output', rejected)
        self.assertEqual(rejected['candidates'], [])
        self.assert_engine_queries(1)
        operation_kinds = [row['kind'] for row in self.rows('improvement_operations')]
        self.assertEqual(operation_kinds, ['compose'])
        self.assert_no_composition()
        # The same event replays the same answer, and a fresh event key buys no new sample.
        self.assertEqual(await self.compose(composer), rejected)
        await self.assert_denied(composer, key='invalid-compose-cannot-resample')
        self.assert_engine_queries(1)

    async def test_consent_revoked_before_verification_never_starts_a_compose(self):
        composer = self.service()
        self.permissions.revoke(
            self.owner,
            self.saved['authorization_id'],
            expected_generation=1,
            event_key='compose-consent-revoked-before-service',
        )
        verify_guard = AssertionError('Revoked consent reached verifier')
        with patch.object(ClaudeOperationAdapter, 'verify', side_effect=verify_guard):
            await self.assert_denied(composer)
        self.assert_nothing_dispatched()

    # Each late change below edits something the final publication transaction must catch.

    def late_grant(self, connection, product, protected, original_bytes):
        connection.execute(
            "UPDATE improvement_compose_grants SET status='revoked',generation=2,revoked_at=? "
            'WHERE authorization_id=?',
            (time.time(), self.saved['authorization_id']),
        )

    def late_source(self, connection, product, protected, original_bytes):
        protected.write_bytes(original_bytes + b'\nLate protected owner-source refusal control.\n')

    def late_domain(self, connection, product, protected, original_bytes):
        self.assets._event(
            connection,
            self.owner,
            'native-qualification:' + 'a' * 64,
            'native_qualification_session',
            {'run_hash': 'a' * 64},
            {'unanchored_control_fixture': True},
        )

    def late_product(self, connection, product, protected, original_bytes):
        connection.execute(
            "UPDATE agent_calls SET mirror_ref='foreign-compose-product' WHERE id=?",
            (product['call']['id'],),
        )

    async def run_late_change(self, control):
        composer = self.service()
        self.script_answer(self.output())
        fence_for_real = composer._product_fence
        protected_file = self.f.f.f.host_files.protected
        original_bytes = protected_file.read_bytes()
        change = getattr(self, 'late_' + control)
        fired = []

        def fence_and_change_once(connection, principal, product):
            fenced = fence_for_real(connection, principal, product)
            if not fired:
                fired.append(control)
                change(connection, product, protected_file, original_bytes)
            return fenced

        fence_patch = patch.object(composer, '_product_fence', side_effect=fence_and_change_once)
        try:
            with fence_patch:
                await self.assert_denied(composer)
            self.assertEqual(
                fired,
                [control],
                'Control must reach the actual product/final-Tx boundary',
            )
            self.assert_engine_queries(1)
            self.assert_no_composition()
            grant = self.permissions.get(self.owner, self.saved['authorization_id'])
            self.assertEqual(
                grant['status'],
                'active',
                'Injected SQL authority mutation must roll back with publication',
            )
            logged_operations = [row['operation'] for row in self.rows('improvement_events')]
            self.assertNotIn('native_qualification_session', logged_operations)
            call_mirrors = [row['mirror_ref'] for row in self.rows('agent_calls')]
            self.assertNotIn('foreign-compose-product', call_mirrors)
        finally:
            protected_file.write_bytes(original_bytes)
            await composer.close()

    async def test_late_change_at_the_final_transaction_rolls_back_publication(self):
        for kind in LATE_CONTROLS:
            with self.subTest(control=kind):
                if kind != LATE_CONTROLS[0]:
                    self.new_fixture()
                await self.run_late_change(kind)


if __name__ == '__main__':
    unittest.main()
