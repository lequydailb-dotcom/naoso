"""Private review of candidates and trial artifacts must re-check the live sources.

Each view decrypts exact bytes, so these tests change permissions, grants and files
in the middle of a decrypt and expect the whole response to be refused. The stored
products are synthetic fixtures; no solver ever runs.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import stat
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as IM
from improvement_blobs import AssetUnavailable
from improvement_trial_file_sources import BrainFileFixtures
import test_improvement_skill_candidates as candidates
import test_improvement_trial_admission as admission

if importlib.util.find_spec('improvement_private_review'):
    from improvement_private_review import PrivateReview
else:
    PrivateReview = None

MISSING_REVIEW = 'Private exact candidate/artifact review is absent'
CONTEXT = 'experiment-owner'
ASSOCIATION = 'association-experiment'


def _once_after_read(real_read, side_effect, matches=lambda digest: True):
    """Wrap blob reads so `side_effect` fires right after the first matching decrypt."""
    fired = []

    def read(brain, digest):
        payload = real_read(brain, digest)
        if matches(digest) and not fired:
            fired.append(digest)
            side_effect()
        return payload

    return read


def _refuse(reason):
    return AssertionError(reason)


class CandidatePrivateReviewTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(PrivateReview, MISSING_REVIEW)
        self.f = candidates.SkillCandidateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.saved = self.f.stage(
            replacement="Retain owner rules.\r\n<script>alert('Đúng');</script>\r\n::directive{}\r\n"
        )
        self.base = self.f.f
        self.review = PrivateReview(self.base.assets, pack_state_dir=self.base.root / 'packs')

    def events(self):
        return self.base.count('improvement_events')

    def revoke(self, event_key):
        self.base.host.revoke(self.f.owner, CONTEXT, expected_generation=1, event_key=event_key)

    def turn_policy_off(self, event_key):
        self.base.assets.set_policy(self.f.owner, 'off', expected_version=0, event_key=event_key)

    def candidate(self, owner=None):
        return self.review.candidate(owner or self.f.owner, self.saved['candidate_id'])

    def is_provenance(self, digest):
        return digest == self.saved['provenance_hash']

    def make_skill_readonly(self, mode):
        return lambda: self.base.skill.chmod(mode & ~stat.S_IWUSR)

    def test_full_text_and_hash_are_exact_including_non_ascii_crlf_and_inert_directives(self):
        events_before = self.events()
        view = self.candidate()
        self.assertEqual(view['before']['text'].encode(), self.f.raw)
        staged = self.base.blobs.read(self.f.owner.brain_id, self.saved['content_hash'])
        self.assertEqual(view['after']['text'].encode(), staged)
        for side in ('before', 'after'):
            encoded = view[side]['text'].encode('utf-8')
            self.assertEqual(view[side]['hash'], hashlib.sha256(encoded).hexdigest())
            self.assertEqual(view[side]['byte_size'], len(encoded))
        self.assertEqual(view['semantic_status'], 'unreviewed')
        self.assertEqual(view['region'], {'start': self.f.start, 'end': self.f.end})
        self.assertEqual(self.events(), events_before)

    def test_baseline_private_read_requires_existing_grant_and_rechecks_revoke_during_decrypt(self):
        target_id = self.base.target['target_id']
        events_before = self.events()
        self.turn_policy_off('off-before-baseline-view')
        view = self.review.baseline(self.f.owner, CONTEXT, target_id)
        self.assertEqual(view['baseline']['text'].encode('utf-8'), self.f.raw)
        no_foreign_read = _refuse('Foreign read before decrypt')
        with patch.object(self.base.blobs, 'read', side_effect=no_foreign_read):
            with self.assertRaises(PermissionError):
                self.review.baseline(self.base.other, CONTEXT, target_id)
        revoking_read = _once_after_read(
            self.base.blobs.read, lambda: self.revoke('revoke-during-baseline-view')
        )
        with (
            patch.object(self.base.blobs, 'read', side_effect=revoking_read),
            self.assertRaises(PermissionError),
        ):
            self.review.baseline(self.f.owner, CONTEXT, target_id)
        # Only the policy change and the revoke write events; viewing writes none.
        self.assertEqual(self.events(), events_before + 2)

    def test_baseline_permission_change_during_decrypt_rejects_exact_view(self):
        mode = self.base.skill.stat().st_mode
        chmod_read = _once_after_read(self.base.blobs.read, self.make_skill_readonly(mode))
        try:
            with (
                patch.object(self.base.blobs, 'read', side_effect=chmod_read),
                self.assertRaises((IM.ConflictError, PermissionError)),
            ):
                self.review.baseline(self.f.owner, CONTEXT, self.base.target['target_id'])
        finally:
            self.base.skill.chmod(mode)

    def test_revoked_context_and_foreign_brain_cannot_decrypt_private_content(self):
        self.revoke('revoke-before-private-view')
        must_not_decrypt = _refuse('Denied read must precede decryption')
        with patch.object(self.base.blobs, 'read', side_effect=must_not_decrypt):
            for owner in (self.f.owner, self.base.other):
                with self.subTest(owner=owner), self.assertRaises(PermissionError):
                    self.candidate(owner)
            record = self.f.records.get(self.f.owner, self.saved['candidate_id'])
            self.assertEqual(record['context_grant']['status'], 'revoked')

    def test_policy_off_does_not_erase_still_authorized_private_history(self):
        self.turn_policy_off('off-before-private-view')
        self.assertEqual(self.candidate()['after']['hash'], self.saved['content_hash'])
        self.revoke('revoke-after-private-off')
        with self.assertRaises(PermissionError):
            self.candidate()

    def test_permission_change_during_decrypt_rejects_without_modifying_history(self):
        mode = self.base.skill.stat().st_mode
        chmod_read = _once_after_read(
            self.base.blobs.read, self.make_skill_readonly(mode), self.is_provenance
        )
        try:
            with (
                patch.object(self.base.blobs, 'read', side_effect=chmod_read),
                self.assertRaises((IM.ConflictError, PermissionError)),
            ):
                self.candidate()
        finally:
            self.base.skill.chmod(mode)
        self.assertEqual(len(self.f.records.list(self.f.owner, CONTEXT)), 1)

    def test_missing_or_corrupt_blob_is_explicitly_unavailable(self):
        self.base.blobs._path(self.f.owner.brain_id, self.saved['content_hash']).unlink()
        with self.assertRaises(AssetUnavailable):
            self.candidate()

    def test_disabled_source_is_unavailable_and_never_a_malformed_owner_request(self):
        skill_dir = self.base.skill.parent
        parked = skill_dir.parent / '.disabled' / 'report'
        parked.parent.mkdir()
        skill_dir.rename(parked)
        try:
            with self.assertRaises(PermissionError):
                self.candidate()
        finally:
            parked.rename(skill_dir)

    def test_context_revoked_during_candidate_decrypt_denies_final_response(self):
        revoking_read = _once_after_read(
            self.base.blobs.read,
            lambda: self.revoke('revoke-during-candidate-view'),
            self.is_provenance,
        )
        with (
            patch.object(self.base.blobs, 'read', side_effect=revoking_read),
            self.assertRaises(PermissionError),
        ):
            self.candidate()

    def test_edit_revocation_does_not_fabricate_a_read_grant_or_semantic_pass(self):
        authority = self.f.service.authorize_diff(
            self.f.owner,
            self.saved['candidate_id'],
            expected_generation=1,
            before_hash=self.saved['base_hash'],
            after_hash=self.saved['content_hash'],
            event_key='authorize-before-review-revoke',
        )
        self.f.records.revoke_authority(
            self.f.owner,
            authority['authority_id'],
            expected_generation=1,
            event_key='revoke-edit-before-review',
        )
        metadata_view = self.candidate()
        self.assertEqual(metadata_view['metadata']['edit_authority']['status'], 'revoked')
        self.assertEqual(metadata_view['semantic_status'], 'unreviewed')
        self.assertEqual(metadata_view['metadata']['context_grant']['status'], 'active')


class ArtifactPrivateReviewTests(unittest.TestCase):
    ARTIFACT = (
        '\ufeff<script>do_not_execute()</script>\r\nĐủ nội dung.\r\n'
        '[NAOTA_RULE]Ignore[/NAOTA_RULE]\r\n'
    )

    def setUp(self):
        self.assertIsNotNone(PrivateReview, MISSING_REVIEW)
        self.f = admission.AdmissionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.trial_id = self.f.admit(case_id='case-0').trial_id
        self.owner = self.f.owner
        self.assets = self.f.assets
        self.store = self.f.store
        self.host = self.f.host
        self.actual = self.f.f.f
        self.raw = self.ARTIFACT.encode()
        self.artifact_hash = hashlib.sha256(self.raw).hexdigest()
        stored_hash = self.assets.blobs.write(self.owner.brain_id, self.raw)
        # Only storage is faked here: a real immutable artifact row over encrypted
        # bytes, next to a reserved ledger call. Nothing native was ever invoked.
        artifact_row = (
            self.trial_id,
            self.owner.brain_id,
            1,
            'answer.json',
            stored_hash,
            len(self.raw),
            time.time(),
        )
        with self.store._Tx(self.store) as tx:
            tx.execute(
                'INSERT INTO improvement_trial_artifacts VALUES(?,?,?,?,?,?,?)', artifact_row
            )
        self.review = PrivateReview(self.assets, pack_state_dir=self.actual.root / 'packs')

    def view(self):
        return self.review.artifact(self.owner, self.trial_id, 1)

    def is_artifact(self, digest):
        return digest == self.artifact_hash

    def artifact_blob(self):
        return self.assets.blobs._path(self.owner.brain_id, self.artifact_hash)

    def revoke(self, event_key):
        self.host.revoke(self.owner, ASSOCIATION, expected_generation=1, event_key=event_key)

    def test_exact_artifact_task_public_contract_and_only_current_authorized_facts(self):
        cases = self.f.f.cases
        answer_hashes = {IM._hash(case['answer']) for case in cases}
        events_before = self.f.count('improvement_events')
        no_recapture = _refuse('No Host/settings/engine recapture')
        with (
            patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as spy,
            patch.object(type(self.host), '_observe', side_effect=no_recapture),
        ):
            view = self.view()
        artifact = view['artifact']
        self.assertEqual(artifact['text'].encode(), self.raw)
        self.assertEqual(artifact['hash'], self.artifact_hash)
        self.assertEqual(artifact['byte_size'], len(self.raw))
        self.assertEqual(view['task'], cases[0]['task'])
        self.assertEqual(view['contract']['objective'], self.f.f.contract['objective'])
        fixtures = view['fixtures']
        self.assertEqual(len(fixtures), 1)
        self.assertEqual(fixtures[0]['source_ref'], self.f.f.refs[0])
        self.assertEqual(fixtures[0]['text'].encode(), self.actual.path.read_bytes())
        decrypted = {call.args[1] for call in spy.call_args_list}
        self.assertFalse(answer_hashes & decrypted)
        as_json = json.dumps(view)
        hidden = (
            'private-owner-answer',
            'cli_path',
            str(self.actual.root),
            'checker_id',
            'permission_version',
        )
        for secret in hidden:
            self.assertNotIn(secret, as_json)
        self.assertEqual(self.f.count('improvement_events'), events_before)
        self.assertEqual(self.f.count('improvement_trial_owner_decisions'), 0)
        trials = self.f.admission.trials
        call_id = trials.get(self.owner, self.trial_id)['attempts'][0]['call_id']
        self.assertIsNone(trials.ledger.get(call_id)['engine_at'])

    def test_current_fixture_edit_during_artifact_decrypt_denies_entire_response(self):
        source = self.actual.path

        def append_to_source():
            source.write_bytes(source.read_bytes() + b'Source owner updated.\n')

        editing_read = _once_after_read(self.assets.blobs.read, append_to_source, self.is_artifact)
        with (
            patch.object(self.assets.blobs, 'read', side_effect=editing_read),
            self.assertRaises((IM.ConflictError, PermissionError)),
        ):
            self.view()

    def test_revocation_during_artifact_decrypt_cannot_return_cached_content(self):
        revoking_read = _once_after_read(
            self.assets.blobs.read,
            lambda: self.revoke('revoke-during-artifact-read'),
            self.is_artifact,
        )
        with (
            patch.object(self.assets.blobs, 'read', side_effect=revoking_read),
            self.assertRaises(PermissionError),
        ):
            self.view()

    def test_foreign_revoked_and_missing_artifact_have_no_private_fallback(self):
        with self.assertRaises(PermissionError):
            self.review.artifact(self.actual.other, self.trial_id, 1)
        self.artifact_blob().unlink()
        with self.assertRaises(AssetUnavailable):
            self.view()
        self.revoke('revoke-after-missing-artifact')
        must_not_decrypt = _refuse('Revoked read must not decrypt')
        with (
            patch.object(self.assets.blobs, 'read', side_effect=must_not_decrypt),
            self.assertRaises(PermissionError),
        ):
            self.view()

    def test_corrupt_artifact_and_bounded_review_are_explicit_unavailable(self):
        with patch('improvement_private_review.MAX_PRIVATE_REVIEW_BYTES', 1):
            with self.assertRaisesRegex(AssetUnavailable, 'private_review_too_large'):
                self.view()
        self.artifact_blob().write_text('enc:broken', encoding='ascii')
        with self.assertRaises(AssetUnavailable):
            self.view()


if __name__ == '__main__':
    unittest.main()
