"""The owner's improvement metadata routes.

They start lazily and stay apart from engines, live brains and server startup: reading status
never creates or migrates a store.
"""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

TEST_ROOT = Path(tempfile.mkdtemp(prefix='imp-api-'))
ISOLATED_PATHS = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'BRAIN_PATH': 'brain',
    'SOURCES_PATH': 'sources',
}
for variable, folder in ISOLATED_PATHS.items():
    os.environ[variable] = str(TEST_ROOT / folder)
DEFAULT_BRAIN = TEST_ROOT / 'brains' / 'Brain Default'
DEFAULT_BRAIN.mkdir(parents=True)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import resonance_store as RS  # noqa: E402
from improvement_blobs import RevisionBlobs  # noqa: E402
from improvement_store import ImprovementStore, read_existing  # noqa: E402

if importlib.util.find_spec('improvement_api'):
    import improvement_api as IA
else:
    IA = None

OWNER_COOKIE = {'naota_session': 'owner-cookie'}


def policy_update(mode, version, key):
    return {'mode': mode, 'expected_version': version, 'event_key': key}


class ImprovementApiTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(IA, 'Owner improvement routes are not implemented')
        self.root = Path(tempfile.mkdtemp(prefix='case-', dir=TEST_ROOT))
        self.brain = self.root / 'brain'
        self.other = self.root / 'other'
        self.brain.mkdir()
        self.other.mkdir()
        skill_file = self.brain / 'skills' / 'report' / 'SKILL.md'
        skill_file.parent.mkdir(parents=True)
        skill_file.write_text('---\nname: Report\n---\nOwner body\n', encoding='utf-8')
        self.database = self.root / 'resonance.sqlite3'
        self.wrapper = None
        self.store_calls = 0
        known_brains = {'brain': str(self.brain), 'other': str(self.other)}

        def read_store():
            return read_existing(self.database, RevisionBlobs(self.root / 'assets'))

        def write_store():
            # Count every request for the writable store; it is built only once.
            self.store_calls += 1
            if self.wrapper is None:
                self.wrapper = ImprovementStore(
                    RS.GoalStore(self.database), RevisionBlobs(self.root / 'assets')
                )
            return self.wrapper

        def resolve_brain(value):
            if value in known_brains:
                return known_brains[value]
            raise ValueError('unknown_brain')

        app = FastAPI()
        IA.register(app, IA.ImprovementApiDeps(read_store, write_store, resolve_brain))
        self.client = TestClient(app)

    def capture(self, **updates):
        return self.client.post(
            '/improvement-targets/capture',
            json={'kind': 'skill', 'slug': 'report', 'event_key': 'capture-api-0001', **updates},
        )

    def targets(self):
        return self.client.get('/improvement-targets').json()['targets']

    def put_policy(self, body, **params):
        return self.client.put('/improvement-policy', json=body, **params)

    def test_get_default_and_targets_creates_no_state(self):
        reply = self.client.get('/improvement-policy')
        self.assertEqual(reply.status_code, 200)
        body = reply.json()
        self.assertEqual(body['policy'], {'mode': 'suggest', 'version': 0})
        self.assertFalse(body['capabilities']['trial'])
        self.assertFalse(body['capabilities']['activation'])
        self.assertEqual(self.targets(), [])
        # Plain reads neither asked for the writable store nor created the database file.
        self.assertEqual(self.store_calls, 0)
        self.assertFalse(self.database.exists())

    def test_capture_history_and_repeated_request_are_safe(self):
        reply = self.capture()
        self.assertEqual(reply.status_code, 200, reply.text)
        captured = reply.json()['capture']
        self.assertEqual(captured, self.capture().json()['capture'])
        revisions_url = f'/improvement-targets/{captured["target_id"]}/revisions'
        reply = self.client.get(revisions_url)
        self.assertEqual(reply.status_code, 200)
        self.assertEqual(len(reply.json()['revisions']), 1)
        # History lists metadata only: no skill text, no encrypted blob names.
        self.assertNotIn('Owner body', reply.text)
        self.assertNotIn('.enc', reply.text)
        cross_brain = self.client.get(revisions_url, params={'brain': 'other'})
        self.assertEqual(cross_brain.status_code, 404)

    def test_payload_cannot_claim_actor_or_protected_source_fields(self):
        forged_fields = (
            {'actor': 'owner'},
            {'source_hash': 'fake'},
            {'brain': 'other'},
            {'ownership': 'user_managed'},
        )
        for extra in forged_fields:
            with self.subTest(extra=extra):
                self.assertEqual(self.capture(**extra).status_code, 422)
        self.assertEqual(self.store_calls, 0)

    def test_off_and_unsupported_policy_do_not_run_or_capture(self):
        reply = self.put_policy(policy_update('off', 0, 'policy-off-0001'))
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(self.capture().status_code, 403)
        trial = self.put_policy(policy_update('trial', 1, 'policy-trial-0001'))
        self.assertEqual(trial.status_code, 422)
        self.assertEqual(self.targets(), [])

    def test_stale_generation_and_unknown_brain_do_not_mutate_default(self):
        captured = self.capture().json()['capture']
        stale = self.client.post(
            f'/improvement-targets/{captured["target_id"]}/retire',
            json={'expected_generation': 42, 'event_key': 'retire-stale-0001'},
        )
        self.assertEqual(stale.status_code, 409)
        missing = {'params': {'brain': 'missing'}}
        self.assertEqual(self.client.get('/improvement-policy', **missing).status_code, 404)
        wrong_brain = self.put_policy(policy_update('off', 0, 'wrong-brain-0001'), **missing)
        self.assertEqual(wrong_brain.status_code, 404)
        self.assertEqual(self.client.get('/improvement-policy').json()['policy']['mode'], 'suggest')

    def test_retire_is_explicit_and_idempotent(self):
        captured = self.capture().json()['capture']
        retire_url = f'/improvement-targets/{captured["target_id"]}/retire'
        body = {'expected_generation': 1, 'event_key': 'retire-api-0001'}
        reply = self.client.post(retire_url, json=body)
        self.assertEqual(reply.status_code, 200, reply.text)
        self.assertEqual(reply.json(), self.client.post(retire_url, json=body).json())
        self.assertEqual(self.targets(), [])


class MainSecurityTests(unittest.TestCase):
    def owner_session(self, main):
        """Patch the real app so the gate is on and any session cookie is valid."""
        return (
            patch.object(main.cfgmod, 'gate_active', return_value=True),
            patch.object(main.cfgmod, 'valid_session', return_value=True),
        )

    def test_installed_status_reads_never_initialize_the_runtime_store(self):
        import main

        state = Path(tempfile.mkdtemp(prefix='installed-', dir=TEST_ROOT))
        wrapper = ImprovementStore(
            RS.GoalStore(state / 'resonance.sqlite3'), RevisionBlobs(state / 'improvement')
        )
        principal = RS.Principal('owner', 'owner', str(DEFAULT_BRAIN.resolve()))
        wrapper.set_policy(principal, 'off', expected_version=0, event_key='installed-policy')
        gate_on, session_ok = self.owner_session(main)
        with (
            patch.object(main.cfgmod, 'STATE_DIR', state),
            patch.object(
                main,
                '_resonance_store',
                side_effect=AssertionError('Status initialized runtime store'),
            ),
            gate_on,
            session_ok,
        ):
            client = TestClient(main.app, base_url='http://testserver')
            reply = client.get('/improvement-policy', cookies=OWNER_COOKIE)
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json()['policy'], {'mode': 'off', 'version': 1})
            listed = client.get('/improvement-targets', cookies=OWNER_COOKIE).json()['targets']
            self.assertEqual(listed, [])

    def test_real_status_does_not_migrate_an_existing_legacy_database(self):
        self.assertIsNotNone(IA)
        import main

        state = Path(tempfile.mkdtemp(prefix='legacy-', dir=TEST_ROOT))
        database = state / 'resonance.sqlite3'
        with sqlite3.connect(database) as connection:
            connection.execute('CREATE TABLE legacy_marker(value TEXT)')
        gate_on, session_ok = self.owner_session(main)
        with (
            patch.object(main.cfgmod, 'STATE_DIR', state),
            patch.object(RS, 'STATE_DIR', state),
            patch.object(main, '_RESONANCE_STORE', None),
            gate_on,
            session_ok,
        ):
            client = TestClient(main.app, base_url='http://testserver')
            reply = client.get('/improvement-policy', cookies=OWNER_COOKIE)
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json()['policy'], {'mode': 'suggest', 'version': 0})
        with sqlite3.connect(database) as connection:
            tables = [
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            ]
        self.assertEqual(
            tables, ['legacy_marker'], 'A metadata status read must not run GoalStore migrations'
        )

    def test_real_main_keeps_auth_and_csrf_gates_on_new_routes(self):
        self.assertIsNotNone(IA, 'Improvement routes must exist before checking main wiring')
        import main

        client = TestClient(main.app, base_url='http://testserver')
        with (
            patch.object(main.cfgmod, 'gate_active', return_value=True),
            patch.object(
                main.cfgmod, 'valid_session', side_effect=lambda value: value == 'owner-cookie'
            ),
            patch.object(main, '_token_ok', return_value=False),
        ):
            # No cookie at all.
            self.assertEqual(client.get('/improvement-policy').status_code, 401)
            # The owner's cookie on a write from a foreign origin.
            cross_site = client.put(
                '/improvement-policy',
                headers={'origin': 'https://foreign.example'},
                cookies=OWNER_COOKIE,
                json=policy_update('off', 0, 'csrf-rejected-0001'),
            )
            self.assertEqual(cross_site.status_code, 403)
            reply = client.get('/improvement-policy', cookies=OWNER_COOKIE)
            self.assertEqual(reply.status_code, 200, reply.text)
            unknown_brain = client.get(
                '/improvement-policy',
                params={'brain': str(TEST_ROOT / 'missing')},
                cookies=OWNER_COOKIE,
            )
            self.assertEqual(unknown_brain.status_code, 404)


if __name__ == '__main__':
    unittest.main()
