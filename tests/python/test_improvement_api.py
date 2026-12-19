"""The owner's improvement metadata routes load lazily and stay apart from engines, live brains
and server startup."""

from _paths import ROOT, SERVER  # noqa: F401

import importlib.util
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRATCH = Path(tempfile.mkdtemp(prefix='imp-api-'))
ENVIRONMENT = {
    'NAOTA_STATE_DIR': 'state',
    'BRAINS_DIR': 'brains',
    'OBSIDIAN_VAULT_PATH': 'vault',
    'BRAIN_PATH': 'brain',
    'SOURCES_PATH': 'sources',
}
for variable, folder in ENVIRONMENT.items():
    os.environ[variable] = str(SCRATCH / folder)
DEFAULT_BRAIN = SCRATCH / 'brains' / 'Brain Default'
DEFAULT_BRAIN.mkdir(parents=True)

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
import resonance_store  # noqa: E402
from improvement_blobs import RevisionBlobs  # noqa: E402
from improvement_store import ImprovementStore, read_existing  # noqa: E402

improvement_api = None
if importlib.util.find_spec('improvement_api'):
    import improvement_api

OWNER_COOKIE = {'naota_session': 'owner-cookie'}


class ImprovementApiTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(improvement_api, 'Owner improvement routes are not implemented')
        self.case_dir = Path(tempfile.mkdtemp(prefix='case-', dir=SCRATCH))
        self.brain = self.case_dir / 'brain'
        self.other_brain = self.case_dir / 'other'
        for folder in (self.brain, self.other_brain):
            folder.mkdir()
        skill = self.brain / 'skills' / 'report' / 'SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('---\nname: Report\n---\nOwner body\n', encoding='utf-8')
        self.database = self.case_dir / 'resonance.sqlite3'
        self.writable = None
        self.store_calls = 0

        blobs_dir = self.case_dir / 'assets'

        def open_for_reading():
            return read_existing(self.database, RevisionBlobs(blobs_dir))

        def open_for_writing():
            self.store_calls += 1
            if self.writable is None:
                goals = resonance_store.GoalStore(self.database)
                self.writable = ImprovementStore(goals, RevisionBlobs(blobs_dir))
            return self.writable

        known_brains = {'brain': self.brain, 'other': self.other_brain}

        def resolve_brain(name):
            if name not in known_brains:
                raise ValueError('unknown_brain')
            return str(known_brains[name])

        app = FastAPI()
        deps = improvement_api.ImprovementApiDeps(open_for_reading, open_for_writing, resolve_brain)
        improvement_api.register(app, deps)
        self.client = TestClient(app)

    def capture(self, **extra):
        body = {'kind': 'skill', 'slug': 'report', 'event_key': 'capture-api-0001'}
        body.update(extra)
        return self.client.post('/improvement-targets/capture', json=body)

    def put_policy(self, mode, version, event_key, **kwargs):
        body = {'mode': mode, 'expected_version': version, 'event_key': event_key}
        return self.client.put('/improvement-policy', json=body, **kwargs)

    def listed_targets(self):
        return self.client.get('/improvement-targets').json()['targets']

    def test_get_default_and_targets_creates_no_state(self):
        reply = self.client.get('/improvement-policy')
        self.assertEqual(reply.status_code, 200)
        body = reply.json()
        self.assertEqual(body['policy'], {'mode': 'suggest', 'version': 0})
        self.assertFalse(body['capabilities']['trial'])
        self.assertFalse(body['capabilities']['activation'])
        self.assertEqual(self.listed_targets(), [])
        self.assertEqual(self.store_calls, 0)
        self.assertFalse(self.database.exists())

    def test_capture_history_and_repeated_request_are_safe(self):
        first = self.capture()
        self.assertEqual(first.status_code, 200, first.text)
        captured = first.json()['capture']
        self.assertEqual(captured, self.capture().json()['capture'])
        revisions_url = f'/improvement-targets/{captured["target_id"]}/revisions'
        history = self.client.get(revisions_url)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.json()['revisions']), 1)
        self.assertNotIn('Owner body', history.text)
        self.assertNotIn('.enc', history.text)
        from_other_brain = self.client.get(revisions_url, params={'brain': 'other'})
        self.assertEqual(from_other_brain.status_code, 404)

    def test_payload_cannot_claim_actor_or_protected_source_fields(self):
        forged_fields = (
            {'actor': 'owner'},
            {'source_hash': 'fake'},
            {'brain': 'other'},
            {'ownership': 'user_managed'},
        )
        for forged in forged_fields:
            with self.subTest(extra=forged):
                self.assertEqual(self.capture(**forged).status_code, 422)
        self.assertEqual(self.store_calls, 0)

    def test_off_and_unsupported_policy_do_not_run_or_capture(self):
        turned_off = self.put_policy('off', 0, 'policy-off-0001')
        self.assertEqual(turned_off.status_code, 200, turned_off.text)
        self.assertEqual(self.capture().status_code, 403)
        trial = self.put_policy('trial', 1, 'policy-trial-0001')
        self.assertEqual(trial.status_code, 422)
        self.assertEqual(self.listed_targets(), [])

    def test_stale_generation_and_unknown_brain_do_not_mutate_default(self):
        captured = self.capture().json()['capture']
        stale = self.client.post(
            f'/improvement-targets/{captured["target_id"]}/retire',
            json={'expected_generation': 42, 'event_key': 'retire-stale-0001'},
        )
        self.assertEqual(stale.status_code, 409)
        missing_read = self.client.get('/improvement-policy', params={'brain': 'missing'})
        self.assertEqual(missing_read.status_code, 404)
        missing_write = self.put_policy('off', 0, 'wrong-brain-0001', params={'brain': 'missing'})
        self.assertEqual(missing_write.status_code, 404)
        self.assertEqual(self.client.get('/improvement-policy').json()['policy']['mode'], 'suggest')

    def test_retire_is_explicit_and_idempotent(self):
        captured = self.capture().json()['capture']
        retire_url = f'/improvement-targets/{captured["target_id"]}/retire'
        body = {'expected_generation': 1, 'event_key': 'retire-api-0001'}
        first = self.client.post(retire_url, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json(), self.client.post(retire_url, json=body).json())
        self.assertEqual(self.listed_targets(), [])


def signed_in_owner(main):
    """Patches that make the real app's login gate accept OWNER_COOKIE."""
    return (
        patch.object(main.cfgmod, 'gate_active', return_value=True),
        patch.object(main.cfgmod, 'valid_session', return_value=True),
    )


class MainSecurityTests(unittest.TestCase):
    def test_installed_status_reads_never_initialize_the_runtime_store(self):
        import main

        state_dir = Path(tempfile.mkdtemp(prefix='installed-', dir=SCRATCH))
        installed = ImprovementStore(
            resonance_store.GoalStore(state_dir / 'resonance.sqlite3'),
            RevisionBlobs(state_dir / 'improvement'),
        )
        owner = resonance_store.Principal('owner', 'owner', str(DEFAULT_BRAIN.resolve()))
        installed.set_policy(owner, 'off', expected_version=0, event_key='installed-policy')
        gate_open, session_ok = signed_in_owner(main)
        refuse_runtime = AssertionError('Status initialized runtime store')
        with (
            patch.object(main.cfgmod, 'STATE_DIR', state_dir),
            patch.object(main, '_resonance_store', side_effect=refuse_runtime),
            gate_open,
            session_ok,
        ):
            client = TestClient(main.app, base_url='http://testserver')
            reply = client.get('/improvement-policy', cookies=OWNER_COOKIE)
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json()['policy'], {'mode': 'off', 'version': 1})
            targets = client.get('/improvement-targets', cookies=OWNER_COOKIE).json()['targets']
            self.assertEqual(targets, [])

    def test_real_status_does_not_migrate_an_existing_legacy_database(self):
        self.assertIsNotNone(improvement_api)
        import main

        state_dir = Path(tempfile.mkdtemp(prefix='legacy-', dir=SCRATCH))
        legacy_db = state_dir / 'resonance.sqlite3'
        with sqlite3.connect(legacy_db) as connection:
            connection.execute('CREATE TABLE legacy_marker(value TEXT)')
        gate_open, session_ok = signed_in_owner(main)
        with (
            patch.object(main.cfgmod, 'STATE_DIR', state_dir),
            patch.object(resonance_store, 'STATE_DIR', state_dir),
            patch.object(main, '_RESONANCE_STORE', None),
            gate_open,
            session_ok,
        ):
            client = TestClient(main.app, base_url='http://testserver')
            reply = client.get('/improvement-policy', cookies=OWNER_COOKIE)
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json()['policy'], {'mode': 'suggest', 'version': 0})
        with sqlite3.connect(legacy_db) as connection:
            query = "SELECT name FROM sqlite_master WHERE type='table'"
            tables = [row[0] for row in connection.execute(query)]
        self.assertEqual(
            tables, ['legacy_marker'], 'A metadata status read must not run GoalStore migrations'
        )

    def test_real_main_keeps_auth_and_csrf_gates_on_new_routes(self):
        self.assertIsNotNone(
            improvement_api, 'Improvement routes must exist before checking main wiring'
        )
        import main

        client = TestClient(main.app, base_url='http://testserver')
        with (
            patch.object(main.cfgmod, 'gate_active', return_value=True),
            patch.object(
                main.cfgmod, 'valid_session', side_effect=lambda cookie: cookie == 'owner-cookie'
            ),
            patch.object(main, '_token_ok', return_value=False),
        ):
            anonymous = client.get('/improvement-policy')
            self.assertEqual(anonymous.status_code, 401)
            cross_site = client.put(
                '/improvement-policy',
                headers={'origin': 'https://foreign.example'},
                cookies=OWNER_COOKIE,
                json={'mode': 'off', 'expected_version': 0, 'event_key': 'csrf-rejected-0001'},
            )
            self.assertEqual(cross_site.status_code, 403)
            owner = client.get('/improvement-policy', cookies=OWNER_COOKIE)
            self.assertEqual(owner.status_code, 200, owner.text)
            unknown_brain = client.get(
                '/improvement-policy',
                params={'brain': str(SCRATCH / 'missing')},
                cookies=OWNER_COOKIE,
            )
            self.assertEqual(unknown_brain.status_code, 404)


if __name__ == '__main__':
    unittest.main()
