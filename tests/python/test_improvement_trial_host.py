"""Host-owned trial context and source grants, stored encrypted, with no engine involved.

The host callbacks (context capture, target observer, fixture observer) are fakes
driven by this test, but the records they produce go through the real stores.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import importlib.util
import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor

import test_improvement_trials as fixtures
import improvement_store as IM

if importlib.util.find_spec('improvement_trial_host'):
    import improvement_trial_host as HOST
else:
    HOST = None

EXPERIMENT = 'experiment-host'
OWNER_TEXT = 'Complete synthetic owner context\r\n'
CAPTURED_AT = '2026-10-22T10:00:00+07:00'
# Fields of a fixture inventory entry that a case snapshot manifest repeats.
SNAPSHOT_FIELDS = (
    'source_ref',
    'source_version',
    'timezone',
    'data_period',
    'cutoff',
    'schema',
    'redaction',
    'sufficient_source',
)
REQUEST_PIN_FIELDS = (
    'experiment_id',
    'scope_hash',
    'grant_hash',
    'engine_config_hash',
    'policy_version',
)
GUARD_FIELDS = (
    'baseline_context_hash',
    'scope_hash',
    'grant_hash',
    'engine_config_hash',
    'target_generations',
)
SPLITS = ('tuning', 'qualification', 'regression')
BUMP_TARGET_GENERATION = 'UPDATE improvement_targets SET generation=generation+1 WHERE id=?'


def _digest(text):
    return fixtures.fixtures.digest(text)


def _inventory_entry(ref, raw):
    return {
        'source_ref': ref,
        'source_version': 'v1',
        'identity': _digest(ref),
        'source_hash': _digest(raw.decode()),
        'fixture_hash': _digest(raw.decode()),
        'timezone': 'Asia/Ho_Chi_Minh',
        'data_period': '2026-09',
        'cutoff': '2026-09-30T23:59:59+07:00',
        'schema': 'text/plain',
        'redaction': 'none',
        'sufficient_source': True,
        'permission_id': 'owner-explicit-synthetic-source',
        'permission_version': 1,
        'freshness_policy': 'snapshot_version',
    }


def _snapshot_manifest(entry, grant_hash, **overrides):
    manifest = {field: entry[field] for field in SNAPSHOT_FIELDS}
    manifest.update(version=1, grant_hash=grant_hash, captured_at=CAPTURED_AT, freshness='current')
    manifest.update(overrides)
    return manifest


def _typed_source(kind, ref, locator, role, identity, source_hash, projection):
    return {
        'kind': kind,
        'ref': ref,
        'locator': locator,
        'role': role,
        'required': True,
        'present': True,
        'identity': identity,
        'hash': source_hash,
        'projection': projection,
        'projection_hash': IM._hash(projection),
    }


def _recapture(capture, content):
    """Rebuild a typed capture after its sources were edited in place."""
    from improvement_trial_semantics import capture_semantics

    return capture_semantics(
        surface=capture['surface'],
        sources=capture['sources'],
        content=content,
        complete_plan=True,
    )


class HostContextTests(unittest.TestCase):
    # Other test files build on setUp, f, capture, create, request, host,
    # target_ids and fixture_content, so those names stay as they are.
    def setUp(self):
        self.assertIsNotNone(HOST, 'Host-owned context/grant bindings are not implemented')
        self.f = fixtures.TrialStoreTests()
        self.f.setUp()
        self.target_ids = [target['id'] for target in self.f.assets.targets(self.f.owner)]
        self.capture = self._plain_capture()
        self.engine = copy.deepcopy(self.f.request['engine_config'])
        self.fixture_content = {}
        for number in (1, 2, 3):
            self.fixture_content[f'host-source:{number}'] = (
                f'Authorized host fixture {number}'.encode()
            )
        self.fixture_inventory = [
            _inventory_entry(ref, raw) for ref, raw in self.fixture_content.items()
        ]
        self.case_sets = {}
        self.observe_count = 0
        self.host = HOST.HostContextStore(
            self.f.assets,
            context_capture=self._fake_capture,
            selected_engine=lambda: copy.deepcopy(self.engine),
            target_observer=self._observe_targets,
            fixture_observer=lambda principal, refs, **_: copy.deepcopy(self.fixture_inventory),
        )

    def _plain_capture(self):
        owner_source = {
            'ref': 'owner',
            'root': str(self.f.root),
            'relative': 'owner.md',
            'required': True,
            'present': True,
            'identity': _digest('source-incarnation'),
            'hash': _digest(OWNER_TEXT),
        }
        return {
            'version': 1,
            'surface': {'kind': 'synthetic', 'session_id': ''},
            'plan_hash': _digest('host-complete-plan'),
            'sources': [owner_source],
            'baseline_context': {
                'content': OWNER_TEXT,
                'hash': _digest(OWNER_TEXT),
                'coverage': 'complete',
            },
        }

    def _fake_capture(self, principal, surface, targets):
        self.assertEqual(principal, self.f.owner)
        self.assertEqual(surface, self.capture['surface'])
        self.assertEqual([target['id'] for target in targets], self.target_ids)
        return copy.deepcopy(self.capture)

    def _observe_targets(self, principal, identifiers):
        self.observe_count += 1
        query = 'SELECT * FROM improvement_targets WHERE brain_id=? ORDER BY id'
        with self.f.rs._conn() as connection:
            rows = connection.execute(query, (principal.brain_id,)).fetchall()
        return [
            {field: row[field] for field in HOST.TARGET_FIELDS}
            for row in rows
            if row['id'] in identifiers
        ]

    def create(self, key='create-host-context', **changes):
        return self.host.create(
            self.f.owner,
            EXPERIMENT,
            self.capture['surface'],
            self.target_ids,
            source_refs=list(self.fixture_content),
            event_key=key,
            **changes,
        )

    def _case_set_for(self, grant_hash):
        """Store (once per grant) a three-case set whose snapshots carry that grant."""
        if grant_hash in self.case_sets:
            return self.case_sets[grant_hash]
        cases = []
        for number, entry in enumerate(self.fixture_inventory, 1):
            raw = self.fixture_content[entry['source_ref']]
            snapshot = self.f.cases.put_snapshot(
                self.f.owner,
                _snapshot_manifest(entry, grant_hash),
                raw,
                raw,
                event_key=f'host-snapshot-{number}',
            )
            cases.append(
                {
                    'id': f'host-case-{number}',
                    'family_key': f'host-family-{number}',
                    'split': SPLITS[number - 1],
                    'task': 'Report authorized fixture',
                    'snapshot_ids': [snapshot['snapshot_id']],
                    'answer': {'expected': 'private-host-answer'},
                    'evaluator_refs': [],
                }
            )
        stored = self.f.cases.put_case_set(self.f.owner, cases, 47, event_key='host-bound-case-set')
        self.case_sets[grant_hash] = stored
        return stored

    def request(self, metadata):
        """A trial request pinned to the context record `metadata` describes."""
        case_set = self._case_set_for(metadata['grant_hash'])
        trial_request = copy.deepcopy(self.f.request)
        trial_request['case_set_id'] = case_set['case_set_id']
        trial_request['case_id'] = 'host-case-1'
        pins = trial_request['pins']
        pins['case_set_hash'] = case_set['manifest_hash']
        for field in REQUEST_PIN_FIELDS:
            pins[field] = metadata[field]
        trial_request['baseline_context_hash'] = metadata['baseline_context_hash']
        trial_request['target_generations'] = metadata['target_generations']
        trial_request['engine_config'] = copy.deepcopy(self.engine)
        return trial_request

    def _count(self, table):
        with self.f.rs._conn() as connection:
            return connection.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]

    def _bump_first_target_generation(self):
        with self.f.rs._conn() as connection:
            connection.execute(BUMP_TARGET_GENERATION, (self.target_ids[0],))

    def _wrap_capture(self, after):
        """Replace the host's capture with one that calls `after(result)` before returning."""
        real_capture = self.host.context_capture

        def wrapped(*args):
            result = real_capture(*args)
            after(result)
            return result

        self.host.context_capture = wrapped

    def test_context_is_sealed_immutable_owner_only_and_replay_skips_capture(self):
        record = self.create()
        observed_before = self.observe_count
        self.assertEqual(self.create(), record)
        self.assertEqual(self.observe_count, observed_before)
        trial_request = self.request(record)
        self.assertEqual(
            self.host.context_loader(self.f.owner, trial_request), self.capture['baseline_context']
        )
        self.assertNotIn('Complete synthetic', json.dumps(record))
        with self.f.rs._conn() as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute('DELETE FROM improvement_trial_contexts')
        self.assertEqual(self._count('agent_calls'), 0)
        with self.assertRaises(PermissionError):
            self.host.get(self.f.other, EXPERIMENT)

    def test_live_guard_pins_context_grant_scope_engine_and_generations(self):
        record = self.create()
        trial_request = self.request(record)
        expected_guard = {field: record[field] for field in GUARD_FIELDS}
        self.assertEqual(self.host.live_guard(self.f.owner, trial_request), expected_guard)
        drifted_requests = (
            {'baseline_context_hash': 'f' * 64},
            {'target_generations': {self.target_ids[0]: 999}},
            {'pins': {**trial_request['pins'], 'grant_hash': 'f' * 64}},
        )
        for change in drifted_requests:
            with self.subTest(change=change), self.assertRaises(IM.ConflictError):
                self.host.live_guard(self.f.owner, {**trial_request, **change})
        self.engine['reasoning'] = 'high'
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, trial_request)

    def test_replaced_source_fails_the_guard_but_frozen_context_is_unchanged(self):
        trial_request = self.request(self.create())
        frozen = self.host.context_loader(self.f.owner, trial_request)
        self.capture['sources'][0]['identity'] = 'f' * 64
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, trial_request)
        self.assertEqual(self.host.context_loader(self.f.owner, trial_request), frozen)

    def test_revoke_is_compare_and_set_idempotent_and_survives_a_replayed_create(self):
        record = self.create()
        revoke_args = {'expected_generation': 1, 'event_key': 'revoke-host-source-grant'}
        revoked = self.host.revoke(self.f.owner, EXPERIMENT, **revoke_args)
        self.assertEqual(revoked['grant_status'], 'revoked')
        self.assertEqual(self.host.revoke(self.f.owner, EXPERIMENT, **revoke_args), revoked)
        self.create()
        self.assertEqual(self.host.get(self.f.owner, EXPERIMENT)['grant_status'], 'revoked')
        with self.assertRaises(PermissionError):
            self.host.context_loader(self.f.owner, self.request(record))
        with self.assertRaises(PermissionError):
            self.host.live_guard(self.f.owner, self.request(record))

    def test_partial_or_secret_bearing_context_never_gets_a_record(self):
        baseline = self.capture['baseline_context']
        baseline['coverage'] = 'unknown'
        with self.assertRaises((ValueError, PermissionError)):
            self.create()
        secret_text = 'api_key=sk-' + 'a' * 40
        baseline.update(content=secret_text, coverage='complete', hash=_digest(secret_text))
        with self.assertRaises(ValueError):
            self.create()
        self.assertEqual(self._count('improvement_trial_contexts'), 0)

    def test_source_changing_between_two_captures_commits_nothing(self):
        capture_calls = []

        def change_on_second_call(observed):
            capture_calls.append(1)
            if len(capture_calls) > 1:
                observed['sources'][0]['identity'] = 'f' * 64

        self._wrap_capture(change_on_second_call)
        with self.assertRaises(IM.ConflictError):
            self.create()
        self.assertEqual(self._count('improvement_trial_contexts'), 0)

    def test_target_generation_or_policy_change_stops_an_existing_context(self):
        trial_request = self.request(self.create())
        self._bump_first_target_generation()
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, trial_request)
        self.f.assets.set_policy(
            self.f.owner, 'off', expected_version=0, event_key='host-policy-off'
        )
        with self.assertRaises(PermissionError):
            self.host.context_loader(self.f.owner, trial_request)
        self.assertEqual(self.host.get(self.f.owner, EXPERIMENT)['experiment_id'], EXPERIMENT)

    def test_parallel_creates_share_one_record_and_revocation_sticks(self):
        event_keys = ('create-context-parallel-a', 'create-context-parallel-b')
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(self.create, event_keys)
        self.assertEqual(first, second)
        self.assertEqual(self._count('improvement_trial_contexts'), 1)
        self.host.revoke(
            self.f.owner,
            EXPERIMENT,
            expected_generation=1,
            event_key='revoke-logical-context',
        )
        self.assertEqual(self.create('new-event-same-context')['grant_status'], 'revoked')

    def test_target_edited_while_context_is_read_is_caught_by_the_guard(self):
        record = self.create()
        real_observer = self.host.target_observer
        context_read = []

        def target_changed_after_read(*args):
            targets = real_observer(*args)
            if context_read:
                targets[0]['source_hash'] = 'f' * 64
            return targets

        self._wrap_capture(lambda _: context_read.append(1))
        self.host.target_observer = target_changed_after_read
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, self.request(record))

    def test_target_row_bumped_during_source_read_is_caught_by_the_guard(self):
        record = self.create()
        self._wrap_capture(lambda _: self._bump_first_target_generation())
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, self.request(record))

    def test_real_file_capture_notices_a_new_optional_file_and_an_owner_edit(self):
        from improvement_trial_context import ContextSource, capture_context

        brain = self.f.root
        owner_file = brain / 'owner.md'
        profile_file = brain / 'profile.md'
        owner_file.write_bytes(b'Full owner rules\r\n')
        context_sources = [
            ContextSource('owner', brain, 'owner.md'),
            ContextSource('optional-profile', brain, 'profile.md', required=False),
        ]

        def capture_from_disk(principal, surface, targets):
            return capture_context(
                context_sources,
                surface=surface,
                complete_plan=True,
                excluded_refs=[target['canonical_ref'] for target in targets],
            )

        self.host.context_capture = capture_from_disk
        trial_request = self.request(self.create())
        self.host.live_guard(self.f.owner, trial_request)
        frozen = self.host.context_loader(self.f.owner, trial_request)
        self.assertIn('Full owner rules\r\n', frozen['content'])
        profile_file.write_bytes(b'New profile')
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, trial_request)
        profile_file.unlink()
        owner_file.write_bytes(b'Updated owner rules\r\n')
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, trial_request)
        self.assertEqual(self.host.context_loader(self.f.owner, trial_request), frozen)

    def test_large_context_is_chunked_and_a_lost_chunk_fails_closed(self):
        big_text = 'Full owner rules' + '\n' * 600_000
        self.capture['baseline_context'].update(content=big_text, hash=_digest(big_text))
        self.capture['sources'][0]['hash'] = _digest(big_text)
        record = self.create()
        with self.f.rs._conn() as connection:
            stored = connection.execute(
                'SELECT blob_hashes_json FROM improvement_trial_contexts'
            ).fetchone()[0]
        chunk_hashes = json.loads(stored)
        self.assertGreater(len(chunk_hashes), 1)
        loaded = self.host.context_loader(self.f.owner, self.request(record))
        self.assertEqual(loaded['content'], big_text)
        self.f.assets.blobs._path(self.f.owner.brain_id, chunk_hashes[-1]).unlink()
        with self.assertRaises(IM.AssetUnavailable):
            self.host.context_loader(self.f.owner, self.request(record))

    def test_failed_revoke_event_leaves_the_grant_active(self):
        self.create()
        with self.f.rs._conn() as connection:
            connection.execute(
                'CREATE TRIGGER revoke_event_failure BEFORE INSERT ON improvement_events '
                "WHEN NEW.operation='trial_context_revoke' BEGIN SELECT RAISE(ABORT,'injected'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.host.revoke(
                self.f.owner,
                EXPERIMENT,
                expected_generation=1,
                event_key='revoke-host-event-failure',
            )
        self.assertEqual(self.host.get(self.f.owner, EXPERIMENT)['grant_status'], 'active')

    def test_a_new_surface_cannot_redefine_an_existing_context(self):
        self.create()
        self.capture['surface']['session_id'] = 'another-session'
        with self.assertRaises(IM.ConflictError):
            self.create('new-context-surface')

    def test_retired_target_gets_no_new_grant(self):
        first_target = self.f.assets.targets(self.f.owner)[0]
        self.f.assets.retire(
            self.f.owner,
            first_target['id'],
            expected_generation=first_target['generation'],
            event_key='retire-before-context',
        )
        with self.assertRaises((PermissionError, IM.ConflictError)):
            self.create()

    def test_known_grant_hash_does_not_cover_a_snapshot_outside_the_inventory(self):
        record = self.create()
        trial_request = self.request(record)
        outsider_bytes = b'Not in the authorized inventory'
        forged_snapshot = self.f.cases.put_snapshot(
            self.f.owner,
            _snapshot_manifest(
                self.fixture_inventory[0], record['grant_hash'], source_ref='unlisted-host-source'
            ),
            outsider_bytes,
            outsider_bytes,
            event_key='forged-known-grant-snapshot',
        )
        with self.f.rs._conn() as connection:
            stored_cases = connection.execute(
                'SELECT case_json FROM improvement_cases WHERE case_set_id=? ORDER BY id',
                (trial_request['case_set_id'],),
            ).fetchall()
        copied_fields = ('id', 'family_key', 'split', 'task', 'snapshot_ids', 'evaluator_refs')
        forged_cases = []
        for (case_json,) in stored_cases:
            case = json.loads(case_json)
            forged = {field: case[field] for field in copied_fields}
            forged['answer'] = {'expected': 'private-host-answer'}
            if case['id'] == trial_request['case_id']:
                forged['snapshot_ids'] = [forged_snapshot['snapshot_id']]
            forged_cases.append(forged)
        forged_set = self.f.cases.put_case_set(
            self.f.owner, forged_cases, 47, event_key='forged-known-grant-case-set'
        )
        trial_request['case_set_id'] = forged_set['case_set_id']
        trial_request['pins']['case_set_hash'] = forged_set['manifest_hash']
        with self.assertRaisesRegex(PermissionError, 'trial_source_not_granted'):
            self.host.live_guard(self.f.owner, trial_request)

    def test_newer_fixture_permission_blocks_use_and_records_no_exposure(self):
        trial_request = self.request(self.create())
        self.fixture_inventory[0]['permission_version'] += 1
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, trial_request)
        self.assertEqual(self._count('improvement_case_exposures'), 0)
        self.assertEqual(self._count('improvement_qualification'), 0)

    def test_malformed_source_ref_is_refused_before_anything_is_observed(self):
        with self.assertRaises(ValueError):
            self.host.create(
                self.f.owner,
                'bad-source-ref',
                self.capture['surface'],
                self.target_ids,
                source_refs=[{}],
                event_key='invalid-fixture-reference',
            )
        self.assertEqual(self.observe_count, 0)

    def test_fixture_bytes_may_not_also_be_the_shared_context(self):
        context_hash = self.capture['sources'][0]['hash']
        self.fixture_inventory[0]['source_hash'] = context_hash
        self.fixture_inventory[0]['fixture_hash'] = context_hash
        with self.assertRaises(ValueError):
            self.create()

    def _typed_capture(self, *, discovery_target=False):
        """The plain capture re-expressed as typed sources, plus a SQL authority source."""
        from improvement_trial_semantics import capture_semantics

        plain = self.capture['sources'][0]
        text = self.capture['baseline_context']['content']
        file_locator = {'root': plain['root'], 'relative': plain['relative']}
        typed = [
            _typed_source(
                'file',
                plain['ref'],
                file_locator,
                'protected',
                plain['identity'],
                plain['hash'],
                text,
            )
        ]
        if discovery_target:
            target = self._observe_targets(self.f.owner, self.target_ids)[0]
            typed.append(
                _typed_source(
                    'file',
                    'target-discovery',
                    {'root': str(self.f.root), 'relative': target['canonical_ref']},
                    'discovery',
                    IM._hash(target['identity']),
                    target['source_hash'],
                    {'name': 'Pinned target discovery metadata'},
                )
            )
        membership = {
            'files': [],
            'project_instructions': 'Private semantic input already rendered separately',
        }
        typed.append(
            _typed_source(
                'sql',
                'session-membership',
                {'database': str(self.f.root / 'sessions.sqlite3'), 'scope': 'synthetic'},
                'authority',
                IM._hash('synthetic-database-incarnation'),
                IM._hash(membership),
                membership,
            )
        )
        return capture_semantics(
            surface=self.capture['surface'], sources=typed, content=text, complete_plan=True
        )

    def test_typed_sources_stay_private_and_a_sql_change_fails_the_guard(self):
        self.capture = self._typed_capture()
        record = self.create()
        trial_request = self.request(record)
        self.assertEqual(
            self.host.context_loader(self.f.owner, trial_request), self.capture['baseline_context']
        )
        self.assertNotIn('Private semantic', json.dumps(record))
        self.host.live_guard(self.f.owner, trial_request)
        sql_source = self.capture['sources'][-1]
        sql_source['projection']['files'] = ['newly-added.md']
        new_hash = IM._hash(sql_source['projection'])
        sql_source['hash'] = new_hash
        sql_source['projection_hash'] = new_hash
        with self.assertRaises(IM.ConflictError):
            self.host.live_guard(self.f.owner, trial_request)

    def test_discovery_source_turned_protected_overlaps_the_target_body(self):
        self.capture = self._typed_capture(discovery_target=True)
        self.host.live_guard(self.f.owner, self.request(self.create()))
        baseline = self.capture['baseline_context']
        self.capture['sources'][1].update(
            role='protected',
            projection=baseline['content'],
            projection_hash=IM._hash(baseline['content']),
            hash=baseline['hash'],
        )
        self.capture = _recapture(self.capture, baseline['content'])
        with self.assertRaisesRegex(ValueError, 'trial_target_context_overlap'):
            self.host.create(
                self.f.owner,
                'typed-target-second-experiment',
                self.capture['surface'],
                self.target_ids,
                source_refs=list(self.fixture_content),
                event_key='typed-target-overlap',
            )

    def test_revalidation_reuses_the_frozen_capture_instead_of_capturing_again(self):
        frozen = self._typed_capture()
        calls = []
        owner = self.f.owner
        test = self

        class RecordingCapture:
            def __call__(self, principal, surface, targets):
                calls.append('initial')
                return copy.deepcopy(frozen)

            def revalidate(self, principal, surface, targets, *, frozen_capture):
                test.assertEqual(principal, owner)
                test.assertEqual(frozen_capture, frozen)
                calls.append('revalidated')
                return copy.deepcopy(frozen_capture)

        self.host.context_capture = RecordingCapture()
        record = self.create()
        self.host.live_guard(owner, self.request(record))
        # The volatile first capture happens once; revalidation then runs around each
        # slow target read, both when the record is written and in the live guard.
        self.assertEqual(
            calls, ['initial', 'revalidated', 'revalidated', 'revalidated', 'revalidated']
        )

    def test_protected_sql_text_equal_to_a_fixture_is_refused_in_the_baseline(self):
        self.capture = self._typed_capture()
        first_fixture = next(iter(self.fixture_content.values())).decode('utf-8')
        fixture_hash = IM._hash(first_fixture)
        self.capture['sources'][-1].update(
            role='protected',
            projection=first_fixture,
            hash=fixture_hash,
            projection_hash=fixture_hash,
        )
        self.capture = _recapture(
            self.capture, self.capture['baseline_context']['content'] + first_fixture
        )
        with self.assertRaisesRegex(ValueError, 'trial_case_context_overlap'):
            self.create()

    def test_discovery_metadata_does_not_license_the_full_target_in_the_baseline(self):
        self.capture = self._typed_capture(discovery_target=True)
        target = self._observe_targets(self.f.owner, self.target_ids)[0]
        target_body = self.f.assets.blobs.read(self.f.owner.brain_id, target['source_hash'])
        self.capture = _recapture(
            self.capture, self.capture['baseline_context']['content'] + target_body.decode('utf-8')
        )
        with self.assertRaisesRegex(ValueError, 'trial_target_context_overlap'):
            self.create()


if __name__ == '__main__':
    unittest.main()
