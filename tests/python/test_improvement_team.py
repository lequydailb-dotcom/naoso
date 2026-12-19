"""Team trials (M7) and recipe transfer.

Covers three ideas: two team pins are only comparable when exactly the declared change moved
(T01), a team trial report stays scoped to the team and changes nothing in production (T02), and
a recipe moved to a new target always starts out untested.
"""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
import improvement_team as T

TEAM_ROW = {
    'team_id': 'team-1',
    'brain_id': '/brain',
    'leader_key': 'agent-a',
    'leader_mode': 'limited',
    'work_mode': 'gated',
}
LEADER = {'agent_key': 'agent-a', 'role': 'leader'}
MEMBER = {'agent_key': 'agent-b', 'role': 'member'}
ROSTER = [LEADER, MEMBER]

# The change most tests declare: agent-b's procedure was edited.
B_PROCEDURE = {'kind': 'procedure', 'ref': 'agent-b'}
REPORT_SKILL = {'kind': 'skill', 'ref': 'report'}
EMAIL_SKILL = {'kind': 'skill', 'ref': 'email'}
WIN = {'candidate': 'win'}


def member_cards(changes=None):
    """Return what the host knows about each agent, with optional per-agent field edits."""
    cards = {
        'agent-a': dict(
            slug='a',
            agent_hash='ha',
            owner_rules_hash='ra',
            procedure='',
            skills={'report': 's1'},
            provider='p',
            model='m1',
            reasoning='medium',
        ),
        'agent-b': dict(
            slug='b',
            agent_hash='hb',
            owner_rules_hash='rb',
            procedure='',
            skills={'report': 's1', 'email': 'e1'},
            provider='p',
            model='m2',
            reasoning='high',
        ),
    }
    for agent, fields in (changes or {}).items():
        cards[agent] = cards[agent] | fields
    return cards


def pinned(changes=None, *, roster=ROSTER, team=TEAM_ROW, contract='acc'):
    cards = member_cards(changes)
    return T.pin_manifest(team, roster, lambda key: cards.get(key), contract)


def reason_of(baseline, candidate, change):
    return T.compare(baseline, candidate, change)['reason']


class TeamPinTests(unittest.TestCase):
    def test_procedure_edit_is_comparable_only_for_the_member_that_changed(self):
        baseline = pinned()
        edited = pinned({'agent-b': {'procedure': 'iao_1'}})
        self.assertTrue(T.compare(baseline, edited, B_PROCEDURE)['comparable'])
        self.assertEqual(
            reason_of(baseline, edited, {'kind': 'procedure', 'ref': 'agent-a'}),
            'unexpected_change',
        )
        self.assertEqual(reason_of(baseline, edited, REPORT_SKILL), 'unexpected_change')
        # Declaring a change that did not happen is also refused.
        self.assertEqual(reason_of(baseline, pinned(), B_PROCEDURE), 'change_not_observed')

    def test_skill_version_bump_is_comparable_and_not_confused_with_procedure(self):
        baseline = pinned()
        bumped = pinned(
            {
                'agent-a': {'skills': {'report': 's2'}},
                'agent-b': {'skills': {'report': 's2', 'email': 'e1'}},
            }
        )
        self.assertTrue(T.compare(baseline, bumped, REPORT_SKILL)['comparable'])
        self.assertEqual(reason_of(baseline, bumped, EMAIL_SKILL), 'unexpected_change')
        # The two sides really are different pins, not one id reused twice.
        self.assertNotEqual(IM._hash(baseline), IM._hash(bumped))
        extra_grant = pinned({'agent-a': {'skills': {'report': 's1', 'email': 'e1'}}})
        self.assertEqual(reason_of(baseline, extra_grant, EMAIL_SKILL), 'skill_grant_changed')

    def test_structural_model_or_agent_file_changes_make_a_different_experiment(self):
        baseline = pinned()
        expected = (
            ('topology_changed', pinned(roster=[LEADER, MEMBER | {'role': 'reviewer'}])),
            ('topology_changed', pinned(roster=[LEADER])),
            ('topology_changed', pinned(team=TEAM_ROW | {'leader_key': 'agent-b'})),
            ('topology_changed', pinned(team=TEAM_ROW | {'work_mode': 'full'})),
            ('topology_changed', pinned(contract='other')),
            ('model_changed', pinned({'agent-a': {'model': 'm9'}})),
            ('model_changed', pinned({'agent-b': {'provider': 'q'}})),
            ('agent_changed', pinned({'agent-b': {'agent_hash': 'hb2', 'procedure': 'iao_1'}})),
            (
                'agent_changed',
                pinned({'agent-b': {'owner_rules_hash': 'rb2', 'procedure': 'iao_1'}}),
            ),
        )
        for reason, candidate in expected:
            with self.subTest(reason=reason):
                self.assertEqual(reason_of(baseline, candidate, B_PROCEDURE), reason)

    def test_unknown_member_blocks_the_pin(self):
        cards = member_cards()
        with self.assertRaisesRegex(PermissionError, 'team_member_unavailable'):
            T.pin_manifest(TEAM_ROW, ROSTER + [{'agent_key': 'gone'}], cards.get, 'acc')

    def test_report_stays_inside_the_team_and_touches_no_production(self):
        summary = T.report({'comparable': True}, B_PROCEDURE, WIN)
        fields = ('verdict', 'scope', 'transfer', 'production_effects', 'learning_frozen')
        self.assertEqual(
            tuple(summary[name] for name in fields), ('win', 'team', 'untested', [], False)
        )
        refused = T.report({'comparable': False, 'reason': 'model_changed'}, B_PROCEDURE, WIN)
        self.assertEqual(refused['verdict'], 'incomparable')

        malformed_arms = ({}, {'candidate': 'great'}, {'candidate': 'win', 'combined': 'win'})
        for arms in malformed_arms:
            with self.assertRaises(ValueError):
                T.report({'comparable': True}, B_PROCEDURE, arms)
        malformed_changes = (
            {'kind': 'procedure', 'agent_key': 'b'},
            {'kind': 'rename', 'ref': 'b'},
        )
        for change in malformed_changes:
            with self.assertRaises(ValueError):
                T.validate_change(change)


class TransferTargetTests(unittest.TestCase):
    def test_only_known_target_shapes_are_accepted(self):
        team_target = {'kind': 'team', 'ref': 'team-1'}
        self.assertEqual(T.target(team_target), {'kind': 'team', 'ref': 'team-1'})
        rejected = (
            {'kind': 'brain', 'ref': 'x'},
            {'kind': 'agent'},
            {'kind': 'agent', 'ref': '../x\n'},
            'agent',
        )
        for candidate in rejected:
            with self.assertRaises(ValueError):
                T.target(candidate)


class ArchiveBackedCase(unittest.TestCase):
    """Borrows the recipe archive fixture so each test gets a fresh store and owner."""

    def setUp(self):
        import test_improvement_recipe_archive as archive_fixture

        self.archive = archive_fixture.RecipeArchiveTests()
        self.archive.setUp()
        self.addCleanup(self.archive.doCleanups)
        self.owner = self.archive.owner
        self.assets = self.archive.assets
        self.store = self.archive.store
        IM.ensure(self.store)

    def raw_connection(self):
        return closing(sqlite3.connect(self.store.path))


class TeamTrialStoreTests(ArchiveBackedCase):
    def setUp(self):
        super().setUp()
        self.team = TEAM_ROW | {'brain_id': self.owner.brain_id}
        self.cards = member_cards()
        self.trials = T.TeamTrials(
            self.assets,
            read_team=lambda brain, team_id: (self.team, ROSTER),
            member_info=lambda brain, key: self.cards.get(key),
            contract=self.contract_for_task,
        )

    @staticmethod
    def contract_for_task(brain, team_id, task_id):
        if task_id == 'task-1':
            return 'criteria-1'
        raise PermissionError('team_task_unavailable')

    def edit_card(self, agent, **fields):
        self.cards[agent] = self.cards[agent] | fields

    def pin_task_one(self, key):
        return self.trials.pin(self.owner, 'team-1', task_id='task-1', event_key=key)

    def record(self, baseline, candidate, change=B_PROCEDURE, arms=WIN, *, key):
        return self.trials.record(self.owner, baseline, candidate, change, arms, event_key=key)

    def test_pinning_recording_and_listing_leave_team_work_untouched(self):
        baseline = self.pin_task_one('team-pin-base')
        self.assertEqual(baseline['manifest']['contract'], 'criteria-1')
        # Same ground under a new key gives back the same pin.
        self.assertEqual(self.pin_task_one('team-pin-base-2')['pin_id'], baseline['pin_id'])

        self.edit_card('agent-b', procedure='iao_' + '1' * 32)
        # Retrying the first key after the ground moved still returns the first pin.
        self.assertEqual(self.pin_task_one('team-pin-base'), baseline)
        candidate = self.pin_task_one('team-pin-cand')

        trial = self.record(baseline['pin_id'], candidate['pin_id'], key='team-trial-1')
        self.assertEqual(
            (trial['verdict'], trial['production_effects'], trial['transfer']),
            ('win', [], 'untested'),
        )
        replay = self.record(baseline['pin_id'], candidate['pin_id'], key='team-trial-1')
        self.assertEqual(replay, trial)
        listed = self.trials.trials(self.owner, 'team-1')
        self.assertEqual(listed[0]['trial_id'], trial['trial_id'])

        self.edit_card('agent-a', model='m9')
        moved = self.pin_task_one('team-pin-model')
        mismatch = self.record(baseline['pin_id'], moved['pin_id'], key='team-trial-2')
        self.assertEqual(
            (mismatch['verdict'], mismatch['comparison']['reason']),
            ('incomparable', 'model_changed'),
        )

        bad_pairs = (
            ((baseline['pin_id'], baseline['pin_id']), 'two_pins'),
            (({'x': 1}, candidate['pin_id']), 'invalid_team_pin'),
        )
        for (left, right), reason in bad_pairs:
            with self.assertRaisesRegex(ValueError, reason):
                self.record(left, right, key='team-trial-bad')

    def test_skill_bump_trial_stores_two_distinct_pins(self):
        baseline = self.trials.pin(self.owner, 'team-1', event_key='team-pin-skill-base')
        self.edit_card('agent-a', skills={'report': 's2'})
        self.edit_card('agent-b', skills={'report': 's2', 'email': 'e1'})
        candidate = self.trials.pin(self.owner, 'team-1', event_key='team-pin-skill-cand')
        trial = self.record(
            baseline['pin_id'],
            candidate['pin_id'],
            REPORT_SKILL,
            {'candidate': 'tie'},
            key='team-trial-skill',
        )
        self.assertEqual(trial['verdict'], 'tie')

    def test_other_teams_tasks_and_pins_are_refused(self):
        with self.assertRaisesRegex(PermissionError, 'team_task_unavailable'):
            self.trials.pin(
                self.owner,
                'team-1',
                task_id='task-of-other-team',
                event_key='team-pin-foreign-task',
            )

        self.team = self.team | {'brain_id': '/other'}
        with self.assertRaisesRegex(PermissionError, 'team_unavailable'):
            self.trials.pin(self.owner, 'team-1', event_key='team-pin-foreign')

        self.team = self.team | {'brain_id': self.owner.brain_id}
        first_team_pin = self.trials.pin(self.owner, 'team-1', event_key='team-pin-one')
        self.team = self.team | {'team_id': 'team-2'}
        second_team_pin = self.trials.pin(self.owner, 'team-2', event_key='team-pin-two')
        with self.assertRaisesRegex(ValueError, 'different_teams'):
            self.record(first_team_pin['pin_id'], second_team_pin['pin_id'], key='team-trial-x')

        # Stored pins are write-once at the database level.
        with self.raw_connection() as conn:
            for statement in (
                "UPDATE improvement_team_pins SET manifest_json='{}'",
                'DELETE FROM improvement_team_pins',
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.DatabaseError):
                    conn.execute(statement)

    def test_upgrade_from_schema_fifteen_creates_m7_tables_and_backs_up_once(self):
        import improvement_team_schema as S

        m7_tables = (
            'improvement_imports',
            'improvement_refinements',
            'improvement_transfers',
            'improvement_team_trials',
            'improvement_team_pins',
        )
        with self.store._Tx(self.store) as conn:
            for table in m7_tables:
                conn.execute(f'DROP TABLE {table}')
            leftovers = [
                name
                for name in S._NAMES
                if conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (name,)).fetchone()
            ]
            self.assertFalse(any(leftovers))
            conn.execute('UPDATE improvement_schema SET version=15 WHERE id=1')

        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        backup_pattern = self.store.path.name + '.pre-improvement-m7-team.bak'
        self.assertEqual(len(list(self.store.path.parent.glob(backup_pattern))), 1)
        # Running ensure again on the upgraded file must not take a second backup.
        with patch.object(
            self.store, '_backup_before', side_effect=AssertionError('no second backup')
        ):
            IM.ensure(self.store)

    def build_client(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import improvement_activation_api as API

        transfers = T.RecipeTransfers(self.assets)
        app = FastAPI()
        deps = API.ActivationApiDeps(
            activations=lambda: None,
            resolve_brain=lambda value: self.owner.brain_id,
            team_trials=lambda: self.trials,
            recipe_transfers=lambda: transfers,
        )
        API.register(app, deps)
        return TestClient(app)

    def test_http_endpoints_pin_record_list_and_validate(self):
        client = self.build_client()

        def post_pin(key):
            body = {'team_id': 'team-1', 'task_id': 'task-1', 'event_key': key}
            return client.post('/improvement-team-pins', json=body)

        def post_trial(baseline_id, candidate_id, arms, key):
            body = {
                'baseline_pin_id': baseline_id,
                'candidate_pin_id': candidate_id,
                'change': B_PROCEDURE,
                'arms': arms,
                'event_key': key,
            }
            return client.post('/improvement-team-trials', json=body)

        first = post_pin('http-pin-base')
        self.assertEqual(first.status_code, 200, first.text)
        self.edit_card('agent-b', procedure='iao_' + '2' * 32)
        second = post_pin('http-pin-cand').json()

        trial = post_trial(
            first.json()['pin']['pin_id'],
            second['pin']['pin_id'],
            {'candidate': 'tie'},
            'http-trial',
        )
        self.assertEqual(trial.json()['trial']['verdict'], 'tie')
        listing = client.get('/improvement-team-trials?team_id=team-1').json()
        self.assertEqual(len(listing['trials']), 1)

        malformed = post_trial({'x': 1}, 'y', WIN, 'http-trial-bad')
        self.assertEqual(malformed.status_code, 422)
        transfers = client.get('/improvement-recipe-transfers?kind=team&ref=team-1').json()
        self.assertEqual(transfers['transfers'], [])


class RecipeTransferStoreTests(ArchiveBackedCase):
    def setUp(self):
        super().setUp()
        self.recipe = self.archive.capture()['recipe_id']
        self.transfers = T.RecipeTransfers(self.assets)

    def source_verdict(self):
        with self.raw_connection() as conn:
            row = conn.execute(
                'SELECT verdict FROM improvement_recipes WHERE id=?', (self.recipe,)
            ).fetchone()
        return row[0]

    def propose(self, target, key, recipe=None):
        chosen = self.recipe if recipe is None else recipe
        return self.transfers.propose(self.owner, chosen, target, event_key=key)

    def visible_to(self, target):
        return self.transfers.for_target(self.owner, target)

    def test_transfer_starts_untested_and_shows_only_on_its_own_target(self):
        team_one = {'kind': 'team', 'ref': 'team-1'}
        verdict_before = self.source_verdict()

        proposal = self.propose(team_one, 'transfer-team-1')
        self.assertEqual(proposal['evidence'], 'untested')
        again = self.propose(team_one, 'transfer-team-1-again')
        self.assertEqual(again['transfer_id'], proposal['transfer_id'])

        self.assertEqual(
            [item['transfer_id'] for item in self.visible_to(team_one)], [proposal['transfer_id']]
        )
        self.assertEqual(self.visible_to({'kind': 'team', 'ref': 'team-2'}), [])
        self.assertEqual(self.visible_to({'kind': 'agent', 'ref': 'team-1'}), [])
        # Proposing a transfer never rewrites the source recipe's own evidence.
        self.assertEqual(self.source_verdict(), verdict_before)

    def test_expired_or_missing_source_recipe_cannot_be_moved(self):
        agent_b = {'kind': 'agent', 'ref': 'agent-b'}
        self.propose(agent_b, 'transfer-agent-b')
        self.transfers.clock = lambda: 10**12  # far beyond any expiry
        self.assertEqual(self.visible_to(agent_b), [])
        with self.assertRaisesRegex(PermissionError, 'recipe_unavailable'):
            self.propose({'kind': 'engine', 'ref': 'openai'}, 'transfer-late')
        with self.assertRaisesRegex(PermissionError, 'recipe_unavailable'):
            self.propose(agent_b, 'transfer-missing', recipe='missing-recipe')


if __name__ == '__main__':
    unittest.main()
