"""Trial workspaces and the fixture broker stay sealed off from anything live.

A workspace is a scratch folder holding only pinned, public inputs; the fixture broker answers
reads from pinned snapshots and never falls back to a network call. Other test files build on
`SandboxTests` (its `setUp`, `root`, `workspaces` and `request()`), so those names stay.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib.util
import json
import os
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

# Point every state folder at a throwaway tree before the module under test is imported.
TEST_ROOT = Path(tempfile.mkdtemp(prefix='improvement-sandbox-'))
STATE_FOLDERS = (
    ('NAOTA_STATE_DIR', 'state'),
    ('BRAINS_DIR', 'brains'),
    ('OBSIDIAN_VAULT_PATH', 'vault'),
    ('BRAIN_PATH', 'brain'),
    ('SOURCES_PATH', 'sources'),
)
for variable, folder in STATE_FOLDERS:
    os.environ[variable] = str(TEST_ROOT / folder)

if importlib.util.find_spec('improvement_sandbox'):
    import improvement_sandbox as SB
else:
    SB = None

FIXTURE_TEXT = 'Authorized fixture\r\n'
OWNER_RULE = 'Keep the owner rule.'
FIXTURE_ARGS = {'snapshot_id': 'is_fixture'}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def pinned_fixture():
    """One authorized snapshot, hashed over its exact CRLF text."""
    source = dict(
        source_version='v1',
        data_period='2026-09',
        timezone='Asia/Ho_Chi_Minh',
        cutoff='2026-09-30T23:59:59+07:00',
        schema='text/plain',
    )
    return dict(
        snapshot_id='is_fixture', hash=sha(FIXTURE_TEXT), content=FIXTURE_TEXT, source=source
    )


def acceptance_contract():
    """The public half of the acceptance rules: what to return and how it is judged."""
    json_shape = dict(
        id='shape',
        category='mandatory',
        critical=True,
        description='Return JSON with the value field.',
        kind='json_keys',
        config={'path': 'answer.json', 'keys': ['value']},
    )
    accurate = dict(
        id='accuracy',
        category='business',
        critical=True,
        description='The value accurately reflects the authorized input.',
        kind='independent_check',
    )
    return dict(
        version=1,
        objective='Report the authorized fixture accurately.',
        output={'kind': 'text', 'path': 'answer.json', 'media_type': 'application/json'},
        criteria=[json_shape, accurate],
    )


def pinned_contract(content):
    return {'content': content, 'hash': SB._hash(content)}


def make_junction(link, target):
    """Link `link` to the folder `target`: a junction on Windows, a symlink elsewhere."""
    if os.name == 'nt':
        made = subprocess.run(
            ['cmd', '/c', 'mklink', '/J', str(link), str(target)], capture_output=True
        )
        return made
    link.symlink_to(target, target_is_directory=True)
    return None


class SandboxTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(
            SB, 'The isolated trial workspace and fixture boundary are not implemented'
        )
        self.root = Path(tempfile.mkdtemp(prefix='case-', dir=TEST_ROOT))
        self.workspaces = SB.TrialWorkspace(self.root / 'workspaces')

    def request(self):
        """A complete, valid trial request with one skill asset and one fixture."""
        skill_asset = dict(
            id='ir_skill',
            path='skills/report/SKILL.md',
            hash=sha('Skill body'),
            content='Skill body',
        )
        trial_case = dict(
            id='case-a', task='Report the authorized fixture', fixtures=[pinned_fixture()]
        )
        return dict(
            version=1,
            brain_id='brain-a',
            bundle_hash=sha('bundle'),
            engine_config_hash=sha('engine'),
            contract_hash=sha('contract'),
            grant_hash=sha('grant'),
            baseline_context=dict(content=OWNER_RULE, hash=sha(OWNER_RULE), coverage='complete'),
            public_contract=pinned_contract(acceptance_contract()),
            assets=[skill_asset],
            case=trial_case,
            learning_origin='trial',
        )

    def prepare(self, request, trial='trial-a', attempt=1):
        return self.workspaces.prepare(trial, attempt, request)

    def assertRefused(self, request, trial='trial-a'):
        with self.assertRaises(ValueError):
            self.prepare(request, trial)

    def new_broker(self):
        return SB.FixtureBroker([pinned_fixture()], sha('grant'))

    def test_public_contract_is_written_but_checker_secrets_are_refused(self):
        contract = acceptance_contract()
        request = self.request()
        request['public_contract'] = pinned_contract(contract)
        try:
            receipt = self.prepare(request, 'public-contract')
        except ValueError:
            receipt = None
        self.assertIsNotNone(
            receipt, 'The workspace does not materialize a public acceptance contract'
        )
        self.assertEqual(self.workspaces.validate(receipt)['public_contract']['content'], contract)

        # Checker-only material smuggled into the public half must be refused.
        for secret_key in ('evaluator', 'answer', 'checker_id'):
            leaky = acceptance_contract()
            leaky[secret_key] = 'private-evaluator-material'
            request = self.request()
            request['public_contract'] = pinned_contract(leaky)
            with self.subTest(private=secret_key):
                self.assertRefused(request, 'leaked-contract')

    def test_contract_changed_after_hashing_is_refused(self):
        contract = acceptance_contract()
        request = self.request()
        request['public_contract'] = pinned_contract(contract)
        contract['objective'] = 'Changed intent after pinning'
        self.assertRefused(request, 'changed-contract')

    def test_request_without_contract_is_refused(self):
        request = self.request()
        del request['public_contract']
        self.assertRefused(request, 'missing-contract')

    def test_broker_hits_only_on_exact_capability_args_version_and_grant(self):
        broker = self.new_broker()
        grant = sha('grant')
        hit = broker.read('fixture.read', FIXTURE_ARGS, 'v1', grant)
        self.assertEqual(hit['status'], 'fixture_hit')
        self.assertEqual(hit['content'], FIXTURE_TEXT)
        # Editing the returned copy must not reach the pinned snapshot.
        hit['content'] = 'Caller mutation'
        again = broker.read('fixture.read', FIXTURE_ARGS, 'v1', grant)
        self.assertEqual(again['content'], FIXTURE_TEXT)

        near_misses = (
            ('send_message', FIXTURE_ARGS, 'v1', grant),
            ('fixture.read', {'snapshot_id': '../outside'}, 'v1', grant),
            (
                'fixture.read',
                {'snapshot_id': 'is_fixture', 'url': 'https://live.invalid'},
                'v1',
                grant,
            ),
            ('fixture.read', FIXTURE_ARGS, 'v2', grant),
            ('fixture.read', FIXTURE_ARGS, 'v1', sha('revoked')),
        )
        no_network = AssertionError('Live fallback')
        for capability, args, version, grant_hash in near_misses:
            with (
                self.subTest(capability=capability, args=args),
                patch('socket.create_connection', side_effect=no_network),
            ):
                answer = broker.read(capability, args, version, grant_hash)
                self.assertEqual(answer['status'], 'fixture_miss')
        misses = [event for event in broker.events if event['status'] == 'fixture_miss']
        self.assertEqual(len(misses), 5)

    def test_broker_checks_fixture_hash_at_construction(self):
        tampered = pinned_fixture()
        tampered['content'] = 'Different source'
        with self.assertRaises(ValueError):
            SB.FixtureBroker([tampered], sha('grant'))

    def test_broker_inventory_is_a_detached_copy(self):
        broker = self.new_broker()
        inventory = broker.fixtures
        inventory['is_fixture']['content'] = 'Changed behind the receipt'
        inventory.clear()
        answer = broker.read('fixture.read', FIXTURE_ARGS, 'v1', sha('grant'))
        self.assertEqual(answer.get('content'), FIXTURE_TEXT)
        with self.assertRaises(AttributeError):
            broker.grant_hash = sha('different-grant')

    def test_each_trial_attempt_gets_its_own_pinned_folder(self):
        first = self.prepare(self.request())
        self.assertEqual(first, self.prepare(self.request()))
        other_trial = self.prepare(self.request(), 'trial-b')
        second_attempt = self.prepare(self.request(), attempt=2)
        folders = {first['path'], other_trial['path'], second_attempt['path']}
        self.assertEqual(len(folders), 3)

        written = json.loads(Path(first['input_path']).read_text(encoding='utf-8'))
        self.assertEqual(written['case']['fixtures'][0]['content'], FIXTURE_TEXT)
        self.assertNotIn('answer', written['case'])
        self.assertNotIn('checker', json.dumps(written))
        self.assertTrue(Path(first['output_root']).is_dir())
        if os.name != 'nt':
            self.assertEqual(Path(first['path']).stat().st_mode & 0o777, 0o700)

        # Cleaning one attempt leaves every other attempt in place.
        self.workspaces.cleanup('trial-a', 1)
        self.assertFalse(Path(first['path']).exists())
        self.assertTrue(Path(other_trial['path']).exists())
        self.assertTrue(Path(second_attempt['path']).exists())

    def test_answers_checkers_and_keys_never_reach_disk(self):
        hidden_case_fields = (
            ('answer', {'expected': 'private'}),
            ('evaluator_refs', ['private-checker']),
        )
        for field, value in hidden_case_fields:
            request = self.request()
            request['case'][field] = value
            with self.subTest(field=field):
                self.assertRefused(request)
        request = self.request()
        request['api_key'] = 'must-not-copy'
        self.assertRefused(request)
        self.assertFalse((self.root / 'workspaces').exists())

    def test_changed_request_or_edited_inputs_file_is_refused(self):
        receipt = self.prepare(self.request())
        edited = self.request()
        edited['case']['task'] = 'Changed task'
        self.assertRefused(edited)

        inputs_file = Path(receipt['input_path'])
        inputs_file.chmod(0o600)
        inputs_file.write_text('{}', encoding='utf-8')
        with self.assertRaises(ValueError):
            self.workspaces.validate(receipt)

    def test_credential_anywhere_in_the_inputs_blocks_preparation(self):
        token = 'Bearer syntheticCredential12345678'

        def plant_in_context(request):
            request['baseline_context'].update(content=token, hash=sha(token))

        def plant_in_asset(request):
            request['assets'][0].update(content=token, hash=sha(token))

        def plant_in_task(request):
            request['case']['task'] = token

        def plant_in_fixture(request):
            request['case']['fixtures'][0].update(content=token, hash=sha(token))

        spots = (
            ('context', plant_in_context),
            ('asset', plant_in_asset),
            ('task', plant_in_task),
            ('fixture', plant_in_fixture),
        )
        for location, plant in spots:
            request = self.request()
            plant(request)
            with (
                self.subTest(location=location),
                self.assertRaisesRegex(ValueError, 'insufficient_source'),
            ):
                self.prepare(request)
            self.assertFalse((self.root / 'workspaces').exists())

    def test_asset_path_and_hash_are_checked(self):
        unsafe_paths = (
            '../agents/owner.md',
            'C:relative.md',
            'skills/../agents/owner.md',
            'skills/CON/SKILL.md',
        )
        for asset_path in unsafe_paths:
            request = self.request()
            request['assets'][0]['path'] = asset_path
            with self.subTest(path=asset_path):
                self.assertRefused(request)
        request = self.request()
        request['assets'][0]['content'] = 'Unpinned instructions'
        self.assertRefused(request)

    def test_linked_workspace_root_never_reaches_outside(self):
        outside = self.root / 'outside'
        outside.mkdir()
        canary = outside / 'keep.txt'
        canary.write_text('Keep outside', encoding='utf-8')
        linked = self.root / 'workspaces'
        made = make_junction(linked, outside)
        if made is not None:
            self.assertEqual(made.returncode, 0, made.stderr)
        try:
            with self.assertRaises((ValueError, RuntimeError)):
                self.prepare(self.request())
            with self.assertRaises((ValueError, RuntimeError)):
                self.workspaces.cleanup('trial-a', 1)
            self.assertEqual(canary.read_text(), 'Keep outside')
        finally:
            if os.name == 'nt':
                linked.rmdir()
            else:
                linked.unlink()

    def test_worker_environment_strips_server_keys_and_turn_header(self):
        server_env = {
            'ANTHROPIC_API_KEY': 'server-secret',
            'OPENAI_API_KEY': 'other-secret',
            'X_NAOTA_TURN': 'owner-turn',
            'NAOTA_STATE_DIR': 'production-state',
            'ANTHROPIC_BASE_URL': 'https://production.invalid',
            'BETA_TRACING_ENDPOINT': 'https://logs.invalid',
        }
        with patch.dict(os.environ, server_env):
            child_env = SB.worker_environment(
                self.root / 'worker', auth_home=self.root / 'auth-home'
            )
        stripped = [name for name in server_env if name != 'NAOTA_STATE_DIR']
        for name in stripped:
            self.assertNotIn(name, child_env)
        self.assertNotIn('server-secret', json.dumps(child_env))
        self.assertEqual(child_env['ENABLE_TOOL_SEARCH'], 'false')
        self.assertNotEqual(child_env['NAOTA_STATE_DIR'], 'production-state')
        self.assertEqual(child_env['HOME'], str(self.root / 'auth-home'))

    def test_racing_prepares_agree_on_one_receipt(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            pending = [
                pool.submit(self.workspaces.prepare, 'same-trial', 1, self.request()),
                pool.submit(self.workspaces.prepare, 'same-trial', 1, self.request()),
            ]
            first, second = (job.result(timeout=20) for job in pending)
        self.assertEqual(first, second)
        self.assertEqual(self.workspaces.validate(first), self.request())

    def test_cleanup_stops_at_a_link_into_another_attempt(self):
        mine = self.prepare(self.request())
        neighbour = self.prepare(self.request(), 'trial-b')
        canary = Path(neighbour['output_root']) / 'keep.txt'
        canary.write_text('Other attempt', encoding='utf-8')
        made = make_junction(Path(mine['output_root']) / 'external', neighbour['output_root'])
        if made is not None:
            self.assertEqual(made.returncode, 0, made.stderr)
        self.workspaces.cleanup('trial-a', 1)
        self.assertEqual(canary.read_text(), 'Other attempt')
        self.workspaces.validate(neighbour)


if __name__ == '__main__':
    unittest.main()
