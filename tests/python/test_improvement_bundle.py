"""Agent plus skill bundles (M6): the manifest checks of A04 and the attribution labels of Q06/Q07,
then the service that applies both halves together and takes both down together."""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_bundle as B
import improvement_store as IM
import test_improvement_activation as activation_base
import test_improvement_agent_procedures as procedure_base

PROCEDURE_ID = 'iap_' + 'a' * 32
SKILL_MEMBER = {'key': 'skill', 'kind': 'skill', 'candidate_id': 'candidate-one'}
PROCEDURE_MEMBER = {
    'key': 'procedure',
    'kind': 'procedure',
    'procedure_id': PROCEDURE_ID,
    'surfaces': ['dm'],
}
FAR_FUTURE = 10**10
# Bundle tables the M6 step creates; dropping them rolls the store back to version 14.
BUNDLE_ERA_TABLES = (
    'improvement_imports',
    'improvement_refinements',
    'improvement_transfers',
    'improvement_team_trials',
    'improvement_team_pins',
    'improvement_bundle_members',
    'improvement_bundle_activations',
)


def manifest(**changes):
    """A valid two-member manifest for `ke-toan`, with any top-level field overridden."""
    draft = {
        'agent': 'ke-toan',
        'members': [dict(SKILL_MEMBER), dict(PROCEDURE_MEMBER)],
        'depends_on': {'procedure': ['skill']},
    }
    draft.update(changes)
    return draft


def with_procedure(**changes):
    """Manifest whose procedure member has the given fields changed."""
    return manifest(members=[SKILL_MEMBER, {**PROCEDURE_MEMBER, **changes}])


def interaction(agent_only, skill_only, combined):
    arms = {'agent_only': agent_only, 'skill_only': skill_only, 'combined': combined}
    return B.attribution(arms)['interaction']


class ManifestTests(unittest.TestCase):
    def test_members_are_ordered_after_what_they_depend_on(self):
        self.assertEqual(B.validate(manifest())['order'], ['skill', 'procedure'])
        unordered = B.validate(manifest(depends_on={}))
        self.assertEqual(unordered['order'], ['procedure', 'skill'])

    def test_bad_manifests_are_refused_with_their_reason(self):
        refusals = {
            'bundle_dependency_cycle': manifest(
                depends_on={'procedure': ['skill'], 'skill': ['procedure']}
            ),
            'bundle_dependency_unknown': manifest(depends_on={'procedure': ['helper']}),
            'bundle_needs_two_members': manifest(members=[SKILL_MEMBER]),
            'bundle_member_kind_repeated': manifest(
                members=[SKILL_MEMBER, {**SKILL_MEMBER, 'key': 'skill2'}]
            ),
            'bundle_surface_not_covered': with_procedure(surfaces=['dm', 'team']),
            'invalid_bundle_member': with_procedure(procedure_id='../x'),
            'invalid_bundle_manifest': {**manifest(), 'extra': 1},
            'invalid_agent_surfaces': with_procedure(surfaces=[]),
        }
        for reason, draft in refusals.items():
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                B.validate(draft)
        # A member may not carry fields of its own, a helper path for instance.
        with_path = manifest(members=[{**SKILL_MEMBER, 'path': 'skills/x'}, PROCEDURE_MEMBER])
        with self.assertRaisesRegex(ValueError, 'invalid_bundle_member'):
            B.validate(with_path)


class AttributionTests(unittest.TestCase):
    def test_a_combined_arm_alone_cannot_split_the_credit(self):
        expected = {
            'bundle': 'win',
            'agent': 'confounded',
            'skill': 'confounded',
            'interaction': 'not_measured',
        }
        self.assertEqual(B.attribution({'combined': 'win'}), expected)

    def test_interaction_is_read_from_the_combined_arm_itself(self):
        self.assertEqual(interaction('win', 'win', 'loss'), 'conflict')
        self.assertEqual(interaction('tie', 'tie', 'win'), 'synergy')
        self.assertEqual(interaction('win', 'tie', 'win'), 'consistent')
        self.assertEqual(interaction('unknown', 'win', 'win'), 'unknown')
        for arms in ({}, {'combined': 'great'}, {'combined': 'win', 'helper_only': 'win'}):
            with self.assertRaises(ValueError):
                B.attribution(arms)


class BundleServiceTests(procedure_base.AgentProcedureBase):
    def setUp(self):
        super().setUp()
        self.bundles = B.Bundles(self.assets, activations=self.activations, procedures=self.service)
        self.procedure = self.stage()

    def manifest(self):
        skill = {'key': 'skill', 'kind': 'skill', 'candidate_id': self.candidate['candidate_id']}
        procedure = {
            'key': 'procedure',
            'kind': 'procedure',
            'procedure_id': self.procedure['procedure_id'],
            'surfaces': ['dm'],
        }
        return {'members': [skill, procedure], 'depends_on': {'procedure': ['skill']}}

    def apply(self, key='bundle-apply', confirmed=True):
        return self.bundles.apply(
            self.owner, 'ke-toan', self.manifest(), owner_confirmed=confirmed, event_key=key
        )

    def revert(self, bundle, generation, key):
        return self.bundles.revert(
            self.owner, bundle['bundle_id'], expected_generation=generation, event_key=key
        )

    def skill_seen(self):
        return activation_base.ActivationBase.seen(self, 'ke-toan')

    def procedure_seen(self, skill_served=True, session_created_at=None):
        import improvement_agent as AG

        definition, memory = self.files['ke-toan']
        return AG.effective_procedure(
            self.root,
            self.keys['ke-toan'],
            'dm',
            agent_text=definition,
            memory_text=memory,
            skill_served=skill_served,
            session_created_at=session_created_at,
        )

    def both_canonical(self):
        self.assertEqual(self.skill_seen(), self.canonical)
        self.assertEqual(self.procedure_seen(), '')

    def none_active(self, rows):
        return all(row['state'] != 'active' for row in rows)

    def test_both_halves_go_live_together_and_leave_together(self):
        with self.assertRaisesRegex(PermissionError, 'confirmation'):
            self.apply(confirmed=False)
        bundle = self.apply()
        self.assertEqual((bundle['state'], bundle['evidence_level']), ('active', 'manual_trial'))
        kinds = sorted(member['kind'] for member in bundle['members'])
        self.assertEqual(kinds, ['procedure', 'skill'])
        # The same event key hands back the same bundle.
        self.assertEqual(self.apply(), bundle)
        self.assertEqual(self.skill_seen(), self.overlay())
        self.assertIn(procedure_base.PROCEDURE, self.procedure_seen())
        self.assertEqual(self.skill.read_bytes(), self.canonical)
        with self.assertRaisesRegex(IM.ConflictError, 'stale'):
            self.revert(bundle, 1, 'bundle-revert-stale')
        reverted = self.revert(bundle, bundle['generation'], 'bundle-revert')
        self.assertEqual(reverted['state'], 'reverted')
        self.both_canonical()
        self.assertEqual(self.service.overlays(self.owner)[0]['state'], 'reverted')

    def test_reverting_one_member_retires_the_bundle(self):
        bundle = self.apply()
        pointers = {member['kind']: member['pointer_id'] for member in bundle['members']}
        self.service.revert(
            self.owner, pointers['procedure'], expected_generation=1, event_key='member-revert'
        )
        # Read time already drops the skill half, before any reconcile has run.
        self.assertEqual(self.skill_seen(), self.canonical)
        self.assertEqual(
            self.bundles.reconcile(self.owner),
            [{'bundle_id': bundle['bundle_id'], 'reason': 'member_unavailable'}],
        )
        with closing(sqlite3.connect(self.store.path)) as db:
            state = db.execute(
                'SELECT state FROM improvement_activations WHERE id=?', (pointers['skill'],)
            ).fetchone()[0]
            self.assertEqual(state, 'reverted')

    def test_owner_edit_to_the_skill_hides_the_procedure(self):
        bundle_id = self.apply()['bundle_id']
        self.skill.write_bytes(self.canonical + b'\nOwner edit.\n')
        self.assertEqual(self.procedure_seen(), '')
        self.assertEqual(
            self.bundles.reconcile(self.owner),
            [{'bundle_id': bundle_id, 'reason': 'member_unavailable'}],
        )
        # Writing the old bytes back does not bring the bundle back by itself.
        self.skill.write_bytes(self.canonical)
        self.both_canonical()

    def test_procedure_is_served_only_alongside_its_skill(self):
        self.apply()
        # Channels that never read the skill (Telegram, CLI, native-skill engines) skip both halves.
        self.assertEqual(self.procedure_seen(skill_served=False), '')
        # The skill half reaches every new turn, so old sessions are not held to the old prompt.
        self.assertIn(procedure_base.PROCEDURE, self.procedure_seen(session_created_at=1.0))

    def test_revoking_the_edit_authority_hides_the_procedure(self):
        from improvement_candidate_records import CandidateRecords

        bundle_id = self.apply()['bundle_id']
        with closing(sqlite3.connect(self.store.path)) as db:
            authority = db.execute(
                'SELECT id FROM improvement_candidate_authorities WHERE candidate_id=?',
                (self.candidate['candidate_id'],),
            ).fetchone()[0]
            generation = db.execute(
                'SELECT generation FROM improvement_candidate_authority_grants '
                'WHERE authority_id=?',
                (authority,),
            ).fetchone()[0]
        CandidateRecords(self.assets).revoke_authority(
            self.owner, authority, expected_generation=generation, event_key='revoke-authority'
        )
        self.assertEqual(self.skill_seen(), self.canonical)
        self.assertEqual(self.procedure_seen(), '')
        self.assertEqual(self.bundles.reconcile(self.owner)[0]['bundle_id'], bundle_id)

    def test_member_pointers_left_behind_are_swept_back(self):
        bundle = self.apply()
        pointers = {member['kind']: member['pointer_id'] for member in bundle['members']}
        # Simulate a crash or error that leaves the members where they were.
        with patch.object(B.Bundles, '_revert_all', return_value=False):
            self.revert(bundle, bundle['generation'], 'bundle-revert-strand')
        # The skill may be reverted on its own again ...
        self.assertEqual(self.bundles.member_of(self.owner, 'skill', pointers['skill']), '')
        # ... but neither half is served without the bundle.
        self.both_canonical()
        self.bundles.reconcile(self.owner)
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'reverted')
        self.assertEqual(self.service.overlays(self.owner)[0]['state'], 'reverted')

    def test_reconcile_taking_over_a_stuck_apply_wins_alone(self):
        real_apply_member = B.Bundles._apply_member
        takeovers = []

        def stall_after_skill(service, principal, bundle_id, agent_slug, clean, member_key):
            real_apply_member(service, principal, bundle_id, agent_slug, clean, member_key)
            if member_key == 'skill':
                # Pretend the apply has hung for ages, so the reconcile below claims it.
                service.clock = lambda: FAR_FUTURE
                takeovers.append(self.bundles.reconcile(self.owner))

        self.bundles.clock = time.time
        stalled = patch.object(B.Bundles, '_apply_member', stall_after_skill)
        with stalled, self.assertRaisesRegex(IM.ConflictError, 'interrupted'):
            self.apply()
        self.assertEqual(takeovers[0][0]['reason'], 'interrupted')
        self.assertEqual(self.bundles.list(self.owner)[0]['state'], 'failed')
        self.both_canonical()
        self.assertTrue(self.none_active(self.activations.list(self.owner)))
        self.assertTrue(self.none_active(self.service.overlays(self.owner)))

    def test_a_failing_member_rolls_the_rest_back(self):
        standalone = self.stage(procedure_base.PROCEDURE + ' Them buoc.', key='stage-standalone')
        self.service.apply(
            self.owner,
            standalone['procedure_id'],
            ['team'],
            owner_confirmed=True,
            event_key='standalone',
        )
        with self.assertRaisesRegex(IM.ConflictError, 'agent_overlay_busy'):
            self.apply()
        latest = self.bundles.list(self.owner)[0]
        self.assertEqual((latest['state'], latest['reason']), ('failed', 'member_apply_failed'))
        self.assertEqual(self.skill_seen(), self.canonical)
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'reverted')

    def test_a_crash_mid_apply_serves_nothing_and_is_recovered_later(self):
        real_apply_member = B.Bundles._apply_member

        def die_after_skill(service, principal, bundle_id, agent_slug, clean, member_key):
            real_apply_member(service, principal, bundle_id, agent_slug, clean, member_key)
            if member_key == 'skill':
                raise SystemExit('process died')

        dying = patch.object(B.Bundles, '_apply_member', die_after_skill)
        with dying, self.assertRaises(SystemExit):
            self.apply()
        self.assertEqual(self.bundles.list(self.owner)[0]['state'], 'applying')
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'active')
        # The skill row is active, yet the bundle gate keeps the half-done bundle unseen.
        self.assertEqual(self.skill_seen(), self.canonical)
        # Too fresh to call dead: the apply could still be running.
        self.assertEqual(self.bundles.reconcile(self.owner), [])
        self.bundles.clock = lambda: FAR_FUTURE
        self.assertEqual(self.bundles.reconcile(self.owner)[0]['reason'], 'interrupted')
        self.assertEqual(self.bundles.list(self.owner)[0]['state'], 'failed')
        self.assertEqual(self.activations.list(self.owner)[0]['state'], 'reverted')

    def test_an_assistant_holds_one_bundle_at_a_time(self):
        self.apply()
        with self.assertRaisesRegex(IM.ConflictError, 'bundle_busy'):
            self.apply(key='bundle-apply-2')

    def test_procedure_staged_for_another_assistant_is_refused(self):
        foreign = self.stage(agent='ban-hang', key='stage-foreign')
        draft = self.manifest()
        draft['members'][1]['procedure_id'] = foreign['procedure_id']
        with self.assertRaisesRegex(PermissionError, 'bundle_member_unavailable'):
            self.bundles.apply(
                self.owner, 'ke-toan', draft, owner_confirmed=True, event_key='bundle-foreign'
            )

    def test_upgrade_from_version_fourteen_creates_tables_and_backs_up_once(self):
        import improvement_bundle_schema as S

        IM.ensure(self.store)
        with self.store._Tx(self.store) as db:
            for table in BUNDLE_ERA_TABLES:
                db.execute(f'DROP TABLE {table}')
            lookup = 'SELECT 1 FROM sqlite_master WHERE name=?'
            leftovers = [name for name in S._NAMES if db.execute(lookup, (name,)).fetchone()]
            self.assertFalse(leftovers)
            db.execute('UPDATE improvement_schema SET version=14 WHERE id=1')
        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), IM.SCHEMA_VERSION)
        pattern = self.store.path.name + '.pre-improvement-m6-bundles.bak'
        self.assertEqual(len(list(self.store.path.parent.glob(pattern))), 1)
        refuse_backup = AssertionError('no second backup')
        with patch.object(self.store, '_backup_before', side_effect=refuse_backup):
            IM.ensure(self.store)

    def test_http_apply_list_revert_and_member_revert_is_refused(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import improvement_activation_api as API

        deps = API.ActivationApiDeps(
            activations=lambda: self.activations,
            resolve_brain=lambda value: self.owner.brain_id,
            agents=lambda: self.service,
            bundles=lambda: self.bundles,
        )
        app = FastAPI()
        API.register(app, deps)
        client = TestClient(app)

        def post_bundle(draft, key):
            body = {
                'agent': 'ke-toan',
                'manifest': draft,
                'owner_confirmed': True,
                'event_key': key,
            }
            return client.post('/improvement-agent-bundles', json=body)

        def revert_at(path, generation, key):
            return client.post(path, json={'expected_generation': generation, 'event_key': key})

        created = post_bundle(self.manifest(), 'http-bundle-apply')
        self.assertEqual(created.status_code, 200, created.text)
        bundle = created.json()['bundle']
        pointers = {member['kind']: member['pointer_id'] for member in bundle['members']}

        skill_revert = revert_at(
            f'/improvement-activations/{pointers["skill"]}/revert', 1, 'http-member-revert'
        )
        self.assertEqual(
            (skill_revert.status_code, skill_revert.json()['reason']),
            (409, 'bundle_member_revert_with_bundle'),
        )
        overlay_revert = revert_at(
            f'/improvement-agent-overlays/{pointers["procedure"]}/revert', 1, 'http-member-revert-2'
        )
        self.assertEqual(overlay_revert.status_code, 409)

        listing = client.get('/improvement-agent-bundles?agent=ke-toan').json()
        self.assertEqual(listing['bundles'][0]['bundle_id'], bundle['bundle_id'])
        reverted = revert_at(
            f'/improvement-agent-bundles/{bundle["bundle_id"]}/revert',
            bundle['generation'],
            'http-bundle-revert',
        ).json()
        self.assertEqual(reverted['bundle']['state'], 'reverted')
        self.assertEqual(post_bundle({'members': []}, 'http-bundle-bad').status_code, 422)


if __name__ == '__main__':
    unittest.main()
