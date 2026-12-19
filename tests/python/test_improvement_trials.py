"""TrialStore lifecycle against a throwaway SQLite store, with no model ever called.

Covers how a trial reserves its agent call, claims a lease, prepares a workspace,
starts the engine, records its trace, stages the product and closes again. Other
suites reuse `TrialStoreTests` (its setUp, `reserve`, `prepared`, `packet` and
`product_trace`) and the `fixtures` alias, so those names are part of the contract.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import json
import sqlite3
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest.mock import patch

import test_improvement_cases as fixtures
import improvement_store as IM
from agent_ledger import CallLedger

if importlib.util.find_spec('improvement_trials'):
    import improvement_trials as IT
else:
    IT = None


# Pinned engine identity used by every trial request in this file. Nothing runs it:
# the CLI path is a placeholder and the hashes are filler of the right length.
ENGINE_PIN = {
    'version': 1,
    'provider': 'anthropic-cli',
    'engine_id': 'claude-sdk',
    'model': 'claude-opus-5-5',
    'reasoning': 'medium',
    'cli_path': 'synthetic-unused-cli',
    'cli_hash': 'a' * 64,
    'cli_version': '2.1.304',
    'sdk_version': '0.2.116',
    'profile_version': 'fixture',
    'profile_hash': 'b' * 64,
}

OWNER_INSTRUCTIONS = 'Complete synthetic owner instructions'

# Tables added after schema 2 by later feature families. They are dropped (children
# before parents) to rebuild a genuine schema-2 store for the migration test.
LATER_FAMILY_TABLES = (
    'improvement_imports',
    'improvement_refinements',
    'improvement_transfers',
    'improvement_team_trials',
    'improvement_team_pins',
    'improvement_bundle_members',
    'improvement_bundle_activations',
    'improvement_agent_overlays',
    'improvement_agent_procedures',
    'improvement_routing_overlays',
    'improvement_routing_candidates',
    'improvement_canary_verdicts',
    'improvement_canary_exposures',
    'improvement_canaries',
    'improvement_auto_scopes',
    'improvement_activations',
    'improvement_recipe_trial_refs',
    'improvement_recipe_states',
    'improvement_recipes',
    'improvement_compositions',
    'improvement_compose_grants',
    'improvement_compose_authorizations',
)

# Tables that schema 3 (durable trials) and the experiment layers on top introduced.
TRIAL_ERA_TABLES = (
    'improvement_view_qualification_links',
    'improvement_view_trial_links',
    'improvement_comparison_views',
    'improvement_effective_view_assets',
    'improvement_effective_views',
    'improvement_semantic_receipts',
    'improvement_generated_candidates',
    'improvement_proposal_publications',
    'improvement_operation_results',
    'improvement_operation_observations',
    'improvement_operation_attempts',
    'improvement_operations',
    'improvement_preparation_trial_links',
    'improvement_preparations',
    'improvement_experiment_trial_links',
    'improvement_comparison_reports',
    'improvement_experiment_selections',
    'improvement_comparisons',
    'improvement_experiment_arms',
    'improvement_experiments',
    'improvement_skill_candidates',
    'improvement_candidate_authority_grants',
    'improvement_candidate_authorities',
    'improvement_trial_context_grants',
    'improvement_trial_contexts',
    'improvement_trial_results',
    'improvement_trial_owner_decisions',
    'improvement_trial_artifacts',
    'improvement_trial_receipts',
    'improvement_trial_observations',
    'improvement_trial_attempts',
    'improvement_trials',
)


def first_call_id(trial):
    """Ledger id of the agent call reserved for the trial's first attempt."""
    return trial['attempts'][0]['call_id']


def lease_of(row, token):
    """Keyword arguments proving the caller still holds the row's lease."""
    return {'expected_generation': row['generation'], 'lease_token': token}


class TrialStoreTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IT, 'Durable trials are not implemented')
        base = fixtures.ImprovementCaseTests()
        base.setUp()
        self.root = base.root
        self.rs = base.rs
        self.assets = base.assets
        self.cases = base.cases
        self.owner = base.owner
        self.other = base.other

        case_set, _ = base.case_set()
        engine = dict(ENGINE_PIN)
        pins = base.pins(case_set)
        pins['engine_config_hash'] = IM._hash(engine)
        self.context = {
            'content': OWNER_INSTRUCTIONS,
            'hash': fixtures.digest(OWNER_INSTRUCTIONS),
            'coverage': 'complete',
        }
        self.request = {
            'version': 1,
            'pins': pins,
            'case_set_id': case_set['case_set_id'],
            'case_id': 'case-1',
            'variant': 'baseline',
            'repeat': 1,
            'engine_config': engine,
            'baseline_context_hash': IM._hash(self.context),
            'target_generations': self._generations_of(self.owner),
            'deadline_at': time.time() + 300,
        }
        self.trials = IT.TrialStore(self.assets)
        self.ledger = CallLedger(self.rs)

    # -- shared builders (also used by other suites) ------------------------------------

    def reserve(self, key='trial-reserve-0001', **changes):
        body = copy.deepcopy(self.request)
        body.update(changes)
        return self.trials.reserve(self.owner, body, event_key=key)

    def prepared(self):
        """Reserve the default trial and walk it to `prepared`; returns (row, lease token)."""
        return self._prepare(self.owner, self.reserve())

    def packet(self, trial, sequence=1, kind='worker_ready', **changes):
        """One worker packet for attempt 1, bound to the workspace input hash."""
        receipt = self._workspace_receipt(trial['trial_id'])
        body = {
            'version': 1,
            'sequence': sequence,
            'type': kind,
            'trial_id': trial['trial_id'],
            'attempt': 1,
            'input_hash': receipt['input_hash'],
        }
        if kind == 'worker_ready':
            body['capability_hash'] = 'd' * 64
        elif kind in ('engine_event', 'fixture_event'):
            body['event'] = {'type': 'usage', 'usage': None}
        elif kind == 'worker_complete':
            body['fixture_events'] = []
            body['tool_denials'] = []
        body.update(changes)
        return body

    def product_trace(
        self, *, content='{"value":"synthetic"}\r\n', extra_artifact=None, complete=True
    ):
        """Run a trial to a full engine trace that ends in one artifact.

        Returns (running row, lease token, artifact bytes, installation receipt).
        """
        trial, token = self.prepared()
        self._append(trial, self.packet(trial), token)
        trial = self._start(trial, token)
        receipt = {
            'version': 1,
            'trial_id': trial['trial_id'],
            'attempt': 1,
            'input_hash': self.packet(trial)['input_hash'],
        }
        artifacts = [content] if extra_artifact is None else [content, extra_artifact]
        events = [
            {'type': 'artifact', 'content': text, 'hash': fixtures.digest(text)}
            for text in artifacts
        ]
        events.append(
            {'type': 'installation_receipt', 'receipt': receipt, 'hash': IM._hash(receipt)}
        )
        events.append(
            {
                'type': 'terminal',
                'subtype': 'success',
                'is_error': False,
                'artifact_status': 'observed',
            }
        )
        stream = [self.packet(trial, 2, 'engine_start_requested')]
        for sequence, event in enumerate(events, 3):
            stream.append(self.packet(trial, sequence, 'engine_event', event=event))
        if complete:
            stream.append(self.packet(trial, len(stream) + 2, 'worker_complete'))
        for item in stream:
            self._append(trial, item, token)
        return trial, token, content.encode('utf-8'), receipt

    # -- private helpers ----------------------------------------------------------------

    def _generations_of(self, principal):
        return {target['id']: target['generation'] for target in self.assets.targets(principal)}

    def _prepare(self, principal, trial):
        claim = self.trials.claim(principal, trial['trial_id'], expected_generation=1)
        manifest = self.trials.materialize(
            principal,
            trial['trial_id'],
            baseline_context=self.context,
            **lease_of(claim, claim['lease_token']),
        )
        receipt = self.trials.workspace.prepare(trial['trial_id'], 1, manifest)
        row = self.trials.prepared(
            principal, trial['trial_id'], receipt=receipt, **lease_of(claim, claim['lease_token'])
        )
        return row, claim['lease_token']

    def _running(self):
        """Prepare the default trial and start its engine: (prepared row, running row, token)."""
        prepared, token = self.prepared()
        return prepared, self._start(prepared, token), token

    def _start(self, row, token, principal=None):
        if principal is None:
            principal = self.owner
        return self.trials.start_engine(principal, row['trial_id'], **lease_of(row, token))

    def _append(self, row, packet, token):
        return self.trials.append_observation(
            self.owner, row['trial_id'], packet, **lease_of(row, token)
        )

    def _stage(self, row, token):
        return self.trials.stage_evaluation(self.owner, row['trial_id'], **lease_of(row, token))

    def _cancel(self, row, key):
        return self.trials.cancel(
            self.owner, row['trial_id'], expected_generation=row['generation'], event_key=key
        )

    def _turn_policy_off(self, key):
        self.assets.set_policy(self.owner, 'off', expected_version=0, event_key=key)

    def _call_status(self, row):
        return self.ledger.get(first_call_id(row))['status']

    def _engine_marker(self, row):
        return self.ledger.get(first_call_id(row))['engine_at']

    def _status(self, row):
        return self.trials.get(self.owner, row['trial_id'])['status']

    def _sql(self, statement, params=()):
        with self.rs._conn() as connection:
            connection.execute(statement, params)

    def _scalar(self, sql, params=()):
        with self.rs._conn() as connection:
            return connection.execute(sql, params).fetchone()[0]

    def _count(self, table):
        return self._scalar('SELECT COUNT(*) FROM ' + table)

    def _workspace_receipt(self, trial_id):
        stored = self._scalar(
            'SELECT workspace_json FROM improvement_trial_attempts WHERE trial_id=? AND attempt=1',
            (trial_id,),
        )
        return json.loads(stored)

    def _lease_deadline(self):
        return self._scalar('SELECT lease_until FROM improvement_trial_attempts')

    def _answer_file(self, row):
        attempt_dir = self.trials.workspace.root / row['trial_id'] / 'attempt-1'
        return attempt_dir / 'outputs' / 'answer.json'

    # -- reservation --------------------------------------------------------------------

    def test_replayed_reservation_returns_same_trial_and_books_exactly_one_call(self):
        trial = self.reserve()
        self.assertEqual(trial, self.reserve())
        current = self.trials.get(self.owner, trial['trial_id'])
        self.assertEqual(
            (current['status'], current['generation'], current['attempt']), ('reserved', 1, 1)
        )
        call = self.ledger.get(first_call_id(current))
        self.assertEqual(call['purpose'], 'improve_probe')
        self.assertEqual(call['context_ref'], 'improvement:experiment-1')
        self.assertEqual(call['mirror_ref'], 'improvement_trial:' + trial['trial_id'])
        self.assertEqual(self._count('goals'), 0)
        self.assertEqual(self._count('agent_calls'), 1)
        self.assertFalse((self.root / 'team.sqlite3').exists())
        self.assertNotIn('private-answer', json.dumps(current))

    def test_parallel_reservations_with_different_keys_collapse_to_one_trial(self):
        keys = ('parallel-trial-0001', 'parallel-trial-0002')
        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.map(self.reserve, keys)
        self.assertEqual(left['trial_id'], right['trial_id'])
        self.assertEqual(self._count('agent_calls'), 1)

    def test_stale_pins_or_foreign_brain_cannot_reserve_or_read(self):
        pins = self.request['pins']
        stale_requests = (
            {'pins': {**pins, 'policy_version': 999}},
            {'target_generations': dict.fromkeys(self.request['target_generations'], 999)},
            {'pins': {**pins, 'engine_config_hash': 'c' * 64}},
        )
        for changes in stale_requests:
            with self.subTest(changes=changes), self.assertRaises((ValueError, IM.ConflictError)):
                self.reserve(**changes)
        trial = self.reserve()
        with self.assertRaises(PermissionError):
            self.trials.get(self.other, trial['trial_id'])

    def test_non_anthropic_provider_or_unscoped_experiment_is_refused_up_front(self):
        foreign_engine = {**self.request['engine_config'], 'provider': 'openai'}
        pins = self.request['pins']
        invalid_requests = (
            {
                'engine_config': foreign_engine,
                'pins': {**pins, 'engine_config_hash': IM._hash(foreign_engine)},
            },
            {'pins': {**pins, 'experiment_id': 'unscoped/experiment'}},
        )
        for number, changes in enumerate(invalid_requests):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.reserve('invalid-request-' + str(number), **changes)

    def test_bool_generation_is_refused_and_full_call_budget_creates_nothing(self):
        trial = self.reserve()
        with self.assertRaises(IM.ConflictError):
            self.trials.claim(self.owner, trial['trial_id'], expected_generation=True)
        with (
            patch.object(fixtures.RS, '_under_ceiling', return_value=False),
            self.assertRaises(IM.ConflictError),
        ):
            self.reserve('capacity-empty-trial', repeat=2)
        self.assertEqual(self._count('improvement_trials'), 1)
        self.assertEqual(self._count('agent_calls'), 1)

    # -- the one-model-per-brain slot ---------------------------------------------------

    def test_two_trials_of_one_brain_race_for_a_single_engine_slot(self):
        first = self.prepared()
        second = self._prepare(self.owner, self.reserve('second-model-slot', repeat=2))
        contenders = [first, second]

        def try_start(contender):
            row, token = contender
            # A fresh store per thread: the only thing they share is the database gate.
            separate = IT.TrialStore(self.assets)
            try:
                return separate.start_engine(self.owner, row['trial_id'], **lease_of(row, token))
            except IM.ConflictError as error:
                return str(error)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(try_start, contenders))
        started = [item for item in outcomes if isinstance(item, dict)]
        refusals = [item for item in outcomes if isinstance(item, str)]
        self.assertEqual(len(started), 1, 'One brain started multiple model trials')
        self.assertEqual(refusals, ['trial_brain_capacity_unavailable'])

        loser = contenders[[isinstance(item, str) for item in outcomes].index(True)]
        loser_row = loser[0]
        self.assertEqual(self._status(loser_row), 'prepared')
        self.assertIsNone(self._engine_marker(loser_row))
        self._cancel(started[0], 'release-model-slot')
        retried = try_start(loser)
        self.assertIsInstance(retried, dict)
        self.assertEqual(retried['status'], 'running')

    def test_engine_slot_is_per_brain_so_another_brain_still_starts(self):
        mine, _, _ = self._running()

        neighbour = fixtures.ImprovementCaseTests()
        neighbour.owner = self.other
        neighbour.assets = self.assets
        neighbour.cases = self.cases
        case_set, _ = neighbour.case_set()
        request = copy.deepcopy(self.request)
        request['pins'] = neighbour.pins(
            case_set, engine_config_hash=self.request['pins']['engine_config_hash']
        )
        request['case_set_id'] = case_set['case_set_id']
        request['target_generations'] = self._generations_of(self.other)
        reserved = self.trials.reserve(self.other, request, event_key='other-brain-model-slot')

        theirs, their_token = self._prepare(self.other, reserved)
        running = self._start(theirs, their_token, principal=self.other)
        self.assertEqual(running['status'], 'running')
        self.assertEqual(self._status(mine), 'running')

    # -- cancellation and recovery ------------------------------------------------------

    def test_cancelling_a_claimed_trial_refunds_and_kills_its_lease(self):
        trial = self.reserve()
        claim = self.trials.claim(self.owner, trial['trial_id'], expected_generation=1)
        self.assertNotIn('lease_token', self.trials.get(self.owner, trial['trial_id']))
        closed = self._cancel(claim, 'trial-cancel-0001')
        self.assertEqual(closed['status'], 'cancelled')
        self.assertEqual(
            self._call_status(self.trials.get(self.owner, trial['trial_id'])), 'refunded'
        )
        with self.assertRaises(IM.ConflictError):
            self._start(claim, claim['lease_token'])

    def test_expired_claim_recovers_as_not_run_with_one_refunded_attempt(self):
        trial = self.reserve()
        self.trials.claim(
            self.owner, trial['trial_id'], expected_generation=1, now=100, lease_seconds=10
        )
        self.assertEqual(self.trials.recover(self.owner, now=111)['not_run'], 1)
        current = self.trials.get(self.owner, trial['trial_id'])
        self.assertEqual((current['status'], len(current['attempts'])), ('not_run', 1))
        self.assertEqual(self._call_status(current), 'refunded')
        self.assertEqual(self.trials.recover(self.owner, now=112)['not_run'], 0)

    def test_failed_engine_start_rolls_back_marker_and_status_together(self):
        trial, token = self.prepared()
        self._sql(
            'CREATE TRIGGER fail_trial_start BEFORE UPDATE ON improvement_trial_attempts '
            "WHEN NEW.status='running' BEGIN SELECT RAISE(ABORT,'injected_atomic_failure'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self._start(trial, token)
        call_id = first_call_id(trial)
        self.assertIsNone(self.ledger.get(call_id)['engine_at'])
        self.assertEqual(self._status(trial), 'prepared')

        self._sql('DROP TRIGGER fail_trial_start')
        running = self._start(trial, token)
        self._cancel(running, 'cancel-after-engine')
        self.assertEqual(self.ledger.get(call_id)['status'], 'interrupted')
        self.assertIsNotNone(self.ledger.get(call_id)['engine_at'])
        self.assertFalse(self.ledger.refund(call_id))

    def test_recovery_after_engine_start_marks_unknown_on_the_same_attempt(self):
        trial, _, _ = self._running()
        summary = self.trials.recover(self.owner, now=time.time() + 61)
        self.assertEqual(summary['unknown'], 1)
        current = self.trials.get(self.owner, trial['trial_id'])
        self.assertEqual((current['status'], len(current['attempts'])), ('unknown', 1))
        self.assertEqual(self._call_status(current), 'interrupted')

    def test_policy_off_after_prepare_blocks_start_but_cancel_still_refunds(self):
        trial, token = self.prepared()
        self._turn_policy_off('off-after-prepare')
        with self.assertRaises(PermissionError):
            self._start(trial, token)
        self._cancel(trial, 'cancel-revoked-trial')
        self.assertEqual(self._call_status(trial), 'refunded')

    # -- materialization and workspace preparation ---------------------------------------

    def test_qualification_is_consumed_only_when_complete_context_materializes(self):
        hold = self.cases.reserve_qualification(
            self.owner,
            self.request['case_set_id'],
            self.request['pins'],
            event_key='qualification-for-trial',
        )
        trial = self.reserve(case_id='case-2', qualification_id=hold['reservation_id'])
        claim = self.trials.claim(self.owner, trial['trial_id'], expected_generation=1)
        lease = lease_of(claim, claim['lease_token'])
        partial_context = {**self.context, 'coverage': 'unknown'}
        with self.assertRaises(IM.ConflictError):
            self.trials.materialize(
                self.owner, trial['trial_id'], baseline_context=partial_context, **lease
            )
        qualification_status = 'SELECT status FROM improvement_qualification'
        self.assertEqual(self._scalar(qualification_status), 'reserved')
        manifest = self.trials.materialize(
            self.owner, trial['trial_id'], baseline_context=self.context, **lease
        )
        self.assertEqual(self._scalar(qualification_status), 'consumed')
        self.assertEqual(manifest['learning_origin'], 'qualification')
        self.assertNotIn('private-answer', json.dumps(manifest))
        self.assertNotIn('host-checker-v1', json.dumps(manifest))

    def test_journal_edited_to_match_forged_hash_is_still_rejected(self):
        trial = self.reserve()
        claim = self.trials.claim(self.owner, trial['trial_id'], expected_generation=1)
        lease = lease_of(claim, claim['lease_token'])
        manifest = self.trials.materialize(
            self.owner, trial['trial_id'], baseline_context=self.context, **lease
        )
        receipt = self.trials.workspace.prepare(trial['trial_id'], 1, manifest)
        receipt['effective_hash'] = 'f' * 64
        # Rewrite the on-disk journal so it agrees with the forged receipt.
        _, journal = self.trials.workspace._paths(trial['trial_id'], 1)
        entry = json.loads(journal.read_text())
        entry['receipt'] = receipt
        journal.write_text(IM._json(entry))
        with self.assertRaises((ValueError, IM.ConflictError)):
            self.trials.prepared(self.owner, trial['trial_id'], receipt=receipt, **lease)
        self.assertIsNone(self._engine_marker(trial))

    def test_prepare_without_committed_exposure_is_rejected(self):
        trial = self.reserve()
        claim = self.trials.claim(self.owner, trial['trial_id'], expected_generation=1)
        # Build the very same manifest bytes while skipping the exposure transaction.
        with self.rs._conn() as connection:
            stored = self.trials._row(connection, self.owner.brain_id, trial['trial_id'])
            manifest = self.trials._materialization(connection, stored, self.context)
        receipt = self.trials.workspace.prepare(trial['trial_id'], 1, manifest)
        with self.assertRaises(IM.ConflictError):
            self.trials.prepared(
                self.owner,
                trial['trial_id'],
                receipt=receipt,
                **lease_of(claim, claim['lease_token']),
            )

    # -- schema migration ---------------------------------------------------------------

    def test_schema_two_store_reads_without_migrating_and_bad_upgrade_rolls_back(self):
        import improvement_trial_schema as schema

        self._turn_policy_off('off-before-upgrade')
        with self.rs._conn() as connection:
            contract_id = connection.execute('SELECT id FROM improvement_contracts').fetchone()[0]
            # Strip every later table so what remains is a real schema-2 store.
            connection.execute('DROP TRIGGER improvement_preparation_arm_fence')
            connection.execute('DROP TRIGGER improvement_legacy_trial_view_fence')
            for table in LATER_FAMILY_TABLES + TRIAL_ERA_TABLES:
                connection.execute('DROP TABLE ' + table)
            connection.execute('UPDATE improvement_schema SET version=2')

        self.assertEqual(self.cases.get_contract(self.owner, contract_id)['contract']['version'], 1)
        with self.assertRaises(PermissionError):
            self.trials.get(self.owner, 'missing-trial')
        self.assertEqual(IM._schema_version(self.rs), 2)

        broken_ddl = (*schema.SCHEMA, 'INVALID TRIAL DDL')
        with (
            patch.object(schema, 'SCHEMA', broken_ddl),
            self.assertRaises(sqlite3.OperationalError),
        ):
            IM.ensure(self.rs)
        self.assertEqual(IM._schema_version(self.rs), 2)
        with self.rs._conn() as connection:
            leftover = connection.execute(
                "SELECT name FROM sqlite_master WHERE name='improvement_trials'"
            ).fetchone()
        self.assertIsNone(leftover)

        IM.ensure(self.rs)
        self.assertEqual(IM._schema_version(self.rs), IM.SCHEMA_VERSION)
        self.assertEqual(self.assets.get_policy(self.owner), {'mode': 'off', 'version': 1})

    # -- leases -------------------------------------------------------------------------

    def test_lease_expiring_while_waiting_for_the_lock_refuses_engine_start(self):
        trial, token = self.prepared()
        deadline = self._lease_deadline()
        now = [deadline - 1]
        real_transaction = self.rs._Tx

        @contextmanager
        def slow_transaction(store):
            # The lease runs out while the caller is still waiting for the write lock.
            with real_transaction(store) as connection:
                now[0] = deadline + 1
                yield connection

        with (
            patch.object(self.rs, '_Tx', slow_transaction),
            patch('time.time', side_effect=lambda: now[0]),
        ):
            with self.assertRaises(IM.ConflictError):
                self._start(trial, token)
        self.assertIsNone(self._engine_marker(trial))

    def test_heartbeat_renews_a_live_lease_and_keeps_the_generation(self):
        trial, token = self.prepared()
        deadline = self._lease_deadline()
        renewed = self.trials.heartbeat(
            self.owner,
            trial['trial_id'],
            now=deadline - 1,
            lease_seconds=10,
            **lease_of(trial, token),
        )
        self.assertEqual(renewed['generation'], trial['generation'])
        self.assertGreater(renewed['lease_until'], deadline)
        self.assertEqual(self.trials.recover(self.owner, now=deadline + 1)['not_run'], 0)
        with self.assertRaises(IM.ConflictError):
            self.trials.heartbeat(
                self.owner, trial['trial_id'], now=deadline + 10, **lease_of(trial, token)
            )

    # -- observation trace --------------------------------------------------------------

    def test_observations_are_append_only_replayable_and_brain_scoped(self):
        trial, token = self.prepared()
        ready = self.packet(trial)
        stored = self._append(trial, ready, token)
        self.assertEqual(stored, self._append(trial, ready, token))
        self.assertEqual(self.trials.read_observation(self.owner, trial['trial_id'], 1, 1), ready)
        with self.assertRaises(IM.ConflictError):
            self._append(trial, {**ready, 'capability_hash': 'e' * 64}, token)
        with self.assertRaises(PermissionError):
            self.trials.read_observation(self.other, trial['trial_id'], 1, 1)
        with self.rs._conn() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute('DELETE FROM improvement_trial_observations')

    def test_megabyte_packet_round_trips_and_lost_chunk_reads_as_unavailable(self):
        trial, token = self.prepared()
        huge = {'type': 'artifact', 'content': 'x' * (1024 * 1024) + '\r\n'}
        event = self.packet(trial, kind='engine_event', event=huge)
        self._append(trial, event, token)
        self.assertEqual(self.trials.read_observation(self.owner, trial['trial_id'], 1, 1), event)
        chunks = json.loads(
            self._scalar('SELECT blob_hashes_json FROM improvement_trial_observations')
        )
        self.assertGreater(len(chunks), 1)
        self.assets.blobs._path(self.owner.brain_id, chunks[-1]).unlink()
        with self.assertRaises(IM.AssetUnavailable):
            self.trials.read_observation(self.owner, trial['trial_id'], 1, 1)

    def test_late_packet_after_cancel_is_kept_without_reopening_the_trial(self):
        trial, token = self.prepared()
        self._append(trial, self.packet(trial), token)
        running = self._start(trial, token)
        cancelled = self._cancel(running, 'cancel-trace-trial')
        straggler = self.packet(trial, 2, 'engine_event')
        with self.assertRaises(IM.ConflictError):
            self._append(running, straggler, token)
        accepted = self.trials.append_observation(
            self.owner, trial['trial_id'], straggler, attempt=1, lease_token=token, late=True
        )
        self.assertTrue(accepted['late'])
        current = self.trials.get(self.owner, trial['trial_id'])
        self.assertEqual(
            (current['status'], current['generation']), ('cancelled', cancelled['generation'])
        )
        self.assertEqual(self._call_status(current), 'interrupted')

    def test_parallel_replay_and_bad_identity_packets_leave_one_row(self):
        trial, token = self.prepared()
        ready = self.packet(trial)
        lease = lease_of(trial, token)
        with ThreadPoolExecutor(max_workers=2) as pool:
            replays = list(pool.map(lambda _: self._append(trial, ready, token), (1, 2)))
        self.assertEqual(replays[0], replays[1])
        rejected = (
            (self.packet(trial, 2, input_hash='f' * 64), {}),
            (self.packet(trial, 2), {'lease_token': 'forged'}),
            (self.packet(trial, 3), {}),
        )
        for packet, changes in rejected:
            with self.subTest(changes=changes), self.assertRaises(IM.ConflictError):
                self.trials.append_observation(
                    self.owner, trial['trial_id'], packet, **{**lease, **changes}
                )
        self.assertEqual(self._count('improvement_trial_observations'), 1)

    def test_policy_off_refuses_heartbeat_but_keeps_recorded_trace(self):
        trial, token = self.prepared()
        self._append(trial, self.packet(trial), token)
        self._turn_policy_off('revoke-heartbeat-policy')
        with self.assertRaises(PermissionError):
            self.trials.heartbeat(self.owner, trial['trial_id'], **lease_of(trial, token))
        first = self.trials.read_observation(self.owner, trial['trial_id'], 1, 1)
        self.assertEqual(first['type'], 'worker_ready')

    # -- staging the product ------------------------------------------------------------

    def test_finished_trace_stages_artifact_and_receipt_while_call_stays_open(self):
        trial, token, raw, receipt = self.product_trace()
        staged = self._stage(trial, token)
        self.assertEqual(staged['status'], 'evaluating')
        self.assertEqual(self.trials.read_artifact(self.owner, trial['trial_id'], 1), raw)
        self.assertEqual(self.trials.read_receipt(self.owner, trial['trial_id'], 1), receipt)
        self.assertEqual(self._answer_file(trial).read_bytes(), raw)
        self.assertEqual(self._call_status(trial), 'running')
        with self.rs._conn() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute('DELETE FROM improvement_trial_artifacts')
        with self.assertRaises(PermissionError):
            self.trials.read_artifact(self.other, trial['trial_id'], 1)

    def test_two_final_artifacts_cannot_be_staged(self):
        trial, token, _, _ = self.product_trace(extra_artifact='different final output')
        with self.assertRaises(IM.ConflictError):
            self._stage(trial, token)
        self.assertEqual(self._count('improvement_trial_artifacts'), 0)

    def test_trace_without_worker_complete_cannot_be_staged(self):
        trial, token, _, _ = self.product_trace(complete=False)
        with self.assertRaises(IM.ConflictError):
            self._stage(trial, token)

    def test_resumed_staging_refuses_to_overwrite_an_edited_answer(self):
        trial, token, _, _ = self.product_trace()
        staged = self._stage(trial, token)
        answer = self._answer_file(trial)
        answer.write_bytes(b'Owner edit in scratch output')
        with self.assertRaises(IM.ConflictError):
            self._stage(staged, token)
        self.assertEqual(answer.read_bytes(), b'Owner edit in scratch output')

    def test_owner_file_published_first_is_never_replaced(self):
        import improvement_trial_products as products

        trial, token, _, _ = self.product_trace()
        answer = self._answer_file(trial)

        def owner_publishes_first(source, destination):
            answer.write_bytes(b'Concurrent owner output')
            raise FileExistsError('owner won publication')

        with (
            patch.object(products.os, 'link', side_effect=owner_publishes_first),
            self.assertRaises(IM.ConflictError),
        ):
            self._stage(trial, token)
        self.assertEqual(answer.read_bytes(), b'Concurrent owner output')
        self.assertEqual(self._count('improvement_trial_artifacts'), 0)

    # -- host aborts and unclaimed rejection ---------------------------------------------

    def test_host_abort_before_engine_refunds_with_its_reason(self):
        trial, token = self.prepared()
        closed = self.trials.abort(
            self.owner,
            trial['trial_id'],
            reason='unsupported_configuration',
            **lease_of(trial, token),
        )
        self.assertEqual(closed['status'], 'not_run')
        self.assertEqual(closed['attempts'][0]['failure_reason'], 'unsupported_configuration')
        self.assertEqual(self._call_status(trial), 'refunded')

    def test_abort_after_engine_on_expired_lease_closes_without_refund(self):
        trial, running, token = self._running()
        self._sql(
            'UPDATE improvement_trial_attempts SET lease_until=1 WHERE trial_id=?',
            (trial['trial_id'],),
        )
        with self.assertRaises(IM.ConflictError):
            self.trials.abort(
                self.owner, trial['trial_id'], reason='worker_failed', **lease_of(running, 'forged')
            )
        closed = self.trials.abort(
            self.owner, trial['trial_id'], reason='worker_failed', **lease_of(running, token)
        )
        self.assertEqual(closed['status'], 'unknown')
        self.assertEqual(self._call_status(trial), 'interrupted')
        self.assertFalse(self.ledger.refund(first_call_id(trial)))

    def test_abort_rejects_free_text_and_returns_the_existing_cancellation(self):
        trial, token = self.prepared()
        lease = lease_of(trial, token)
        with self.assertRaises(ValueError):
            self.trials.abort(
                self.owner,
                trial['trial_id'],
                reason='arbitrary raw secret or exception text',
                **lease,
            )
        cancelled = self._cancel(trial, 'external-cancel-abort')
        late_abort = self.trials.abort(self.owner, trial['trial_id'], reason='cancelled', **lease)
        self.assertEqual(late_abort, cancelled)

    def _reject_unclaimed(self, trial, generation=1):
        return self.trials.reject_unclaimed(
            self.owner,
            trial['trial_id'],
            expected_generation=generation,
            reason='authority_changed',
        )

    def test_unclaimed_rejection_after_policy_off_refunds_and_replays(self):
        trial = self.reserve()
        self._turn_policy_off('revoke-before-host-claim')
        rejected = self._reject_unclaimed(trial)
        self.assertEqual(rejected['status'], 'not_run')
        self.assertEqual(rejected['attempts'][0]['failure_reason'], 'authority_changed')
        self.assertEqual(self._call_status(trial), 'refunded')
        self.assertEqual(self._reject_unclaimed(trial), rejected)

    def test_unclaimed_rejection_refuses_a_trial_another_host_claimed(self):
        trial = self.reserve()
        self.trials.claim(self.owner, trial['trial_id'], expected_generation=1)
        snapshot = self.trials.get(self.owner, trial['trial_id'])
        for generation in (1, snapshot['generation']):
            with self.subTest(generation=generation), self.assertRaises(IM.ConflictError):
                self._reject_unclaimed(trial, generation)
        self.assertEqual(self.trials.get(self.owner, trial['trial_id']), snapshot)
        self.assertEqual(self._call_status(trial), 'reserved')

    def test_unclaimed_rejection_rolls_back_when_its_event_insert_fails(self):
        trial = self.reserve()
        self._sql(
            'CREATE TRIGGER reject_failure BEFORE INSERT ON improvement_events '
            "WHEN NEW.operation='trial_reject' BEGIN SELECT RAISE(ABORT,'injected'); END"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self._reject_unclaimed(trial)
        self.assertEqual(self._status(trial), 'reserved')
        self.assertEqual(self._call_status(trial), 'reserved')


if __name__ == '__main__':
    unittest.main()
