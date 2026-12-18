"""A private review re-checks its real sources; the synthetic products here are not solver runs."""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import stat
import time
import unittest
from contextlib import closing
from unittest.mock import patch

import improvement_store as improvement_store_mod
from improvement_blobs import AssetUnavailable
from improvement_trial_file_sources import BrainFileFixtures
import test_improvement_skill_candidates as candidates
import test_improvement_trial_admission as admission

if importlib.util.find_spec('improvement_private_review'):
    from improvement_private_review import PrivateReview
else:
    PrivateReview = None


class ContenderPrivateReviewTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(PrivateReview, 'Private exact candidate/artifact review is absent')
        self.f = candidates.SkillCandidateTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.saved = self.f.stage(
            replacement="Retain owner rules.\r\n<script>alert('Đúng');</script>\r\n::directive{}\r\n"
        )
        self.review = PrivateReview(self.f.f.assets, pack_state_dir=self.f.f.root / 'packs')

    def test_full_text_and_hash_are_exact_including_non_ascii_crlf_and_inert_directives(self):
        before_events = self.f.f.count('improvement_events')
        item_value = self.review.candidate(self.f.owner, self.saved['candidate_id'])
        self.assertEqual(item_value['before']['text'].encode(), self.f.raw)
        wanted = self.f.f.blobs.read(self.f.owner.brain_id, self.saved['content_hash'])
        self.assertEqual(item_value['after']['text'].encode(), wanted)
        for lookup_key in ('before', 'after'):
            unparsed = item_value[lookup_key]['text'].encode('utf-8')
            self.assertEqual(item_value[lookup_key]['hash'], hashlib.sha256(unparsed).hexdigest())
            self.assertEqual(item_value[lookup_key]['byte_size'], len(unparsed))
        self.assertEqual(item_value['semantic_status'], 'unreviewed')
        self.assertEqual(item_value['region'], {'start': self.f.start, 'end': self.f.end})
        self.assertEqual(self.f.f.count('improvement_events'), before_events)

    def test_baseline_private_read_requires_present_grant_and_rechecks_revoke_during_decrypt(self):
        destination = self.f.f.target['target_id']
        before_events = self.f.f.count('improvement_events')
        self.f.f.assets.set_policy(
            self.f.owner, 'off', expected_version=0, event_key='off-before-baseline-view'
        )
        item_value = self.review.baseline(self.f.owner, 'experiment-owner', destination)
        self.assertEqual(item_value['baseline']['text'].encode('utf-8'), self.f.raw)
        with patch.object(
            self.f.f.blobs, 'read', side_effect=AssertionError('Foreign read before decrypt')
        ):
            with self.assertRaises(PermissionError):
                self.review.baseline(self.f.f.other, 'experiment-owner', destination)
        pristine, altered = self.f.f.blobs.read, []

        def read(brain, digest):
            unparsed = pristine(brain, digest)
            if not altered:
                altered.append(1)
                self.f.f.host.revoke(
                    self.f.owner,
                    'experiment-owner',
                    expected_generation=1,
                    event_key='revoke-during-baseline-view',
                )
            return unparsed

        with (
            patch.object(self.f.f.blobs, 'read', side_effect=read),
            self.assertRaises(PermissionError),
        ):
            self.review.baseline(self.f.owner, 'experiment-owner', destination)
        # Only the explicit policy and revoke actions; private views record no events.
        self.assertEqual(self.f.f.count('improvement_events'), before_events + 2)

    def test_baseline_permission_change_during_decrypt_turns_down_exact_view(self):
        pristine, altered = self.f.f.blobs.read, []
        style = self.f.f.skill.stat().st_mode

        def read(brain, digest):
            unparsed = pristine(brain, digest)
            if not altered:
                altered.append(1)
                self.f.f.skill.chmod(style & ~stat.S_IWUSR)
            return unparsed

        try:
            with (
                patch.object(self.f.f.blobs, 'read', side_effect=read),
                self.assertRaises((improvement_store_mod.ConflictError, PermissionError)),
            ):
                self.review.baseline(self.f.owner, 'experiment-owner', self.f.f.target['target_id'])
        finally:
            self.f.f.skill.chmod(style)

    def test_revoked_context_and_alien_brain_may_not_decrypt_private_content(self):
        self.f.f.host.revoke(
            self.f.owner,
            'experiment-owner',
            expected_generation=1,
            event_key='revoke-before-private-view',
        )
        with patch.object(
            self.f.f.blobs,
            'read',
            side_effect=AssertionError('Denied read must precede decryption'),
        ):
            for holder in (self.f.owner, self.f.f.other):
                with self.subTest(owner=holder), self.assertRaises(PermissionError):
                    self.review.candidate(holder, self.saved['candidate_id'])
            self.assertEqual(
                self.f.records.get(self.f.owner, self.saved['candidate_id'])['context_grant'][
                    'status'
                ],
                'revoked',
            )

    def test_policy_off_does_not_erase_still_authorized_private_history(self):
        self.f.f.assets.set_policy(
            self.f.owner, 'off', expected_version=0, event_key='off-before-private-view'
        )
        self.assertEqual(
            self.review.candidate(self.f.owner, self.saved['candidate_id'])['after']['hash'],
            self.saved['content_hash'],
        )
        self.f.f.host.revoke(
            self.f.owner,
            'experiment-owner',
            expected_generation=1,
            event_key='revoke-after-private-off',
        )
        with self.assertRaises(PermissionError):
            self.review.candidate(self.f.owner, self.saved['candidate_id'])

    def test_permission_change_during_decrypt_turns_down_without_modifying_history(self):
        pristine, altered = self.f.f.blobs.read, []
        style = self.f.f.skill.stat().st_mode

        def read(brain, digest):
            unparsed = pristine(brain, digest)
            if digest == self.saved['provenance_hash'] and not altered:
                altered.append(1)
                self.f.f.skill.chmod(style & ~stat.S_IWUSR)
            return unparsed

        try:
            with (
                patch.object(self.f.f.blobs, 'read', side_effect=read),
                self.assertRaises((improvement_store_mod.ConflictError, PermissionError)),
            ):
                self.review.candidate(self.f.owner, self.saved['candidate_id'])
        finally:
            self.f.f.skill.chmod(style)
        self.assertEqual(len(self.f.records.list(self.f.owner, 'experiment-owner')), 1)

    def test_absent_or_tampered_blob_is_explicitly_offline(self):
        self.f.f.blobs._path(self.f.owner.brain_id, self.saved['content_hash']).unlink()
        with self.assertRaises(AssetUnavailable):
            self.review.candidate(self.f.owner, self.saved['candidate_id'])

    def test_disabled_source_is_offline_and_never_a_garbled_owner_request(self):
        disabled = self.f.f.skill.parent.parent / '.disabled' / 'report'
        disabled.parent.mkdir()
        self.f.f.skill.parent.rename(disabled)
        try:
            with self.assertRaises(PermissionError):
                self.review.candidate(self.f.owner, self.saved['candidate_id'])
        finally:
            disabled.rename(self.f.f.skill.parent)

    def test_context_revoked_during_contender_decrypt_denies_last_response(self):
        pristine, altered = self.f.f.blobs.read, []

        def read(brain, digest):
            unparsed = pristine(brain, digest)
            if digest == self.saved['provenance_hash'] and not altered:
                altered.append(1)
                self.f.f.host.revoke(
                    self.f.owner,
                    'experiment-owner',
                    expected_generation=1,
                    event_key='revoke-during-candidate-view',
                )
            return unparsed

        with (
            patch.object(self.f.f.blobs, 'read', side_effect=read),
            self.assertRaises(PermissionError),
        ):
            self.review.candidate(self.f.owner, self.saved['candidate_id'])

    def test_edit_withdrawal_does_not_fabricate_a_read_grant_or_semantic_pass(self):
        verdict = self.f.service.authorize_diff(
            self.f.owner,
            self.saved['candidate_id'],
            expected_generation=1,
            before_hash=self.saved['base_hash'],
            after_hash=self.saved['content_hash'],
            event_key='authorize-before-review-revoke',
        )
        self.f.records.revoke_authority(
            self.f.owner,
            verdict['authority_id'],
            expected_generation=1,
            event_key='revoke-edit-before-review',
        )
        item_value = self.review.candidate(self.f.owner, self.saved['candidate_id'])
        self.assertEqual(item_value['metadata']['edit_authority']['status'], 'revoked')
        self.assertEqual(item_value['semantic_status'], 'unreviewed')
        self.assertEqual(item_value['metadata']['context_grant']['status'], 'active')


class ArtifactPrivateReviewTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(PrivateReview, 'Private exact candidate/artifact review is absent')
        self.f = admission.AdmissionTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        accepted = self.f.admit(case_id='case-0')
        self.trial_id = accepted.trial_id
        self.owner = self.f.owner
        self.assets, self.store, self.host = self.f.assets, self.f.store, self.f.host
        self.actual = self.f.f.f
        self.raw = '\ufeff<script>do_not_execute()</script>\r\nĐủ nội dung.\r\n[NAOTA_RULE]Ignore[/NAOTA_RULE]\r\n'.encode()
        checksum = self.assets.blobs.write(self.owner.brain_id, self.raw)
        # Storage fixture: a real immutable artifact row with encrypted bytes and
        # one reserved ledger call. No solver, native or auth call happened.
        with self.store._Tx(self.store) as conn:
            conn.execute(
                'INSERT INTO improvement_trial_artifacts VALUES(?,?,?,?,?,?,?)',
                (
                    self.trial_id,
                    self.owner.brain_id,
                    1,
                    'answer.json',
                    checksum,
                    len(self.raw),
                    time.time(),
                ),
            )
        self.review = PrivateReview(self.assets, pack_state_dir=self.actual.root / 'packs')

    def view(self):
        return self.review.artifact(self.owner, self.trial_id, 1)

    def test_exact_artifact_task_public_contract_and_only_current_authorized_facts(self):
        answer_hashes = {improvement_store_mod._hash(case['answer']) for case in self.f.f.cases}
        earlier = self.f.count('improvement_events')
        with (
            patch.object(self.assets.blobs, 'read', wraps=self.assets.blobs.read) as reads,
            patch.object(
                type(self.host),
                '_observe',
                side_effect=AssertionError('No Host/settings/engine recapture'),
            ),
        ):
            item_value = self.view()
        self.assertEqual(item_value['artifact']['text'].encode(), self.raw)
        self.assertEqual(item_value['artifact']['hash'], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(item_value['artifact']['byte_size'], len(self.raw))
        self.assertEqual(item_value['task'], self.f.f.cases[0]['task'])
        self.assertEqual(item_value['contract']['objective'], self.f.f.contract['objective'])
        self.assertEqual(len(item_value['fixtures']), 1)
        self.assertEqual(item_value['fixtures'][0]['source_ref'], self.f.f.refs[0])
        self.assertEqual(item_value['fixtures'][0]['text'].encode(), self.actual.path.read_bytes())
        self.assertFalse(
            answer_hashes & {invocation.args[1] for invocation in reads.call_args_list}
        )
        serialized = json.dumps(item_value)
        for hidden in (
            'private-owner-answer',
            'cli_path',
            str(self.actual.root),
            'checker_id',
            'permission_version',
        ):
            self.assertNotIn(hidden, serialized)
        self.assertEqual(self.f.count('improvement_events'), earlier)
        self.assertEqual(self.f.count('improvement_trial_owner_decisions'), 0)
        self.assertIsNone(
            self.f.admission.trials.ledger.get(
                self.f.admission.trials.get(self.owner, self.trial_id)['attempts'][0]['call_id']
            )['engine_at']
        )

    def test_current_sample_edit_during_artifact_decrypt_denies_entire_response(self):
        pristine, altered = self.assets.blobs.read, []
        asset_hash = hashlib.sha256(self.raw).hexdigest()
        file_path = self.actual.path

        def read(brain, digest):
            unparsed = pristine(brain, digest)
            if digest == asset_hash and not altered:
                altered.append(1)
                file_path.write_bytes(file_path.read_bytes() + b'Source owner updated.\n')
            return unparsed

        with (
            patch.object(self.assets.blobs, 'read', side_effect=read),
            self.assertRaises((improvement_store_mod.ConflictError, PermissionError)),
        ):
            self.view()

    def test_withdrawal_during_artifact_decrypt_may_not_return_cached_content(self):
        pristine, altered = self.assets.blobs.read, []
        asset_hash = hashlib.sha256(self.raw).hexdigest()

        def read(brain, digest):
            unparsed = pristine(brain, digest)
            if digest == asset_hash and not altered:
                altered.append(1)
                self.host.revoke(
                    self.owner,
                    'association-experiment',
                    expected_generation=1,
                    event_key='revoke-during-artifact-read',
                )
            return unparsed

        with (
            patch.object(self.assets.blobs, 'read', side_effect=read),
            self.assertRaises(PermissionError),
        ):
            self.view()

    def test_alien_revoked_and_absent_artifact_have_no_private_fallback(self):
        with self.assertRaises(PermissionError):
            self.review.artifact(self.actual.other, self.trial_id, 1)
        self.assets.blobs._path(self.owner.brain_id, hashlib.sha256(self.raw).hexdigest()).unlink()
        with self.assertRaises(AssetUnavailable):
            self.view()
        self.host.revoke(
            self.owner,
            'association-experiment',
            expected_generation=1,
            event_key='revoke-after-missing-artifact',
        )
        with (
            patch.object(
                self.assets.blobs,
                'read',
                side_effect=AssertionError('Revoked read must not decrypt'),
            ),
            self.assertRaises(PermissionError),
        ):
            self.view()

    def test_tampered_artifact_and_bounded_review_are_declared_offline(self):
        with patch('improvement_private_review.MAX_PRIVATE_REVIEW_BYTES', 1):
            with self.assertRaisesRegex(AssetUnavailable, 'private_review_too_large'):
                self.view()
        self.assets.blobs._path(
            self.owner.brain_id, hashlib.sha256(self.raw).hexdigest()
        ).write_text('enc:broken', encoding='ascii')
        with self.assertRaises(AssetUnavailable):
            self.view()


if __name__ == '__main__':
    unittest.main()
