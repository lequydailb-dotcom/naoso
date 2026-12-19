"""The reserved third (composed) arm, run through the real plan, view and admission owners.

The three-arm policy can only be chosen in the public create request, before the
immutable experiment definition exists; no frozen definition is patched afterwards.
Nothing here needs a native engine or a model. Where publication needs native
controls, the fixtures use declared synthetic stand-ins that never execute.

test_improvement_recipe_composed borrows several ComposedArmTests methods, so any
new helper those methods call lives at module level.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib
import json
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import patch

import improvement_store as IM
from improvement_comparison_plans import ExperimentPlans
from improvement_native_decisions import NativeImageDecisionStore, attempt_scope
from improvement_native_trace_checks import validate_native_trace
from improvement_operation_profile import OperationProfile
from improvement_operation_runner import OperationRunner
from improvement_operation_tasks import OperationTasks
from improvement_semantic_review import SemanticReview
from improvement_views import EffectiveViews
import test_improvement_comparison_plans as plans_fixture
import test_improvement_compositions as publication_fixture
import test_improvement_compose_admission as admission_fixture
import test_improvement_native_trace_checks as native_fixture
from test_improvement_operation_profile2 import EngineeringOperationBinding

THREE_ARM_POLICY = 'two_proposals_and_one_compose'
CREATE_REQUEST = {
    'experiment_id': 'policy-experiment',
    'contract_id': 'policy-contract',
    'case_set_id': 'policy-cases',
    'base_bundle_id': 'policy-bundle',
    'expected_context_generation': 1,
    'repeat_policy': 'feasibility',
    'timeout_seconds': 120,
}
CAPABILITY = 'c' * 64
REVIEW_SESSION = 'synthetic-composed-review'
# Workspace input version per surface while materializing a view trial.
INPUT_VERSIONS = {'baseline': 5, 'operation': 2, 'view': 4}
ARM_TABLES = (
    'improvement_experiment_arms',
    'improvement_comparisons',
    'improvement_events',
    'improvement_trials',
    'agent_calls',
)


def require_reserved_policy(test):
    """Fail early when the create request does not know the three-arm policy yet."""
    try:
        normalized = ExperimentPlans._create_request(
            dict(CREATE_REQUEST, candidate_policy=THREE_ARM_POLICY)
        )
    except ValueError:
        normalized = None
    test.assertIsNotNone(
        normalized, 'Explicit pre-observation composed-arm policy is not implemented'
    )
    test.assertEqual(normalized['candidate_policy'], THREE_ARM_POLICY)


DENIED = admission_fixture.DENIED


def store_connection(test):
    return closing(test.store._conn())


def stored_definition(connection):
    (definition_json,) = connection.execute(
        'SELECT definition_json FROM improvement_experiments'
    ).fetchone()
    return json.loads(definition_json)


def experiment_row(connection):
    return dict(connection.execute('SELECT * FROM improvement_experiments').fetchone())


def shared_source_grant(publisher_id):
    """Let a second owner identity of the same brain read the first owner's sources.

    This is trusted-host injection applied before any context or input is frozen. The
    real file observer still reads and rechecks every byte, path and source-owner pin;
    only the caller identity is widened, and only to these two owners of one brain.
    """
    from improvement_trial_file_sources import BrainFileFixtures

    genuine_observe = BrainFileFixtures.__call__
    first_reader = []

    def observe_shared(observer, principal, refs, **keywords):
        if not first_reader:
            first_reader.append(principal)
        source_owner = first_reader[0]
        same_brain_owner = (
            principal.kind == 'owner'
            and principal.brain_id == source_owner.brain_id
            and principal.id in (source_owner.id, publisher_id)
        )
        if not same_brain_owner:
            raise PermissionError('synthetic_shared_source_scope_denied')
        return genuine_observe(observer, source_owner, refs, **keywords)

    return patch.object(BrainFileFixtures, '__call__', observe_shared)


def review_assessment():
    return IM._json(
        {
            'version': 1,
            'verdict': 'pass',
            'summary': 'Synthetic unexecuted independent meaning assessment; no business evidence.',
            'findings': [],
        }
    )


def input_version(pin, surface):
    return INPUT_VERSIONS[surface]


class SemanticReviewDouble:
    """Feeds typed fake SDK messages through the real semantic review owner.

    Only the verifier, format and predicate controls the composer fixture already
    declares are synthetic. Product, currency, evidence and view gates all run for real.
    """

    def __init__(self, test, pin, workspace, before_engine_start):
        self.test = test
        self.pin = pin
        self.workspace = workspace
        self.before_engine_start = before_engine_start

    def verify(self):
        return {'supported': True, 'capability_hash': CAPABILITY}

    def _check_manifest(self, receipt):
        manifest = self.workspace.validate(receipt)
        request = manifest['request']
        self.test.assertEqual((manifest['version'], request['kind']), (2, 'semantic'))
        self.test.assertEqual(request['candidate_id'], self.test.candidate['id'])
        return manifest

    def _profile(self, receipt):
        profile = OperationProfile(
            self.pin, self.workspace, receipt, CAPABILITY, before_query=self.before_engine_start
        )
        with patch('improvement_native_profile.NativeProfileBinding', EngineeringOperationBinding):
            profile.bind_native_runtime(
                object(), environment={'engineering': 'unexecuted semantic binding only'}
            )
        session = SimpleNamespace(cwd=receipt['path'], session_id=None, _on_stderr=lambda _: None)
        profile.options(session)
        return profile

    def _signals(self, profile, sdk):
        AssistantMessage, ResultMessage, SystemMessage = sdk
        messages = (
            SystemMessage(
                'init', {'session_id': REVIEW_SESSION, 'tools': native_fixture.TOOLS[:1]}
            ),
            AssistantMessage([], model=self.pin['model'], session_id=REVIEW_SESSION),
            ResultMessage('success', 1, 1, False, 1, REVIEW_SESSION, result=review_assessment()),
        )
        signals = []
        for message in messages:
            signals += profile.observe(message)
        return signals

    def _lease_check(self, receipt):
        test = self.test

        def current(connection, joined):
            execution = test.execution
            record = execution._row(connection, test.owner, receipt['operation_id'])
            lease = execution._attempt(connection, record)['lease_token']
            execution._leased(
                connection, test.owner, record['id'], record['generation'], lease, time.time()
            )
            execution._current(connection, test.owner, record)
            return 'allow'

        return current

    async def execute(self, request, receipt, *, on_closing_observations=None):
        from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage

        sdk_messages = (AssistantMessage, ResultMessage, SystemMessage)
        test, pin = self.test, self.pin
        manifest = self._check_manifest(receipt)
        input_hash = manifest['request']['input_hash']
        profile = self._profile(receipt)
        await profile.before_query()
        test.semantic_queries += 1

        draft = native_fixture.trace('operation', receipt, pin, system_prompt=profile.system_prompt)
        profile._native_binding.delivery = native_fixture.delivery(
            'operation', receipt, draft, profile.user_prompt(), input_hash
        )
        packets = native_fixture.trace(
            'operation', receipt, pin, self._signals(profile, sdk_messages), profile.system_prompt
        )
        ready = next(
            packet['body'] for packet in packets if packet['body']['type'] == 'worker_ready'
        )
        ready['capability_hash'] = CAPABILITY
        checked = validate_native_trace(
            packets,
            kind='operation',
            receipt=receipt,
            pin=pin,
            capability_hash=CAPABILITY,
            system_prompt=profile.system_prompt,
            user_prompt=profile.user_prompt(),
            data_hash=input_hash,
        )
        scope = attempt_scope(
            kind='operation',
            brain_id=test.owner.brain_id,
            receipt=receipt,
            config_pin=pin,
            capability_hash=CAPABILITY,
        )
        decisions = NativeImageDecisionStore(test.assets)
        lease_check = self._lease_check(receipt)
        for joined in checked['joins']:
            decisions.persist(test.owner, joined, scope_hash=scope, current=lease_check)

        for packet in packets:
            yield packet
        test.assertTrue(callable(on_closing_observations))
        await on_closing_observations(())


class ComposedPolicyTests(unittest.TestCase):
    def setUp(self):
        require_reserved_policy(self)

    def fixture(self):
        plan_tests = plans_fixture.ComparisonPlanTests()
        plan_tests.setUp()

        def cleanup():
            self.assertTrue(plan_tests.doCleanups(), 'Actual plan fixture cleanup failed')

        self.addCleanup(cleanup)
        return plan_tests

    def test_actual_old_create_stays_two_and_explicit_new_create_reserves_three_before_observations(
        self,
    ):
        side_tables = ('improvement_trials', 'agent_calls', 'improvement_trial_observations')
        created_sql = "SELECT * FROM improvement_events WHERE operation='experiment_owner_create'"
        for reserved in (False, True):
            with self.subTest(reserved=reserved):
                plan_tests = self.fixture()
                plans = plan_tests.plans()
                if reserved:
                    request = plan_tests.request(candidate_policy=THREE_ARM_POLICY)
                else:
                    request = plan_tests.request()
                before = tuple(plan_tests.count(table) for table in side_tables)
                result = plans.create(
                    plan_tests.owner, request, event_key='owner-reserved-composed-policy'
                )
                with store_connection(plan_tests) as connection:
                    stored = experiment_row(connection)
                    create_event = connection.execute(created_sql).fetchone()
                definition = json.loads(stored['definition_json'])

                expected_tests = 3 if reserved else 2
                self.assertEqual(definition['decision_policy']['multiple_tests'], expected_tests)
                self.assertEqual(stored['definition_hash'], IM._hash(definition))
                self.assertEqual(create_event['request_hash'], IM._hash(request))
                self.assertEqual(json.loads(create_event['result_json']), result)
                # Creating the plan observes nothing and runs nothing.
                self.assertEqual(before, tuple(plan_tests.count(table) for table in side_tables))
                if reserved:
                    continue
                legacy = plan_tests.h.definition()
                legacy['decision_policy']['multiple_tests'] = 2
                self.assertEqual(
                    definition, legacy, 'A two-arm create keeps the historical definition exactly'
                )

    def test_closed_policy_does_not_accept_arbitrary_budget_or_readiness_fields(self):
        self.assertEqual(ExperimentPlans._create_request(CREATE_REQUEST), CREATE_REQUEST)
        reserved = dict(CREATE_REQUEST, candidate_policy=THREE_ARM_POLICY)
        self.assertEqual(ExperimentPlans._create_request(reserved), reserved)
        rejected_extras = [
            {'candidate_policy': True},
            {'candidate_policy': 'three_proposals'},
            {'candidate_policy': 'two_proposals'},
            {'multiple_tests': 3},
            {'candidate_policy': THREE_ARM_POLICY, 'multiple_tests': 3},
            {'candidate_policy': THREE_ARM_POLICY, 'native_ready': True},
        ]
        for extra in rejected_extras:
            with self.subTest(changed=extra), self.assertRaises(ValueError):
                ExperimentPlans._create_request({**CREATE_REQUEST, **extra})

    def test_actual_state_reconstructs_reserved_policy_and_cold_create_replay_cannot_refresh_it(
        self,
    ):
        plan_tests = self.fixture()
        plans = plan_tests.plans()
        request = plan_tests.request(candidate_policy=THREE_ARM_POLICY)
        create_key = 'owner-frozen-three-hypotheses'
        created = plans.create(plan_tests.owner, request, event_key=create_key)
        with store_connection(plan_tests) as connection:
            record, prepared = plans._state(
                connection,
                plan_tests.owner,
                request['experiment_id'],
                created['generation'],
                unsealed=True,
            )
            definition = prepared[0]
            self.assertEqual(definition['decision_policy']['multiple_tests'], 3)
            record_before = dict(record)
            self.assertEqual(IM._hash(definition), record['definition_hash'])

        plan_tests.host.revoke(
            plan_tests.owner,
            request['experiment_id'],
            expected_generation=1,
            event_key='revoke-after-policy-create',
        )
        # Replaying the same create after revocation is pure history: no source
        # observation and no decryption.
        no_observe = AssertionError('Cold policy replay cannot refresh sources')
        no_decrypt = AssertionError('Cold policy replay cannot decrypt')
        with (
            patch.object(plan_tests.host, '_snapshot_observe', side_effect=no_observe),
            patch.object(plan_tests.assets.blobs, 'read', side_effect=no_decrypt),
        ):
            replayed = plans.create(plan_tests.owner, request, event_key=create_key)
            self.assertEqual(replayed, created)
        with store_connection(plan_tests) as connection:
            self.assertEqual(experiment_row(connection), record_before)
        with self.assertRaises((PermissionError, IM.ConflictError)):
            plans.create(
                plan_tests.owner, request, event_key='new-request-cannot-regrant-three-hypotheses'
            )


class ComposedArmTests(unittest.IsolatedAsyncioTestCase):
    _publication = publication_fixture.CompositionTests
    new_fixture = _publication.new_fixture
    close_services = _publication.close_services
    output = _publication.output
    adapter = _publication.adapter
    service = _publication.service
    compose = _publication.compose
    rows = _publication.rows

    def setUp(self):
        require_reserved_policy(self)
        self.assertTrue(callable(getattr(EffectiveViews, 'freeze_comparison', None)))
        self.module = importlib.import_module('improvement_compositions')
        self.services = []
        self.addAsyncCleanup(self.close_services)
        self.semantic_queries = 0

    async def published(self, *, reserve_three=True, publisher_id=None):
        # The policy enters at exactly one seam: the owner's public request before the
        # real create. No definition, hash, policy or observation is edited later.
        plain_request = plans_fixture.ComparisonPlanTests.request

        def owner_request(fixture, **changes):
            payload = plain_request(fixture, **changes)
            if not reserve_three:
                return payload
            return {**payload, 'candidate_policy': THREE_ARM_POLICY}

        if publisher_id is not None:
            self.enterContext(shared_source_grant(publisher_id))
        with patch.object(plans_fixture.ComparisonPlanTests, 'request', owner_request):
            self.new_fixture()
        subject = self.service()
        self.raw = json.dumps(self.output(), ensure_ascii=False)
        from resonance_store import Principal

        if publisher_id is None:
            publisher = self.owner
        else:
            publisher = Principal('owner', publisher_id, self.owner.brain_id)
        result = await self.compose(subject, owner=publisher)
        self.assertEqual(result['status'], 'candidate_staged', result)
        self.candidate = self.rows('improvement_skill_candidates')[-1]
        self.assertEqual(self.candidate['ordinal'], 3)
        self.plans = self.execution.plans
        return subject, result

    def generation(self):
        record = self.plans.records.get(self.owner, self.saved['experiment_id'])
        return record['generation']

    def exact_diff(self):
        draft = self.candidate
        return self.plans.authoring.authorize_diff(
            self.owner,
            draft['id'],
            expected_generation=draft['base_generation'],
            before_hash=draft['base_hash'],
            after_hash=draft['content_hash'],
            event_key='owner-composed-exact-diff',
        )

    def bind(self, authority, *, key='owner-bind-checked-composed-arm'):
        return self.plans.bind_arm(
            self.owner,
            self.saved['experiment_id'],
            self.candidate['id'],
            authority['authority_id'],
            expected_generation=self.generation(),
            event_key=key,
        )

    def frozen(self, bound):
        try:
            comparison = self.plans.freeze(
                self.owner,
                self.saved['experiment_id'],
                3,
                'tuning',
                expected_generation=bound['generation'],
                event_key='owner-freeze-composed-tuning',
            )
        except ValueError as error:
            self.fail(f'Valid reserved composed arm cannot freeze: {error}')
        return comparison

    def metadata_counts(self):
        return tuple(len(self.rows(table)) for table in ARM_TABLES)

    def assert_counts_unchanged(self, counts):
        self.assertEqual(self.metadata_counts(), counts)

    def semantic_adapter(self, pin, *, workspace, before_engine_start):
        return SemanticReviewDouble(self, pin, workspace, before_engine_start)

    def semantic(self):
        runner = OperationRunner(self.execution, adapter_factory=self.semantic_adapter)
        review = SemanticReview(self.execution, OperationTasks(self.execution, runner))
        self.services.append(review)
        return review

    async def test_budget_two_published_draft_is_readable_but_cannot_bind_arm_three(self):
        await self.published(reserve_three=False)
        authoring = self.plans.authoring
        draft = self.candidate
        with store_connection(self) as connection:
            state = authoring._state(
                connection,
                self.owner,
                self.saved['experiment_id'],
                draft['target_id'],
                draft['base_revision_id'],
                draft['base_hash'],
            )
            observed_state, base = authoring.observe(self.owner, state['target'])
            proposal = authoring.read_proposal(
                connection, self.owner, draft, state, observed_state, base
            )
            definition = stored_definition(connection)
        self.assertEqual(proposal['provenance']['version'], 2)
        self.assertEqual(definition['decision_policy']['multiple_tests'], 2)

        authority = self.exact_diff()
        counts, generation = self.metadata_counts(), self.generation()
        with self.assertRaises(DENIED):
            self.bind(authority)
        self.assert_counts_unchanged(counts)
        self.assertEqual(self.generation(), generation)
        self.assertEqual(self.queries, 1)

    async def test_reserved_three_requires_new_exact_diff_and_cannot_run_without_independent_semantic_view(
        self,
    ):
        from improvement_experiment_admission import ExperimentAdmission
        from improvement_claude import ClaudeTrialAdapter

        await self.published()
        with store_connection(self) as connection:
            (first_arm_authority,) = connection.execute(
                'SELECT authority_id FROM improvement_experiment_arms WHERE ordinal=1'
            ).fetchone()
        counts = self.metadata_counts()
        # Authority over an original proposal's region does not cover composed bytes.
        with self.assertRaises(DENIED):
            self.bind(
                {'authority_id': first_arm_authority}, key='deny-original-region-on-composed-bytes'
            )
        self.assert_counts_unchanged(counts)

        bound = self.bind(self.exact_diff())
        self.assertEqual(bound['ordinal'], 3)
        with store_connection(self) as connection:
            (envelope_json,) = connection.execute(
                'SELECT envelope_json FROM improvement_experiment_arms WHERE ordinal=3'
            ).fetchone()
            authority = self.plans.authoring.records._authority(
                connection, self.owner.brain_id, bound['authority_id']
            )
            self.assertEqual(authority['kind'], 'exact_diff')
            self.assertEqual(authority['candidate_id'], self.candidate['id'])
            self.assertEqual(json.loads(envelope_json)['semantic_status'], 'unreviewed')

        frozen = self.frozen(bound)
        views = EffectiveViews(self.plans, self.semantic())
        counts = self.metadata_counts()
        with self.assertRaises(DENIED):
            views.freeze_comparison(
                self.owner,
                frozen['comparison_id'],
                expected_generation=self.generation(),
                event_key='no-inherited-semantic-pass-for-compose',
            )
        self.assert_counts_unchanged(counts)

        with store_connection(self) as connection:
            comparison = connection.execute(
                'SELECT * FROM improvement_comparisons WHERE id=?', (frozen['comparison_id'],)
            ).fetchone()
            matrix_bytes = self.assets.blobs.read(
                self.owner.brain_id, comparison['matrix_blob_hash']
            )
        matrix = json.loads(matrix_bytes)
        self.assertEqual(matrix['ordinal'], 3)

        # The legacy admission path must not let arm 3's baseline cells skip the fresh
        # semantic and view checks. No fake native gate is offered here.
        import improvement_experiment_protocol as protocol

        cell_variants = (
            protocol.matrix_cell(matrix, position)['variant']
            for position in range(comparison['cell_count'])
        )
        baseline_cell = next(
            position for position, variant in enumerate(cell_variants) if variant == 'baseline'
        )
        verifier_reached = AssertionError('Unreviewed arm3 reached native verifier')
        with (
            patch.object(ClaudeTrialAdapter, 'verify', side_effect=verifier_reached),
            self.assertRaises(DENIED),
        ):
            ExperimentAdmission(self.plans).admit(
                self.owner,
                self.saved['experiment_id'],
                frozen['comparison_id'],
                baseline_cell,
                expected_generation=self.generation(),
                event_key='deny-unreviewed-composed-baseline-fallback',
            )
        self.assert_counts_unchanged(counts)
        self.assertEqual(self.semantic_queries, 0)

    async def test_real_selector_requires_new_tuning_evidence_and_keeps_baseline_available(self):
        await self.published()
        self.frozen(self.bind(self.exact_diff()))
        counts, generation = self.metadata_counts(), self.generation()
        claims = self.rows('improvement_qualification_claims')
        experiment_id = self.saved['experiment_id']

        try:
            with self.assertRaisesRegex(PermissionError, 'report_unavailable'):
                self.plans.select(
                    self.owner,
                    experiment_id,
                    'candidate',
                    ordinal=3,
                    expected_generation=generation,
                    event_key='deny-composed-selection-without-new-report',
                )
        except ValueError as error:
            self.fail(
                f'Actual selector rejects supported third-arm shape before evidence gate: {error}'
            )
        with self.assertRaisesRegex(PermissionError, 'final_selection_unavailable'):
            self.plans.freeze(
                self.owner,
                experiment_id,
                3,
                'final',
                expected_generation=generation,
                event_key='deny-composed-final-without-selection',
            )
        self.assert_counts_unchanged(counts)
        self.assertEqual(self.rows('improvement_experiment_selections'), [])
        self.assertEqual(self.rows('improvement_qualification_claims'), claims)

        def keep_baseline():
            return self.plans.select(
                self.owner,
                experiment_id,
                'keep_base',
                ordinal=None,
                expected_generation=generation,
                event_key='owner-keep-baseline-after-composed-draft',
            )

        kept = keep_baseline()
        (selection,) = self.rows('improvement_experiment_selections')
        self.assertEqual((selection['choice'], selection['ordinal']), ('keep_base', None))
        self.assertEqual((kept['phase'], kept['stop_kind']), ('stopping', 'completed'))
        self.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='off-after-composed-baseline-choice'
        )
        # With the policy off, the same request replays from history without decrypting.
        no_decrypt = AssertionError('Historical baseline choice cannot decrypt')
        with patch.object(self.assets.blobs, 'read', side_effect=no_decrypt):
            self.assertEqual(keep_baseline(), kept)
        self.assertEqual((self.queries, self.semantic_queries), (1, 0))

    async def test_same_brain_account_owner_publisher_has_consistent_actual_compose_actor_lineage(
        self,
    ):
        from improvement_experiment_lineage import _composed_owner

        await self.published(publisher_id='second-trusted-owner')
        (publication,) = self.rows('improvement_compositions')
        brain_id = self.owner.brain_id
        with store_connection(self) as connection:
            authorization = connection.execute(
                'SELECT * FROM improvement_compose_authorizations WHERE id=?',
                (publication['authorization_id'],),
            ).fetchone()
            owner_event = connection.execute(
                'SELECT * FROM improvement_events WHERE event_key=?',
                (self.candidate['owner_event_key'],),
            ).fetchone()
            self.assertNotEqual(authorization['actor'], owner_event['actor'])
            self.assertEqual(owner_event['actor'], 'owner:second-trusted-owner')
            definition = stored_definition(connection)
            try:
                _composed_owner(connection, brain_id, self.candidate, definition)
            except PermissionError as error:
                self.fail(f'Actual same-brain owner publication is unreadable: {error}')

            # Point the compose call at a foreign operation inside a savepoint, check
            # the lineage refuses it, then undo the edit.
            connection.execute('SAVEPOINT call_drift')
            try:
                connection.execute(
                    "UPDATE agent_calls SET mirror_ref='improvement_operation:foreign' WHERE purpose='improve_compose'"
                )
                with self.assertRaises(IM.ConflictError):
                    _composed_owner(connection, brain_id, self.candidate, definition)
            finally:
                connection.execute('ROLLBACK TO call_drift')
                connection.execute('RELEASE call_drift')
        self.assertEqual((self.queries, self.semantic_queries), (1, 0))

    async def test_fresh_semantic_exact_view_and_actual_attempt_run_ownership_preserve_typed_three_cold_lineage(
        self,
    ):
        from improvement_claude import ClaudeTrialAdapter
        from improvement_comparison_schedule import ComparisonSchedule
        from improvement_view_admission import ViewExperimentAdmission
        from improvement_view_lineage import load_view_lineage

        await self.published()
        bound = self.bind(self.exact_diff())
        frozen = self.frozen(bound)
        comparison_id = frozen['comparison_id']
        experiment_id = self.saved['experiment_id']
        draft = self.candidate

        semantic = self.semantic()
        reviewed = await semantic.review(
            self.owner,
            draft['id'],
            expected_generation=self.generation(),
            event_key='independent-review-composed-draft',
        )
        evidence = semantic.current_evidence(self.owner, draft['id'])
        self.assertEqual(evidence['receipt_id'], reviewed['receipt_id'])
        self.assertEqual(evidence['assessment']['verdict'], 'pass')
        self.assertEqual(evidence['dependencies']['verdict'], 'pass')
        self.assertEqual(evidence['native_result_version'], 2)
        self.assertEqual(evidence['native_verdict'], 'unknown')
        self.assertEqual(
            evidence['verdict'], 'unknown', 'Observational unknowns must not become an overall pass'
        )
        verdict_by_check = {check['id']: check['verdict'] for check in evidence['native_checks']}
        for check_id in (
            'native_qualification',
            'native_trace',
            'native_authorization',
            'native_input_delivery',
        ):
            self.assertEqual(
                verdict_by_check[check_id],
                'pass',
                'Only the declared synthetic storage predicate passes here',
            )

        views = EffectiveViews(self.plans, semantic)
        view_metadata = views.freeze_comparison(
            self.owner,
            comparison_id,
            expected_generation=self.generation(),
            event_key='owner-freeze-independent-composed-view',
        )
        content_hashes = {'baseline': draft['base_hash'], 'candidate': draft['content_hash']}
        for variant, content_hash in content_hashes.items():
            resolved = views.load_current(self.owner, comparison_id, variant)
            self.assertEqual(resolved.manifest['arm_ordinal'], 3)
            self.assertEqual(resolved.manifest['semantic']['receipt_id'], reviewed['receipt_id'])
            self.assertEqual(
                resolved.observational_unknowns, ('actual_input_use', 'actual_reasoning')
            )
            self.assertEqual(
                resolved.content, self.assets.blobs.read(self.owner.brain_id, content_hash)
            )

        attempts = self.plans.admission.trials
        admission = ViewExperimentAdmission(
            self.plans, views, ComparisonSchedule(self.plans, attempts)
        )

        def admit(event_key):
            return admission.admit_next(
                self.owner,
                experiment_id,
                comparison_id,
                expected_generation=self.generation(),
                event_key=event_key,
            )

        counts = self.metadata_counts()
        with (
            patch.object(ClaudeTrialAdapter, 'verify', return_value={'supported': False}),
            self.assertRaises(ValueError),
        ):
            admit('unqualified-composed-view-refused')
        self.assert_counts_unchanged(counts)

        # Only the verifier and format are declared controls. The trial, call, link,
        # lease and workspace are real; nothing is queried and no source is qualified.
        supported = {'supported': True, 'capability_hash': CAPABILITY}
        with patch.object(ClaudeTrialAdapter, 'verify', return_value=supported):
            admitted = admit('synthetic-owned-composed-view-admission')
        request = admitted.request
        trial_id = admitted.trial_id
        self.assertEqual((request['version'], request['lineage']['arm_ordinal']), (4, 3))
        self.assertEqual(request['lineage']['candidate_id'], draft['id'])
        self.assertEqual(request['view']['binding_hash'], view_metadata['binding_hash'])

        claimed = attempts.claim(self.owner, trial_id, expected_generation=1)
        lease = claimed['lease_token']
        receipt = None
        try:
            context = self.execution.host.context_loader(self.owner, request)
            with patch('improvement_native_formats.input_version', side_effect=input_version):
                manifest = attempts.materialize(
                    self.owner,
                    trial_id,
                    expected_generation=claimed['generation'],
                    lease_token=lease,
                    baseline_context=context,
                )
                self.assertEqual(manifest['version'], 4)
                self.assertEqual(manifest['effective_view'], request['view'])
                resolved = views.load_current(self.owner, comparison_id, request['variant'])
                self.assertEqual(manifest['assets'][0]['content'].encode(), resolved.content)
                receipt = attempts.workspace.prepare(trial_id, 1, manifest)
                prepared = attempts.prepared(
                    self.owner,
                    trial_id,
                    expected_generation=claimed['generation'],
                    lease_token=lease,
                    receipt=receipt,
                )
            self.assertEqual(prepared['status'], 'prepared')
            with store_connection(self) as connection:
                proof = load_view_lineage(
                    connection,
                    self.owner.brain_id,
                    request,
                    blobs=self.assets.blobs,
                    current=True,
                    require_link=True,
                    trial_id=trial_id,
                )
                call = connection.execute(
                    'SELECT c.* FROM agent_calls c JOIN improvement_trial_attempts a ON a.call_id=c.id '
                    'WHERE a.trial_id=?',
                    (trial_id,),
                ).fetchone()
            self.assertEqual(proof['definition']['decision_policy']['multiple_tests'], 3)
            self.assertEqual(proof['arm']['ordinal'], 3)
            self.assertEqual(call['purpose'], 'improve_probe')
            self.assertIsNone(call['engine_at'])
        finally:
            # Always release the claimed attempt and its workspace.
            current_generation = attempts.get(self.owner, trial_id)['generation']
            attempts.abort(
                self.owner,
                trial_id,
                expected_generation=current_generation,
                lease_token=lease,
                reason='cancelled',
            )
            attempts.cleanup_terminal(self.owner, trial_id)

        self.plans.authoring.records.revoke_authority(
            self.owner,
            bound['authority_id'],
            expected_generation=1,
            event_key='revoke-independent-composed-exact-diff',
        )
        with self.assertRaises(DENIED):
            views.load_current(self.owner, comparison_id, 'candidate')
        # Cold lineage still reads from history once the authority is gone.
        no_observe = AssertionError('Cold lineage cannot observe sources')
        with (
            patch.object(self.execution.host, '_snapshot_observe', side_effect=no_observe),
            store_connection(self) as connection,
        ):
            cold = load_view_lineage(
                connection,
                self.owner.brain_id,
                request,
                blobs=self.assets.blobs,
                current=False,
                require_link=True,
                trial_id=trial_id,
            )
        self.assertEqual(cold['arm']['ordinal'], 3)
        with store_connection(self) as connection:
            forged_owner_request = connection.execute(
                "SELECT 1 FROM improvement_events WHERE operation='skill_candidate_owner_request' "
                "AND json_extract(result_json,'$.candidate_id')=?",
                (draft['id'],),
            ).fetchone()
        self.assertIsNone(
            forged_owner_request, 'Typed composition must not forge an ordinary owner-request event'
        )
        self.assertEqual((self.queries, self.semantic_queries), (1, 1))


if __name__ == '__main__':
    unittest.main()
