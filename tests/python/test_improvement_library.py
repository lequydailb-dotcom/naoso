"""M8: ranking needs, capped refinement, filtered export and import (spec 8.1, 15.3, 16.5, 23)."""

from _paths import ROOT, SERVER  # noqa: F401

import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_library as L
import improvement_store as IM
import test_improvement_activation as activation_base
import test_improvement_agent_procedures as procedure_base

NOW = 1_800_000_000.0
DAY = 86400
PROCEDURE = 'Kiem nguon truoc, doi chieu ky truoc, ghi ro phan thieu.'
EXPORT_VERSION = '0.328.0'


def signal(family, source, **extra):
    return {'family': family, 'source': source, **extra}


def families(ranked):
    return [need['family'] for need in ranked]


def decide(history, *, new_evidence=False, owner_assigned=False, holdout_consumed=False):
    return L.refinement_decision(
        history,
        new_evidence=new_evidence,
        owner_assigned=owner_assigned,
        holdout_consumed=holdout_consumed,
    )


def rehashed(package, **changes):
    """Rebuild a package with `changes` and a hash that matches the new body."""
    body = {**package, **changes}
    body.pop('package_hash')
    return {**body, 'package_hash': L.IM._hash(body)}


class RankTests(unittest.TestCase):
    def test_without_an_accepted_source_there_is_no_work(self):
        self.assertEqual(L.rank_needs([], now=NOW), [])
        not_accepted = [
            signal('f', 'reaction', severity='critical', independent_tasks=9, last_at=NOW),
            signal('g', 'usage', last_at=NOW),
            signal('h', 'repeated_failure', independent_tasks=1, last_at=NOW),
            signal('../x', 'owner_request', last_at=NOW),
        ]
        self.assertEqual(L.rank_needs(not_accepted, now=NOW), [])
        # Malformed signals (a bad count, a non-finite time) drop out; the rest still rank.
        mixed = [
            signal('bad', 'owner_request', independent_tasks='x'),
            signal('inf', 'owner_request', last_at=float('inf')),
            signal('nan', 'review_trace', last_at=float('nan')),
            signal('ok', 'review_trace', last_at=NOW),
        ]
        self.assertEqual(families(L.rank_needs(mixed, now=NOW)), ['ok'])

    def test_an_owner_request_leads_then_severity_task_count_and_recency(self):
        failing = dict(severity='high', independent_tasks=3)
        signals = [
            signal('old', 'repeated_failure', **failing, last_at=NOW - 60 * DAY),
            signal('new', 'repeated_failure', **failing, last_at=NOW),
            signal('asked', 'owner_request', severity='normal', last_at=NOW - 90 * DAY),
            signal('new', 'review_trace', severity='normal', last_at=NOW),
        ]
        ranked = L.rank_needs(signals, now=NOW)
        self.assertEqual(families(ranked), ['asked', 'new', 'old'])
        self.assertEqual(ranked[1]['sources'], ['repeated_failure', 'review_trace'])
        with self.assertRaises(ValueError):
            L.rank_needs('all', now=NOW)


class RefinementTests(unittest.TestCase):
    def test_two_steps_are_free_then_new_evidence_or_the_owner_is_needed(self):
        self.assertTrue(decide([])['allowed'])
        two_changes = [{'changed': True}, {'changed': True}]
        self.assertEqual(decide(two_changes)['reason'], 'refinement_limit')
        self.assertTrue(decide(two_changes, new_evidence=True)['allowed'])
        self.assertTrue(decide(two_changes, owner_assigned=True)['allowed'])

    def test_no_progress_or_a_used_holdout_stops_even_the_owner(self):
        stalled = [{'changed': False}] * 3
        owner_with_evidence = dict(new_evidence=True, owner_assigned=True)
        self.assertEqual(decide(stalled, **owner_with_evidence)['reason'], 'no_progress')
        spent = decide([], **owner_with_evidence, holdout_consumed=True)
        self.assertEqual(spent['reason'], 'holdout_consumed')


class ExportImportTests(unittest.TestCase):
    def package(self, **overrides):
        parts = dict(
            procedures=[{'agent_slug': 'ke-toan', 'text': PROCEDURE}],
            dependencies={'skill:report': 'rev-1'},
            reports=[
                {
                    'family': 'doi-soat',
                    'verdict': 'win',
                    'cases': 12,
                    'evidence_level': 'manual_trial',
                }
            ],
        )
        parts.update(overrides)
        return L.export_package(**parts)

    def test_export_blocks_secrets_and_private_details(self):
        self.assertEqual(len(self.package()['package_hash']), 64)
        leaking_texts = (
            (PROCEDURE + ' Key sk-ant-api03-' + 'A' * 40, 'secret'),
            (PROCEDURE + ' Goi 0912345678 khi thieu.', 'private'),
            (PROCEDURE + ' Gui ve a.b@shop.vn.', 'private'),
            (PROCEDURE + ' Khoa ' + 'a1' * 16, 'private'),
        )
        for text, reason in leaking_texts:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                self.package(procedures=[{'agent_slug': 'ke-toan', 'text': text}])
        disallowed_shapes = (
            dict(procedures=[{'agent_slug': 'a', 'text': PROCEDURE, 'owner_rules': 'x'}]),
            dict(reports=[{'family': 'f', 'messages': ['hi']}]),
            dict(dependencies={'customer_phone': '1'}),
            dict(procedures=[{'agent_slug': 'a', 'text': PROCEDURE + '\nNAOTA_RULE: x'}]),
        )
        for shape in disallowed_shapes:
            with self.subTest(bad=list(shape)), self.assertRaises(ValueError):
                self.package(**shape)

    def test_import_gives_back_untested_candidates_and_nothing_more(self):
        exported = self.package()
        untested = {
            'kind': 'procedure',
            'agent_slug': 'ke-toan',
            'text': PROCEDURE,
            'evidence': 'untested',
        }
        self.assertEqual(L.import_package(exported), [untested])
        inflated = dict(exported, reports=[{'family': 'doi-soat', 'verdict': 'win', 'cases': 999}])
        with self.assertRaisesRegex(ValueError, 'hash_mismatch'):
            L.import_package(inflated)
        with self.assertRaises(ValueError):
            L.import_package({'format': 'other'})
        three = L.export_package([{'agent_slug': 'ke-toan', 'text': PROCEDURE}] * 3, {}, [])
        with self.assertRaisesRegex(ValueError, 'too_large'):
            L.import_package(rehashed(three, procedures=three['procedures'] * 7))
        escaping = [{'agent_slug': '../x', 'text': PROCEDURE}]
        with self.assertRaisesRegex(ValueError, 'invalid_import_procedure'):
            L.import_package(rehashed(three, procedures=escaping))


class LibraryStoreTests(procedure_base.AgentProcedureBase):
    def setUp(self):
        super().setUp()
        import improvement_bundle as B
        import improvement_routing as R

        self.routing = R.Routing(self.assets)
        self.bundles = B.Bundles(self.assets, activations=self.activations, procedures=self.service)
        self.governance = L.Governance(
            self.assets,
            activations=self.activations,
            procedures=self.service,
            routing=self.routing,
            bundles=self.bundles,
        )

    # --- helpers -----------------------------------------------------------------

    def bundle_members(self):
        skill_member = {
            'key': 'skill',
            'kind': 'skill',
            'candidate_id': self.candidate['candidate_id'],
        }
        procedure_member = {
            'key': 'procedure',
            'kind': 'procedure',
            'procedure_id': self.stage()['procedure_id'],
            'surfaces': ['dm'],
        }
        return [skill_member, procedure_member]

    def live_kinds(self, items):
        return sorted(item['kind'] for item in items)

    def canonical_for_ke_toan(self):
        return activation_base.ActivationBase.seen(self, 'ke-toan')

    def export(self, principal, ids):
        return L.export_procedures(self.assets, principal, ids, version=EXPORT_VERSION)

    # --- cases -------------------------------------------------------------------

    def test_the_refinement_ledger_holds_its_limits(self):
        ledger = L.Refinements(self.assets)

        def record(cycle, event_key, family='doi-soat', **flags):
            return ledger.record(self.owner, family, cycle, event_key=event_key, **flags)

        record('c1', 'refine-1', changed=True)
        record('c1', 'refine-2', changed=True)
        with self.assertRaisesRegex(PermissionError, 'refinement_limit'):
            # A made-up reference does not count as evidence, so the limit still applies.
            record('c1', 'refine-3', changed=False, evidence_ref='anything-0')
        # The refused step left nothing behind.
        self.assertEqual(len(ledger.steps(self.owner, 'doi-soat', 'c1')), 2)
        record('c1', 'refine-3b', changed=False, owner_assigned=True)
        with self.assertRaises(ValueError):
            record('c1', 'refine-typed', changed=False, holdout_consumed='no')
        # A new cycle starts with an empty history.
        self.assertEqual(ledger.steps(self.owner, 'doi-soat', 'c2'), [])
        with self.assertRaisesRegex(PermissionError, 'holdout_consumed'):
            record('c1', 'refine-holdout', family='khac', changed=True, holdout_consumed=True)

    def test_export_reads_texts_from_the_store_and_imports_stay_untested(self):
        staged = self.stage()
        exported = self.export(self.owner, [staged['procedure_id']])
        expected_procedures = [{'agent_slug': 'ke-toan', 'text': procedure_base.PROCEDURE}]
        self.assertEqual(exported['procedures'], expected_procedures)
        self.assertEqual(exported['reports'], [])
        with self.assertRaisesRegex(PermissionError, 'unavailable'):
            self.export(self.owner, ['iap_' + 'f' * 32])
        imports = L.Imports(self.assets)
        items = imports.stage(self.owner, exported, event_key='import-1')
        self.assertEqual(items[0]['evidence'], 'untested')
        self.assertEqual(imports.stage(self.owner, exported, event_key='import-1'), items)
        self.assertEqual(imports.list(self.owner)[0]['text'], procedure_base.PROCEDURE)
        # Importing switches nothing on.
        self.assertEqual(self.service.overlays(self.owner), [])

    def test_pausing_every_improvement_returns_all_to_canonical(self):
        bundle = self.bundles.apply(
            self.owner,
            'ke-toan',
            {'members': self.bundle_members()},
            owner_confirmed=True,
            event_key='bundle-for-pause',
        )
        sales = self.stage(
            procedure_base.PROCEDURE + ' Them.', agent='ban-hang', key='stage-ban-hang'
        )
        self.service.apply(
            self.owner,
            sales['procedure_id'],
            ['team'],
            owner_confirmed=True,
            event_key='apply-ban-hang',
        )
        # Bundle members show under their bundle and are not counted a second time.
        self.assertEqual(self.live_kinds(self.governance.live(self.owner)), ['bundle', 'procedure'])
        paused = self.governance.suspend_all(self.owner, event_key='pause-all-1' + 'x' * 140)
        self.assertEqual(paused['remaining'], [])
        self.assertEqual(self.live_kinds(paused['suspended']), ['bundle', 'procedure'])
        with closing(sqlite3.connect(self.store.path)) as conn:
            overlay_states = conn.execute(
                'SELECT state,reason FROM improvement_agent_overlays'
            ).fetchall()
            activation_states = conn.execute(
                'SELECT state,reason FROM improvement_activations'
            ).fetchall()
        # Every row records a pause, not an owner revert.
        self.assertEqual(
            set(overlay_states) | set(activation_states), {('suspended', 'owner_pause')}
        )
        self.assertEqual(self.canonical_for_ke_toan(), self.canonical)
        self.assertEqual(self.seen('team', agent='ban-hang'), '')
        second = self.governance.suspend_all(self.owner, event_key='pause-all-2')
        self.assertEqual(second['suspended'], [])
        self.assertEqual(self.bundles.list(self.owner)[0]['bundle_id'], bundle['bundle_id'])

    def test_a_pause_mid_apply_fails_the_bundle_and_rolls_it_back(self):
        import improvement_bundle as B

        real_apply_member = B.Bundles._apply_member
        pause_results = []

        def pause_after_skill(bundles, principal, bundle_id, agent_slug, clean, member_key):
            real_apply_member(bundles, principal, bundle_id, agent_slug, clean, member_key)
            if member_key == 'skill':
                paused = self.governance.suspend_all(self.owner, event_key='pause-midway')
                pause_results.append(paused)

        plan = {'members': self.bundle_members(), 'depends_on': {'procedure': ['skill']}}
        with (
            patch.object(B.Bundles, '_apply_member', pause_after_skill),
            self.assertRaisesRegex(IM.ConflictError, 'interrupted'),
        ):
            self.bundles.apply(
                self.owner, 'ke-toan', plan, owner_confirmed=True, event_key='bundle-midway'
            )
        self.assertEqual(pause_results[0]['remaining'], [])
        self.assertEqual(self.bundles.list(self.owner)[0]['state'], 'failed')
        self.assertEqual(self.governance.live(self.owner), [])
        self.assertEqual(self.canonical_for_ke_toan(), self.canonical)

    def test_a_pause_revokes_automatic_scope_grants(self):
        class FakeCanaries:
            last_event_key = None

            def __init__(self):
                self.grant_rows = [{'grant_id': 'ias_1', 'status': 'active', 'generation': 1}]

            def grants(self, principal):
                return self.grant_rows

            def revoke_grant(self, principal, grant_id, *, expected_generation, event_key):
                self.grant_rows = [dict(self.grant_rows[0], status='revoked')]
                self.last_event_key = event_key

        stub = FakeCanaries()
        self.governance.canaries = stub
        paused = self.governance.suspend_all(self.owner, event_key='pause-grants')
        self.assertEqual(paused['revoked_grants'], ['ias_1'])
        self.assertEqual(self.governance.grants(self.owner), [])
        self.assertLessEqual(len(stub.last_event_key), 160)

    def test_moving_from_schema_sixteen_to_seventeen_adds_the_tables_once(self):
        import improvement_library_schema as S

        IM.ensure(self.store)
        with self.store._Tx(self.store) as conn:
            for table in ('improvement_imports', 'improvement_refinements'):
                conn.execute(f'DROP TABLE {table}')
            lookup = 'SELECT 1 FROM sqlite_master WHERE name=?'
            self.assertFalse(any(conn.execute(lookup, (name,)).fetchone() for name in S._NAMES))
            conn.execute('UPDATE improvement_schema SET version=16 WHERE id=1')
        IM.ensure(self.store)
        self.assertEqual(IM._schema_version(self.store), 17)
        db_path = self.store.path
        backups = list(db_path.parent.glob(db_path.name + '.pre-improvement-m8-library.bak'))
        self.assertEqual(len(backups), 1)
        no_second = AssertionError('no second backup')
        with patch.object(self.store, '_backup_before', side_effect=no_second):
            IM.ensure(self.store)
        L.Refinements(self.assets).record(
            self.owner, 'f', 'c1', changed=True, event_key='refine-immutable'
        )
        with closing(sqlite3.connect(db_path)) as conn:
            for statement in (
                'DELETE FROM improvement_refinements',
                'UPDATE improvement_refinements SET changed=0',
            ):
                with self.subTest(statement=statement), self.assertRaises(sqlite3.DatabaseError):
                    conn.execute(statement)

    def test_http_routes_cover_governance_export_and_import(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        import improvement_activation_api as API

        imports = L.Imports(self.assets)
        deps = API.ActivationApiDeps(
            activations=lambda: self.activations,
            resolve_brain=lambda value: self.owner.brain_id,
            governance=lambda: self.governance,
            imports=lambda: imports,
            export=self.export,
        )
        api = FastAPI()
        API.register(api, deps)
        client = TestClient(api)
        staged = self.stage()
        self.service.apply(
            self.owner, staged['procedure_id'], ['dm'], owner_confirmed=True, event_key='apply-http'
        )
        self.assertEqual(len(client.get('/improvement-governance').json()['live']), 1)
        export_body = {'procedure_ids': [staged['procedure_id']], 'event_key': 'http-export'}
        package = client.post('/improvement-export', json=export_body).json()['package']
        imported = client.post(
            '/improvement-imports', json={'package': package, 'event_key': 'http-import'}
        ).json()
        self.assertEqual(imported['items'][0]['evidence'], 'untested')
        paused = client.post(
            '/improvement-governance/suspend-all', json={'event_key': 'http-pause-all'}
        ).json()
        self.assertEqual(paused['remaining'], [])
        self.assertEqual(client.get('/improvement-governance').json()['live'], [])
        emptied = dict(package, procedures=[])
        refused = client.post(
            '/improvement-imports', json={'package': emptied, 'event_key': 'http-import-bad'}
        )
        self.assertEqual(refused.status_code, 422)


if __name__ == '__main__':
    unittest.main()
