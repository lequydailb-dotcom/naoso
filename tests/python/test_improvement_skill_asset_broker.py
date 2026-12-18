"""Evidence of the broker on its own, with no SDK, engine or native receipt claims."""

from _paths import ROOT, SERVER  # noqa: F401

import copy
import hashlib
import importlib.util
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

import improvement_sandbox as sandbox_mod
import mcp_client

if importlib.util.find_spec('improvement_skill_asset_broker'):
    from improvement_skill_asset_broker import SkillAssetBroker
else:
    SkillAssetBroker = None


CONTENT = '# Skill\r\nPreserve café and 日本語.\n\x00End\r\n'


def sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def manifest():
    public = {
        'version': 1,
        'objective': 'Report the authorized input accurately.',
        'output': {'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
        'criteria': [
            {
                'id': 'shape',
                'category': 'mandatory',
                'critical': True,
                'description': 'Return the value field.',
                'kind': 'json_keys',
                'config': {'path': 'answer.json', 'keys': ['value']},
            },
            {
                'id': 'accuracy',
                'category': 'business',
                'critical': True,
                'description': 'Reflect the authorized input.',
                'kind': 'independent_check',
            },
        ],
    }
    return {
        'version': 2,
        'brain_id': 'brain-a',
        'bundle_hash': sha('bundle'),
        'engine_config_hash': sha('engine'),
        'contract_hash': sha('contract'),
        'grant_hash': sha('grant'),
        'baseline_context': {
            'content': 'Owner rule',
            'hash': sha('Owner rule'),
            'coverage': 'complete',
        },
        'public_contract': {'content': public, 'hash': sandbox_mod._hash(public)},
        'effective_view': {
            'view_id': 'view-a',
            'view_hash': sha('view'),
            'binding_hash': sha('binding'),
        },
        'assets': [
            {
                'id': 'asset-a',
                'path': 'skills/report/SKILL.md',
                'hash': sha(CONTENT),
                'content': CONTENT,
            }
        ],
        'case': {'id': 'case-a', 'task': 'Report the authorized input', 'fixtures': []},
        'learning_origin': 'trial',
    }


def request(value):
    return {
        'view_id': value['effective_view']['view_id'],
        'view_hash': value['effective_view']['view_hash'],
        'asset_id': value['assets'][0]['id'],
        'content_hash': value['assets'][0]['hash'],
    }


class AbilityAssetBrokerTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            SkillAssetBroker, 'The immutable skill asset broker is not implemented'
        )
        self.value = manifest()
        self.args = request(self.value)
        self.input_hash = sandbox_mod._hash(self.value)

    def broker(self, **bindings):
        return SkillAssetBroker(
            self.value,
            **{'trial_id': 'trial-a', 'attempt': 2, 'input_hash': self.input_hash, **bindings},
        )

    def test_exact_materialized_bytes_and_all_host_bindings_are_returned(self):
        outcome = self.broker().read(self.args)
        self.assertEqual(outcome['status'], 'skill_asset_hit')
        self.assertEqual(outcome['content'].encode('utf-8'), CONTENT.encode('utf-8'))
        self.assertEqual(
            {
                lookup_key: outcome[lookup_key]
                for lookup_key in (
                    'trial_id',
                    'attempt',
                    'input_hash',
                    'effective_view',
                    'asset_id',
                    'content_hash',
                )
            },
            {
                'trial_id': 'trial-a',
                'attempt': 2,
                'input_hash': self.input_hash,
                'effective_view': self.value['effective_view'],
                'asset_id': 'asset-a',
                'content_hash': sha(CONTENT),
            },
        )
        self.assertRegex(outcome['observation_id'], r'^[A-Za-z0-9_-]{32,128}$')
        self.assertNotIn('path', outcome)

    def test_alien_view_asset_or_hash_returns_the_same_content_free_miss(self):
        mediator = self.broker()
        for lookup_key, alien in (
            ('view_id', 'view-b'),
            ('view_hash', sha('other view')),
            ('asset_id', 'asset-b'),
            ('content_hash', sha('other content')),
        ):
            with self.subTest(key=lookup_key):
                self.assertEqual(
                    mediator.read({**self.args, lookup_key: alien}),
                    {'status': 'skill_asset_miss', 'reason': 'skill_asset_miss'},
                )
        self.assertEqual(mediator.observations, ())

    def test_garbled_absent_additional_path_and_non_string_arguments_do_not_leak(self):
        mediator = self.broker()
        invalid = [
            None,
            [],
            'skills/report/SKILL.md',
            1,
            {},
            {**self.args, 'path': 'skills/report/SKILL.md'},
            {**self.args, 'url': 'https://live.invalid'},
            {**self.args, 'trial_id': 'trial-a'},
            {**self.args, 'asset_id': '../report'},
        ]
        for lookup_key in self.args:
            invalid.append(
                {
                    label: item_value
                    for label, item_value in self.args.items()
                    if label != lookup_key
                }
            )
            for item_value in (None, [], {}, 1, True, b'asset-a'):
                invalid.append({**self.args, lookup_key: item_value})
        for arguments in invalid:
            with self.subTest(args=arguments):
                self.assertEqual(
                    mediator.read(arguments),
                    {'status': 'skill_asset_miss', 'reason': 'skill_asset_miss'},
                )
        self.assertEqual(mediator.observations, ())

    def test_string_and_dict_subclasses_are_refused_without_coercion(self):
        class String(str):
            pass

        class Arguments(dict):
            pass

        mediator = self.broker()
        for arguments in (Arguments(self.args), {**self.args, 'asset_id': String('asset-a')}):
            self.assertEqual(mediator.read(arguments)['status'], 'skill_asset_miss')

    def test_constructor_validates_finished_manifest_before_serving_content(self):
        variants = []
        for lookup_key in ('baseline_context', 'public_contract', 'assets', 'case'):
            item_value = copy.deepcopy(self.value)
            if lookup_key in ('baseline_context', 'public_contract'):
                item_value[lookup_key]['hash'] = sha('tampered')
            elif lookup_key == 'assets':
                item_value[lookup_key][0]['content'] = 'Unpinned instructions'
            else:
                item_value[lookup_key]['private_checker'] = 'not public'
            variants.append(item_value)
        variants.extend((None, [], {**self.value, 'unexpected': 'field'}))
        for item_value in variants:
            with self.subTest(value=item_value), self.assertRaises(ValueError):
                SkillAssetBroker(
                    item_value,
                    trial_id='trial-a',
                    attempt=2,
                    input_hash=sandbox_mod._hash(item_value),
                )

    def test_legacy_and_unbound_agent_roles_are_refused(self):
        old_style = copy.deepcopy(self.value)
        old_style['version'] = 1
        old_style.pop('effective_view')
        unbound = copy.deepcopy(self.value)
        unbound['assets'][0]['path'] = 'agents/report.md'
        missing = copy.deepcopy(self.value)
        missing.pop('effective_view')
        for item_value in (old_style, unbound, missing):
            with self.subTest(value=item_value), self.assertRaises(ValueError):
                SkillAssetBroker(
                    item_value,
                    trial_id='trial-a',
                    attempt=2,
                    input_hash=sandbox_mod._hash(item_value),
                )

    def test_strict_trial_identity_attempt_and_normal_input_hash_are_required(self):
        for experiment in (None, '', '../trial', 'trial/a', 'trial.a', 'a' * 129, 1, True):
            with self.subTest(trial=experiment), self.assertRaises(ValueError):
                self.broker(trial_id=experiment)
        for try_no in (None, 0, -1, True, '2', 2.0, 1_000_001):
            with self.subTest(attempt=try_no), self.assertRaises(ValueError):
                self.broker(attempt=try_no)
        for input_hash in (None, self.input_hash.upper(), '', '0' * 64, 1):
            with self.subTest(input_hash=input_hash), self.assertRaises(ValueError):
                self.broker(input_hash=input_hash)
        altered = copy.deepcopy(self.value)
        altered['case']['task'] = 'A different authorized task'
        with self.assertRaises(ValueError):
            SkillAssetBroker(altered, trial_id='trial-a', attempt=2, input_hash=self.input_hash)

    def test_different_trials_and_attempts_keep_their_own_observation_binding(self):
        initial = self.broker().read(self.args)
        next_one = self.broker(trial_id='trial-b', attempt=3).read(self.args)
        self.assertEqual((initial['trial_id'], initial['attempt']), ('trial-a', 2))
        self.assertEqual((next_one['trial_id'], next_one['attempt']), ('trial-b', 3))
        self.assertNotEqual(initial['observation_id'], next_one['observation_id'])

    def test_mutating_constructor_input_request_and_returns_may_not_change_assets_or_history(self):
        mediator = self.broker()
        expected_request = dict(self.args)
        outcome = mediator.read(self.args)
        original_result = copy.deepcopy(outcome)
        self.value['assets'][0]['content'] = 'Replaced instructions'
        self.value['effective_view']['view_id'] = 'view-b'
        self.args.clear()
        outcome['content'] = 'Changed response'
        outcome['effective_view']['view_id'] = 'changed response view'
        history = mediator.observations
        history[0]['request']['asset_id'] = 'changed history request'
        history[0]['effective_view']['view_id'] = 'changed history view'
        history[0]['response_text'] = 'changed history response'
        kept = mediator.observations[0]
        self.assertEqual(kept['request'], expected_request)
        self.assertEqual(json.loads(kept['response_text']), original_result)
        self.assertEqual(kept['effective_view']['view_id'], 'view-a')
        self.assertEqual(mediator.read(expected_request)['content'], CONTENT)

    def test_observation_retains_exact_normal_request_response_and_raw_hash(self):
        mediator = self.broker()
        outcome = mediator.read(self.args)
        (sighting,) = mediator.observations
        expected_text = json.dumps(
            outcome, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
        )
        self.assertEqual(sighting['request'], self.args)
        self.assertEqual(sighting['response_text'], expected_text)
        self.assertEqual(sighting['response_hash'], sha(expected_text))
        for lookup_key in (
            'observation_id',
            'trial_id',
            'attempt',
            'input_hash',
            'effective_view',
            'asset_id',
            'content_hash',
        ):
            self.assertEqual(sighting[lookup_key], outcome[lookup_key])
        self.assertEqual(len(mediator.observations), 1)

    def test_parallel_and_recurring_reads_have_unique_unpredictable_observation_ids(self):
        mediator = self.broker()
        with ThreadPoolExecutor(max_workers=8) as runner_instance:
            outcomes = list(runner_instance.map(lambda _: mediator.read(self.args), range(48)))
        outcomes.append(mediator.read(self.args))
        identifiers = {outcome['observation_id'] for outcome in outcomes}
        self.assertEqual(len(identifiers), 49)
        self.assertEqual(
            {occurrence['observation_id'] for occurrence in mediator.observations}, identifiers
        )
        for outcome in outcomes:
            self.assertEqual(outcome['content'], CONTENT)
            self.assertRegex(outcome['observation_id'], r'^[A-Za-z0-9_-]{32,128}$')

    def test_constructor_hits_and_misses_do_not_read_files_or_dispatch_connectors(self):
        with ExitStack() as stack:
            for entrypoint in (
                'builtins.open',
                'pathlib.Path.open',
                'pathlib.Path.read_bytes',
                'pathlib.Path.read_text',
                'pathlib.Path.resolve',
                'socket.create_connection',
                'mcp_client.call_route',
                'mcp_client.SessionPool.call_tool',
            ):
                stack.enter_context(
                    patch(entrypoint, side_effect=AssertionError('External access forbidden'))
                )
            mediator = self.broker()
            self.assertEqual(mediator.read(self.args)['content'], CONTENT)
            self.assertEqual(
                mediator.read({**self.args, 'path': str(Path('skills/report/SKILL.md'))})['status'],
                'skill_asset_miss',
            )
            self.assertEqual(
                mediator.read({**self.args, 'asset_id': 'unavailable'})['status'],
                'skill_asset_miss',
            )


if __name__ == '__main__':
    unittest.main()
