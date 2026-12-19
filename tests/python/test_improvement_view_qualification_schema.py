"""Frozen final metadata may not take over real tuning or legacy holdout reservations.

The view qualification suite borrows `definition` and `unrelated_claim` from the class below, so
both must work with nothing but the shared source fixture; their helpers live at module level.
"""

from _paths import ROOT, SERVER  # noqa: F401

import json
import sqlite3
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_cases import CaseStore
import test_improvement_view_sources as sources

LEGACY_PIN_KEYS = (
    'base_bundle_hash',
    'contract_hash',
    'engine_config_hash',
    'grant_hash',
    'scope_hash',
    'policy_version',
)
RAW_PIN_KEYS = ('experiment_id', 'case_set_hash', *LEGACY_PIN_KEYS)
UNRELATED_INPUT = b'Unrelated technical legacy qualification input.\n'
UNRELATED_EVENT = 'unrelated-view-qual-reserve'
LINKS_TABLE = 'improvement_view_qualification_links'


def first_value(store, sql, params=()):
    """Run one query on a fresh connection and return the first column of the first row."""
    with closing(store._conn()) as connection:
        return connection.execute(sql, params).fetchone()[0]


def insert_statement(table, row):
    columns = ','.join(row)
    marks = ','.join('?' * len(row))
    return f'INSERT INTO {table} ({columns}) VALUES ({marks})'


class ViewQualificationSchemaTests(sources.SourceFixture, unittest.IsolatedAsyncioTestCase):
    def definition(self):
        stored = first_value(
            self.assets.store,
            'SELECT definition_json FROM improvement_experiments WHERE id=? AND brain_id=?',
            (self.comparison['experiment_id'], self.owner.brain_id),
        )
        return json.loads(stored)

    def unrelated_claim(self):
        """Reserve a legacy qualification for a separate, technical case set of the same brain."""
        cases = CaseStore(self.assets)
        experiment = self.definition()
        source = json.loads(
            first_value(
                self.assets.store,
                'SELECT manifest_json FROM improvement_snapshots WHERE brain_id=? LIMIT 1',
                (self.owner.brain_id,),
            )
        )
        source.update(
            source_ref='technical:unrelated-legacy-holdout',
            source_version='unrelated-v1',
            grant_hash=experiment['grant_hash'],
        )
        snapshot = cases.put_snapshot(
            self.owner,
            source,
            UNRELATED_INPUT,
            UNRELATED_INPUT,
            event_key='unrelated-view-qual-snapshot',
        )
        holdout_case = dict(
            id='unrelated-qual',
            family_key='unrelated-qual-family',
            split='qualification',
            task='Technical legacy holdout check.',
            snapshot_ids=[snapshot['snapshot_id']],
            answer={'value': 'technical'},
            evaluator_refs=[],
        )
        case_set = cases.put_case_set(
            self.owner, [holdout_case], 171, event_key='unrelated-view-qual-cases'
        )
        pins = {key: experiment[key] for key in LEGACY_PIN_KEYS}
        pins.update(
            experiment_id='unrelated-legacy-qualification',
            candidate_bundle_hash=experiment['base_bundle_hash'],
            case_set_hash=case_set['manifest_hash'],
        )
        return cases.reserve_qualification(
            self.owner, case_set['case_set_id'], pins, event_key=UNRELATED_EVENT
        )

    def no_decryption(self, message):
        """Patch blob reads so that any decryption attempt fails the test with `message`."""
        return patch.object(self.assets.blobs, 'read', side_effect=AssertionError(message))

    async def test_tuning_view_cannot_link_a_real_legacy_reservation(self):
        metadata = self.freeze(self.views_service())
        claim = self.unrelated_claim()
        link = dict(
            comparison_id=self.comparison['id'],
            brain_id=self.owner.brain_id,
            experiment_id=self.comparison['experiment_id'],
            reservation_id=claim['reservation_id'],
            case_set_id=claim['case_set_id'],
            candidate_id=self.proposal['id'],
            selection_event_key=UNRELATED_EVENT,
            reservation_event_key=UNRELATED_EVENT,
            selection_hash=IM._hash(claim),
            binding_hash=metadata['binding_hash'],
            pins_hash=claim['pins_hash'],
            family_hash=IM._hash(['untrusted negative link fixture']),
            created_at=time.time(),
        )
        store = self.assets.store
        with store._Tx(store) as connection:
            with self.assertRaisesRegex(
                sqlite3.IntegrityError, 'view_qualification_scope_mismatch'
            ):
                connection.execute(insert_statement(LINKS_TABLE, link), tuple(link.values()))
            links = connection.execute(f'SELECT count(*) FROM {LINKS_TABLE}').fetchone()[0]
            self.assertEqual(links, 0)
            status = connection.execute(
                'SELECT status FROM improvement_qualification WHERE id=?',
                (claim['reservation_id'],),
            ).fetchone()[0]
            self.assertEqual(status, 'reserved')

    async def test_dropped_scope_trigger_stops_freezing_before_any_decryption(self):
        store = self.assets.store
        with store._Tx(store) as connection:
            connection.execute('DROP TRIGGER improvement_view_qualification_scope')
        with (
            self.no_decryption('Changed guard cannot decrypt'),
            self.assertRaisesRegex(IM.ConflictError, 'view_schema_changed'),
        ):
            self.freeze(self.views_service())

    async def test_old_schema_can_still_be_read_cold_but_not_used_for_current_work(self):
        views = self.views_service()
        self.freeze(views)
        comparison_id = self.comparison['id']
        earlier = views.read_existing(self.owner, comparison_id)
        store = self.assets.store
        with store._Tx(store) as connection:
            connection.execute(f'DROP TABLE {LINKS_TABLE}')
        with self.no_decryption('Prototype cannot decrypt'):
            self.assertEqual(views.read_existing(self.owner, comparison_id), earlier)
            with self.assertRaisesRegex(IM.ConflictError, 'view_schema_changed'):
                views.load_current(self.owner, comparison_id, 'baseline')

    async def test_the_nine_raw_pins_alone_cannot_reserve_the_holdout(self):
        self.freeze(self.views_service())
        experiment = self.definition()
        pins = {key: experiment[key] for key in RAW_PIN_KEYS}
        pins['candidate_bundle_hash'] = self.comparison['arm_hash']
        counts_before = self.counts()
        with (
            self.no_decryption('Raw holdout claim cannot decrypt'),
            self.assertRaisesRegex(PermissionError, 'experiment_qualification_lineage_required'),
        ):
            CaseStore(self.assets).reserve_qualification(
                self.owner, experiment['case_set_id'], pins, event_key='deny-raw-view-qualification'
            )
        self.assertEqual(self.counts(), counts_before)


if __name__ == '__main__':
    unittest.main()
