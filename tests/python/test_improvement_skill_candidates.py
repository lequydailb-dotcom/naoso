"""Owner skill proposals are staged against the real skill file, its permissions, the
encrypted blob store and the M1 context grant.

Other test files build SkillCandidateTests by hand and read its attributes (f, service,
owner, raw, start, end, records) and helpers (patch, stage, region), so keep those names.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import stat
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

import improvement_assets as IA
import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_candidate_records import CandidateRecords
import test_improvement_host_snapshots as fixtures

if importlib.util.find_spec('improvement_skill_candidates'):
    from improvement_skill_candidates import SkillCandidates
else:
    SkillCandidates = None

EXPERIMENT = 'experiment-owner'
NEW_RULE = b'Owner added a new rule.\n'
# Wording of the default proposal; keys keep the order the service has always received.
PROPOSAL_TEXT = {
    'replacement': 'Retain owner rules.\nCheck every subtotal.\n',
    'hypothesis': 'Checking subtotals catches omitted rows.',
    'failure_signature': 'Missing row in total.',
    'expected_behavior': 'All authorized rows counted exactly once.',
    'possible_regressions': ['Duplicate subtotal.'],
    'evidence_refs': [],
    'angle': 'execution',
}
STAGE_REJECTIONS = (ValueError, PermissionError, IM.ConflictError)
SOURCE_REJECTIONS = (IA.SourceError, PermissionError, IM.ConflictError)
MODE_REJECTIONS = (IM.ConflictError, PermissionError, IA.SourceError)


def hook_after_first_call(real_function, side_effect):
    """Wrap real_function so side_effect runs once, right after its first call returns."""
    fired = []

    def wrapper(*args):
        result = real_function(*args)
        if not fired:
            fired.append(True)
            side_effect()
        return result

    return wrapper


class SkillCandidateTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(SkillCandidates, 'Owner skill candidate staging is absent')
        self.f = fixtures.HostSnapshotTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.owner = self.f.owner
        self.raw = self.f.skill.read_bytes()
        self.start, self.end = self.raw.index(b'Retain owner rules.'), len(self.raw)
        self.service = SkillCandidates(self.f.assets, pack_state_dir=self.f.root / 'packs')
        self.records = CandidateRecords(self.f.assets)
        target_id = self.f.target['target_id']
        self.original_targets = self.f.assets.targets(self.owner)
        self.original_revisions = self.f.assets.revisions(self.owner, target_id)
        self.addCleanup(self.unchanged)

    def unchanged(self):
        """After every test: staging never touched targets, revisions, calls or trials."""
        assets, target_id = self.f.assets, self.f.target['target_id']
        self.assertEqual(assets.targets(self.owner), self.original_targets)
        self.assertEqual(assets.revisions(self.owner, target_id), self.original_revisions)
        self.assertEqual(self.f.count('agent_calls'), 0)
        self.assertEqual(self.f.count('improvement_trials'), 0)
        self.assertFalse((self.f.brain / '.claude').exists())

    def patch(self, **changes):
        proposal = {
            'version': 1,
            'target_id': self.f.target['target_id'],
            'base_revision_id': self.f.target['revision_id'],
            'before_hash': hashlib.sha256(self.raw).hexdigest(),
            'operation': 'replace_body_region',
            'start': self.start,
            'end': self.end,
        }
        proposal.update(copy.deepcopy(PROPOSAL_TEXT))
        proposal.update(changes)
        return proposal

    def stage(self, key='owner-stage-candidate', **changes):
        return self.service.stage(self.owner, EXPERIMENT, self.patch(**changes), event_key=key)

    def region(self, key='owner-declare-region'):
        return self.service.declare_region(
            self.owner,
            EXPERIMENT,
            self.f.target['revision_id'],
            self.start,
            self.end,
            expected_target_generation=1,
            event_key=key,
        )

    def exact_diff_options(self, staged, event_key):
        return dict(
            expected_generation=1,
            before_hash=staged['base_hash'],
            after_hash=staged['content_hash'],
            event_key=event_key,
        )

    def edit_authority_of(self, staged):
        return self.records.get(self.owner, staged['candidate_id'])['edit_authority']

    def staged_list(self):
        return self.records.list(self.owner, EXPERIMENT)

    def read_blob(self, digest):
        return self.f.blobs.read(self.owner.brain_id, digest)

    def revoke_context(self, event_key):
        self.f.host.revoke(self.owner, EXPERIMENT, expected_generation=1, event_key=event_key)

    def test_without_an_ownership_map_only_the_diff_is_staged_with_owner_provenance(self):
        staged = self.stage()
        self.assertIsNone(staged['edit_authority'])
        self.assertEqual(staged['semantic_status'], 'unreviewed')
        self.assertFalse(staged['keep_base'])
        self.assertEqual(self.f.skill.read_bytes(), self.raw)
        self.assertEqual(len(self.staged_list()), 1)
        expected_after = self.raw[: self.start] + self.patch()['replacement'].encode()
        self.assertEqual(self.read_blob(staged['content_hash']), expected_after)
        provenance = json.loads(self.read_blob(staged['provenance_hash']))
        self.assertEqual(provenance['context_id'], self.f.binding['context_id'])
        observed = self.service.observe(self.owner, self.original_targets[0])[0]
        self.assertEqual(provenance['source_authority_hash'], observed['source_authority_hash'])
        self.assertEqual(provenance['semantic_status'], 'unreviewed')
        event_query = 'SELECT result_json FROM improvement_events WHERE brain_id=? AND event_key=?'
        with closing(self.f.database._conn()) as m0_db:
            request_row = m0_db.execute(
                event_query, (self.owner.brain_id, provenance['owner_request_event'])
            ).fetchone()
            self.assertEqual(json.loads(request_row[0])['context_id'], self.f.binding['context_id'])
        self.assertNotIn('Retain owner', json.dumps(staged))
        sealed_files = (self.f.root / 'assets').rglob('*.enc')
        self.assertTrue(all(blob.read_bytes().startswith(b'enc:') for blob in sealed_files))

    def test_a_declared_region_and_an_exact_diff_only_grant_edit_authority(self):
        declared = self.region()
        staged = self.stage()
        self.assertEqual(staged['edit_authority']['authority_id'], declared['authority_id'])
        self.assertEqual(staged['edit_authority']['kind'], 'editable_region')
        decision = self.service.authorize_diff(
            self.owner,
            staged['candidate_id'],
            **self.exact_diff_options(staged, 'owner-authorize-exact-diff'),
        )
        self.assertEqual(decision['kind'], 'exact_diff')
        self.assertEqual(decision['status'], 'active')
        stored = self.records.get(self.owner, staged['candidate_id'])
        self.assertEqual(stored['semantic_status'], 'unreviewed')

    def test_replayed_event_reads_nothing_and_keeps_revoked_grants_revoked(self):
        declared = self.region()
        staged = self.stage()
        self.records.revoke_authority(
            self.owner,
            declared['authority_id'],
            expected_generation=1,
            event_key='owner-revoke-region',
        )
        self.revoke_context('owner-revoke-context')
        self.f.assets.set_policy(
            self.owner, 'off', expected_version=0, event_key='owner-switch-off'
        )
        recapture_guard = AssertionError('Historical replay cannot recapture')
        with patch.object(IA, 'capture_source', side_effect=recapture_guard):
            self.assertEqual(self.stage(), staged)
            self.assertEqual(self.region(), declared)
        stored = self.records.get(self.owner, staged['candidate_id'])
        self.assertEqual(stored['edit_authority']['status'], 'revoked')
        self.assertEqual(stored['context_grant']['status'], 'revoked')
        with self.assertRaises(PermissionError):
            self.stage('new-event-after-off')

    def test_wrong_hash_old_generation_or_other_brain_cannot_approve_a_diff(self):
        staged = self.stage()
        good = self.exact_diff_options(staged, 'invalid-exact-decision')
        wrong_fields = (
            {'expected_generation': True},
            {'expected_generation': 2},
            {'after_hash': 'a' * 64},
            {'before_hash': 'b' * 64},
        )
        for wrong in wrong_fields:
            with self.subTest(change=wrong), self.assertRaises((ValueError, IM.ConflictError)):
                self.service.authorize_diff(self.owner, staged['candidate_id'], **{**good, **wrong})
        with self.assertRaises(PermissionError):
            self.service.authorize_diff(self.f.other, staged['candidate_id'], **good)
        self.assertIsNone(self.edit_authority_of(staged))

    def test_unchanged_region_is_marked_keep_base_and_replay_must_match_exactly(self):
        current_region = self.raw[self.start : self.end].decode()
        staged = self.stage(replacement=current_region)
        self.assertTrue(staged['keep_base'])
        self.assertEqual(staged['content_hash'], staged['base_hash'])
        self.assertEqual(self.stage(replacement=current_region), staged)
        with self.assertRaises(IM.ConflictError):
            self.stage(replacement='Different request.')

    def test_owner_edit_while_blobs_are_written_drops_the_whole_candidate(self):
        events_before = self.f.count('improvement_events')
        edited = self.raw + NEW_RULE
        write_then_edit = hook_after_first_call(
            self.f.blobs.write, lambda: self.f.skill.write_bytes(edited)
        )
        with (
            patch.object(self.f.blobs, 'write', side_effect=write_then_edit),
            self.assertRaises((IM.ConflictError, IA.SourceError)),
        ):
            self.stage()
        self.assertEqual(self.staged_list(), [])
        self.assertEqual(self.f.count('improvement_events'), events_before)
        self.assertEqual(self.f.skill.read_bytes(), edited)

    def test_permission_change_while_blobs_are_written_drops_the_candidate(self):
        saved_mode = self.f.skill.stat().st_mode
        write_then_lock = hook_after_first_call(
            self.f.blobs.write, lambda: self.f.skill.chmod(saved_mode & ~stat.S_IWUSR)
        )
        try:
            with (
                patch.object(self.f.blobs, 'write', side_effect=write_then_lock),
                self.assertRaises(MODE_REJECTIONS),
            ):
                self.stage()
            self.assertEqual(self.staged_list(), [])
        finally:
            self.f.skill.chmod(saved_mode)

    def test_two_racers_for_the_last_two_slots_leave_exactly_one_winner(self):
        self.stage()
        both_ready = threading.Barrier(2)

        def try_stage(number):
            both_ready.wait()
            try:
                return self.stage(
                    f'parallel-candidate-{number}',
                    replacement=f'Retain owner rules.\nCheck row {number}.\n',
                )
            except IM.ConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as workers:
            outcomes = list(workers.map(try_stage, (2, 3)))
        self.assertEqual(sum(outcome is not None for outcome in outcomes), 1)
        self.assertEqual([row['ordinal'] for row in self.staged_list()], [1, 2])
        self.assertEqual(self.f.count('improvement_skill_candidates'), 2)

    def test_secret_bad_evidence_or_header_edits_are_refused_without_events(self):
        events_before = self.f.count('improvement_events')
        header_at = self.raw.index(b'description')
        refused_changes = (
            {'replacement': 'api_key=sk-' + 'a' * 40},
            {'evidence_refs': [{'kind': 'owner_request', 'id': 'snapshot-test-context'}]},
            {'evidence_refs': [{'kind': 'tuning_trial', 'id': 'missing-trial'}]},
            {'start': header_at, 'end': header_at + 4},
            {'replacement': 'Run scripts/ungranted.py'},
            {'target_id': 'unknown-target'},
        )
        for number, change in enumerate(refused_changes):
            with self.subTest(change=list(change)), self.assertRaises(STAGE_REJECTIONS):
                self.stage(f'invalid-stage-{number}', **change)
        self.assertEqual(self.f.count('improvement_events'), events_before)
        self.assertEqual(self.staged_list(), [])

    def test_disabled_or_swapped_skill_file_never_backs_a_candidate(self):
        skill_folder = self.f.skill.parent
        disabled_folder = skill_folder.parent / '.disabled' / 'report'
        disabled_folder.parent.mkdir()
        skill_folder.rename(disabled_folder)
        try:
            with self.assertRaises(SOURCE_REJECTIONS):
                self.stage()
        finally:
            disabled_folder.rename(skill_folder)
        # Same bytes, new file: identity changed, so the old authority does not carry over.
        self.f.skill.rename(self.f.skill.with_name('old.txt'))
        self.f.skill.write_bytes(self.raw)
        with self.assertRaises(SOURCE_REJECTIONS):
            self.stage('stage-replaced-same-bytes')

    def test_exact_diff_approval_fails_once_the_file_mode_changed(self):
        staged = self.stage()
        saved_mode = self.f.skill.stat().st_mode
        try:
            self.f.skill.chmod(saved_mode & ~stat.S_IWUSR)
            with self.assertRaises(MODE_REJECTIONS):
                self.service.authorize_diff(
                    self.owner,
                    staged['candidate_id'],
                    **self.exact_diff_options(staged, 'authorize-after-mode-change'),
                )
            self.assertIsNone(self.edit_authority_of(staged))
        finally:
            self.f.skill.chmod(saved_mode)

    def test_broken_provenance_blob_blocks_approval_even_with_matching_hashes(self):
        staged = self.stage()
        provenance_file = self.f.blobs._path(self.owner.brain_id, staged['provenance_hash'])
        provenance_file.write_text('enc:broken', encoding='ascii')
        with self.assertRaises(AssetUnavailable):
            self.service.authorize_diff(
                self.owner,
                staged['candidate_id'],
                **self.exact_diff_options(staged, 'authorize-corrupt-provenance'),
            )
        self.assertIsNone(self.edit_authority_of(staged))

    def test_citing_an_earlier_owner_request_points_at_the_same_context(self):
        earlier = self.stage()
        earlier_provenance = json.loads(self.read_blob(earlier['provenance_hash']))
        citation = [{'kind': 'owner_request', 'id': earlier_provenance['owner_request_event']}]
        later = self.stage('owner-stage-second', evidence_refs=citation)
        later_provenance = json.loads(self.read_blob(later['provenance_hash']))
        self.assertEqual(
            later_provenance['evidence_refs'],
            [{'kind': 'owner_request', 'id': earlier_provenance['owner_request_event']}],
        )

    def test_replayed_approval_reads_no_blob_and_stays_revoked(self):
        staged = self.stage()
        approve = self.exact_diff_options(staged, 'owner-approve-once')
        decision = self.service.authorize_diff(self.owner, staged['candidate_id'], **approve)
        self.records.revoke_authority(
            self.owner,
            decision['authority_id'],
            expected_generation=1,
            event_key='owner-revoke-exact-diff',
        )
        self.revoke_context('revoke-before-diff-replay')
        blob_guard = AssertionError('Historical replay has no private I/O')
        with patch.object(self.f.blobs, 'read', side_effect=blob_guard):
            replayed = self.service.authorize_diff(self.owner, staged['candidate_id'], **approve)
            self.assertEqual(replayed, decision)
            self.assertEqual(self.edit_authority_of(staged)['status'], 'revoked')


if __name__ == '__main__':
    unittest.main()
