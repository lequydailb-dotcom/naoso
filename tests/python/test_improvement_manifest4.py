"""Version 4 manifests: the read-only foundation only.

Covers validation, prompt and effective-hash rules, the two read brokers and the
read-outcome proof. No emitter, profile or native integration is involved.
"""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import unittest
from unittest.mock import patch

import improvement_sandbox as SB
from improvement_skill_asset_broker import SkillAssetBroker
from improvement_read_outcome_broker import PinnedReadOutcomeBroker
from improvement_read_outcome_proof import correlate_read_outcomes
from improvement_skill_asset_proof import correlate_asset_reads
import test_improvement_read_outcome_broker as F

SESSION = 'session-a'
SKILL_MISS = {'status': 'skill_asset_miss', 'reason': 'skill_asset_miss'}
SKILL_READ_INSTRUCTION = (
    'Read the selected skill using mcp__skill__skill_asset_read with these exact arguments:\n'
)


def work_area_for(manifest):
    return {'trial_id': 'trial-a', 'attempt': 2, 'input_hash': SB._hash(manifest)}


def expected_prompt(manifest, version):
    """The exact system prompt the sandbox must build for a legacy manifest version."""
    if version < 3:
        assets_block = SB._json(manifest['assets'])
    else:
        assets_block = (
            SKILL_READ_INSTRUCTION
            + SB._json(F.skill_args(manifest))
            + '\nUse the returned pinned instructions for this task.'
        )
    return (
        manifest['baseline_context']['content']
        + '\n\n<effective_assets>\n'
        + assets_block
        + '\n</effective_assets>\n\n<public_acceptance>\n'
        + SB._json(manifest['public_contract']['content'])
        + '\n</public_acceptance>'
    )


def expected_effective_hash(manifest, version):
    effective = {
        'context': manifest['baseline_context']['hash'],
        'bundle': manifest['bundle_hash'],
        'assets': [
            {key: asset[key] for key in ('id', 'path', 'hash')} for asset in manifest['assets']
        ],
    }
    if version > 1:
        effective['effective_view'] = manifest['effective_view']
    return SB._hash(effective)


class ManifestFourTests(unittest.TestCase):
    def test_four_uses_exact_three_field_set_and_defensive_full_validation(self):
        manifest = F.manifest(4)
        checked = SB._manifest(manifest)
        self.assertEqual(checked, manifest)
        self.assertEqual(set(checked), set(F.manifest(3)))
        # The validated copy is independent of the caller's dict.
        manifest['assets'][0]['content'] = 'caller mutation'
        self.assertEqual(checked['assets'][0]['content'], F.SKILL_CONTENT)

    def test_four_closed_view_single_skill_context_contract_and_fixture_checks(self):
        tampering = [
            lambda m: m.update(extra=True),
            lambda m: m.pop('effective_view'),
            lambda m: m['effective_view'].update(extra='foreign'),
            lambda m: m['effective_view'].update(view_hash='bad'),
            lambda m: m['assets'].append(copy.deepcopy(m['assets'][0])),
            lambda m: m['assets'][0].update(path='rules/report.md'),
            lambda m: m['assets'][0].update(content='unhashed mutation'),
            lambda m: m['baseline_context'].update(content='unhashed context'),
            lambda m: m['public_contract'].update(hash='0' * 64),
            lambda m: m['case']['fixtures'][0].update(hash='0' * 64),
        ]
        for tamper in tampering:
            manifest = F.manifest(4)
            tamper(manifest)
            with self.subTest(mutate=tamper), self.assertRaises(ValueError):
                SB._manifest(manifest)

    def test_four_prompt_is_readonly_and_exactly_three_prompt_bytes(self):
        manifest = F.manifest(4)
        prompt = SB.trial_system_prompt(manifest)
        self.assertEqual(prompt.encode(), SB.trial_system_prompt(F.manifest(3)).encode())
        # The skill text is fetched through the read tool, never pasted into the prompt.
        self.assertNotIn(F.SKILL_CONTENT, prompt)
        self.assertIn('mcp__skill__skill_asset_read', prompt)
        self.assertIn(SB._json(F.skill_args(manifest)), prompt)

    def test_four_effective_hash_includes_the_actual_effective_view(self):
        manifest = F.manifest(4)
        original_hash = SB._effective_hash(manifest)
        self.assertEqual(original_hash, SB._effective_hash(F.manifest(3)))
        manifest['effective_view']['view_hash'] = '0' * 64
        self.assertNotEqual(SB._effective_hash(manifest), original_hash)

    def test_legacy_one_two_three_prompt_and_effective_hash_rules_stay_exact(self):
        for version in (1, 2, 3):
            manifest = F.manifest(version)
            if version == 1:
                manifest.pop('effective_view')
            self.assertEqual(SB._manifest(manifest), manifest)
            self.assertEqual(
                SB.trial_system_prompt(manifest).encode(),
                expected_prompt(manifest, version).encode(),
            )
            self.assertEqual(
                SB._effective_hash(manifest), expected_effective_hash(manifest, version)
            )

    def test_four_skill_broker_exact_bytes_and_pairing_refuse_foreign_content(self):
        manifest = F.manifest(4)
        work_area = work_area_for(manifest)
        broker = SkillAssetBroker(manifest, **work_area)
        request = F.skill_args(manifest)
        delivered = broker.read(request)
        self.assertEqual(delivered['content'].encode(), F.SKILL_CONTENT.encode())
        self.assertEqual({key: delivered[key] for key in work_area}, work_area)
        self.assertEqual(delivered['effective_view'], manifest['effective_view'])

        # Asking for anything outside the pinned view is a plain miss.
        misses = (
            {'view_id': 'foreign'},
            {'view_hash': '0' * 64},
            {'asset_id': 'foreign'},
            {'path': 'escape'},
        )
        for change in misses:
            self.assertEqual(broker.read({**request, **change}), SKILL_MISS)
        # A broker cannot be built for a different attempt or input.
        wrong_pairings = (
            {'attempt': True},
            {'trial_id': '../foreign'},
            {'input_hash': SB._hash(F.manifest(3))},
        )
        for change in wrong_pairings:
            with self.subTest(changes=change), self.assertRaises(ValueError):
                SkillAssetBroker(manifest, **{**work_area, **change})

    def test_four_outcome_broker_preserves_exact_underlying_payloads_and_frozen_history(self):
        manifest = F.manifest(4)
        broker = PinnedReadOutcomeBroker(manifest, **work_area_for(manifest))
        reads = (
            (F.SKILL, F.skill_args(manifest), F.SKILL_CONTENT),
            (F.FIXTURE, F.fixture_args(), F.FIXTURE_CONTENT),
        )
        for tool, request, expected_content in reads:
            envelope = broker.read(tool, request)
            self.assertEqual(set(envelope), F.ENVELOPE_FIELDS)
            self.assertEqual(envelope['result']['content'].encode(), expected_content.encode())
            self.assertEqual(envelope['request_hash'], SB._hash(request))
            self.assertEqual(broker.observations[-1]['response_text'], SB._json(envelope))
            envelope['result']['content'] = 'return mutation'

        # Neither the input manifest nor the returned history can be edited from outside.
        manifest['assets'][0]['content'] = 'input mutation'
        history = broker.observations
        history[0]['request'].clear()
        self.assertEqual(len(broker.observations[0]['request']), 4)
        reread = broker.read(F.SKILL, F.skill_args(F.manifest(4)))
        self.assertEqual(reread['result']['content'], F.SKILL_CONTENT)


class ManifestFourOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.value = F.manifest(4)
        self.workspace = work_area_for(self.value)
        self.broker = PinnedReadOutcomeBroker(self.value, **self.workspace)

    def read(self, tool, call_id, flag=None, foreign=False):
        """One brokered read as the native stream reports it: call, result, observation."""
        is_skill = tool == F.SKILL
        request = F.skill_args(self.value) if is_skill else F.fixture_args()
        if foreign:
            request.update({'asset_id': 'foreign'} if is_skill else {'snapshot_id': 'foreign'})
        envelope = self.broker.read(tool, request)
        call = {
            'type': 'tool_call',
            'id': call_id,
            'name': tool,
            'input': request,
            'session_id': SESSION,
        }
        result = {
            'type': 'tool_result',
            'id': call_id,
            'content': [{'type': 'text', 'text': SB._json(envelope)}],
            'is_error': flag,
            'native_is_error': flag,
            'session_id': SESSION,
        }
        observation = {
            'type': 'trial_read_broker_observation',
            'observation': self.broker.observations[-1],
            'session_id': SESSION,
        }
        return [call, result, observation]

    def events(self, *reads):
        session_start = {
            'type': 'native_system',
            'subtype': 'init',
            'data': {'session_id': SESSION},
        }
        return [session_start] + [event for read in reads for event in read]

    def verdict(self, events, work_area=None):
        return correlate_read_outcomes(self.value, work_area or self.workspace, events)['verdict']

    def test_four_exact_skill_and_fixture_delivery_preserves_unparsed_none_flags(self):
        events = self.events(self.read(F.SKILL, 'skill'), self.read(F.FIXTURE, 'fixture'))
        untouched = copy.deepcopy(events)
        proof = correlate_read_outcomes(self.value, self.workspace, events)
        self.assertEqual(proof['verdict'], 'pass')
        self.assertEqual(len(proof['proofs']), 2)
        self.assertTrue(all(item['native_error_value'] is None for item in proof['proofs']))
        self.assertEqual(events, untouched)

    def test_four_native_denial_true_is_distinct_from_absent_or_false_flag(self):
        # A foreign read must be flagged as an error by the native side to count as denied.
        for flag, expected in ((True, 'pass'), (None, 'unknown'), (False, 'fail')):
            self.broker = PinnedReadOutcomeBroker(self.value, **self.workspace)
            events = self.events(self.read(F.SKILL, 'denied', flag=flag, foreign=True))
            self.assertEqual(self.verdict(events), expected)

    def test_four_proof_foreign_view_attempt_input_or_session_never_passes(self):
        events = self.events(self.read(F.SKILL, 'skill'))
        foreign_work_areas = (
            {'attempt': True},
            {'input_hash': SB._hash(F.manifest(3))},
            {'trial_id': 'foreign'},
        )
        for change in foreign_work_areas:
            self.assertEqual(self.verdict(events, {**self.workspace, **change}), 'fail')
        events[1]['session_id'] = 'foreign'
        self.assertEqual(self.verdict(events), 'fail')

    def test_four_never_invokes_or_passes_the_legacy_asset_correlator(self):
        events = self.events(self.read(F.SKILL, 'skill'))
        with patch(
            'improvement_skill_asset_proof.correlate_asset_reads',
            side_effect=AssertionError('legacy receipt3 path'),
        ):
            self.assertEqual(self.verdict(events), 'pass')
        self.assertEqual(
            correlate_asset_reads(self.value, self.workspace, events),
            {'verdict': 'unknown', 'reason': 'legacy_asset_use_unobserved', 'proofs': []},
        )


if __name__ == '__main__':
    unittest.main()
