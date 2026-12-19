"""Wire-format consistency of the startup3 qualification envelope.

Engineering checks only: no authority, no filesystem and no native call. ``startup``
and ``digest`` are imported by other suites, so both keep their names and output.
"""

from _paths import ROOT, SERVER  # noqa: F401

import hashlib
import importlib
import importlib.util
import unittest

import test_improvement_native_protocol as P
import test_improvement_native_sdk as N
from improvement_qualification_environment import dummy_environment

ENDPOINT = 'http://127.0.0.1:15432'
FIXTURE_HOME = r'C:\private\homes\fixture'
PRIVATE_BRAIN = r'C:\private\brain'


def digest(value):
    return hashlib.sha256(P.canonical(value)).hexdigest()


def _scope(pin):
    return {
        'version': 1,
        'domain': 'qualification',
        'account_ready': False,
        'run_nonce': '9' * 64,
        'root': r'C:\private',
        'brain_id': PRIVATE_BRAIN,
        'pin_hash': digest(pin),
        'release_fingerprint': '8' * 64,
        'review_hash': '7' * 64,
        'endpoint': ENDPOINT,
        'maximum_queries': 4,
        'created_at': 1000.0,
        'deadline_at': 1300.0,
    }


def _attempt_link(kind, request, pin, run_hash):
    """Join data tying this qualification run to one trial or operation attempt."""
    receipt = request['receipt']
    subject = receipt[kind + '_id']
    mirror = 'improvement_' + kind + ':' + subject
    return {
        'version': 1,
        'domain': 'qualification',
        'run_hash': run_hash,
        'brain_id': PRIVATE_BRAIN,
        'kind': kind,
        'subject_id': subject,
        'attempt': receipt['attempt'],
        'request_hash': '6' * 64,
        'workspace_hash': digest(receipt),
        'materialization_hash': receipt['input_hash'],
        'engine_config_hash': digest(pin),
        'capability_hash': request['capability_hash'],
        'call_id': 1,
        'call_binding': {
            'brain_id': PRIVATE_BRAIN,
            'purpose': 'improve_probe' if kind == 'trial' else receipt['purpose'],
            'context_ref': 'improvement:fixture-experiment',
            'mirror_ref': mirror,
            'reason_ref': mirror + ':attempt:1',
            'attempt': 1,
        },
    }


def startup(kind='trial'):
    envelope = P.startup(kind)
    envelope.update(version=3, type='startup3')
    pin = N.pin()
    pin['profile_version'] = 'claude-owned-images-v3'
    envelope['request']['config_pin'] = pin
    environment = envelope['environment']
    environment.update(
        HOME=FIXTURE_HOME,
        USERPROFILE=FIXTURE_HOME,
        APPDATA=FIXTURE_HOME + r'\AppData\Roaming',
        LOCALAPPDATA=FIXTURE_HOME + r'\AppData\Local',
    )
    envelope['environment'] = dummy_environment(environment, endpoint=ENDPOINT)
    scope = _scope(pin)
    run_hash = digest(scope)
    link = None if kind == 'preflight' else _attempt_link(kind, envelope['request'], pin, run_hash)
    envelope['qualification'] = {
        'version': 1,
        'run_hash': run_hash,
        'scope': scope,
        'environment_hash': digest(envelope['environment']),
        'attempt_link': link,
    }
    return envelope


SCOPE_FORGERIES = (
    ('domain', 'production'),
    ('account_ready', True),
    ('maximum_queries', True),
    ('maximum_queries', 33),
    ('created_at', float('inf')),
    ('deadline_at', 1000.0),
    ('deadline_at', 4601.0),
    ('pin_hash', 'f' * 64),
    ('root', r'C:\private\..\foreign'),
)
ENVIRONMENT_FORGERIES = (
    ('ANTHROPIC_API_KEY', 'real-host-key'),
    ('ANTHROPIC_BASE_URL', 'http://localhost:15432'),
    ('ANTHROPIC_BASE_URL', 'http://127.0.0.1:15433'),
    ('HTTPS_PROXY', 'http://127.0.0.1:8888'),
    ('HOME', r'C:\outside'),
    ('HOME', r'C:\private\..\outside'),
    ('USERPROFILE', r'C:\outside'),
    ('APPDATA', r'C:\outside'),
    ('TEMP', r'C:\outside'),
)
LINK_FORGERIES = {
    'run_hash': 'f' * 64,
    'brain_id': 'foreign',
    'kind': 'operation',
    'subject_id': 'foreign',
    'attempt': 2,
    'workspace_hash': 'f' * 64,
    'materialization_hash': 'f' * 64,
    'engine_config_hash': 'f' * 64,
    'capability_hash': 'f' * 64,
    'call_id': True,
    'request_hash': 'bad',
}
CALL_FORGERIES = (
    ('brain_id', 'foreign'),
    ('purpose', 'improve_propose'),
    ('attempt', True),
    ('mirror_ref', 'foreign'),
    ('reason_ref', 'foreign'),
    ('context_ref', 'unscoped'),
)


def _forge_presence(envelope, change):
    """Apply one of the "looks present but is wrong" edits by name."""
    if change in ('run_hash', 'environment_hash'):
        envelope['qualification'][change] = 'f' * 64
    elif change == 'image_nonce':
        images = envelope['images']
        images[1]['nonce'] = images[0]['nonce']
    elif change == 'image_order':
        envelope['images'].reverse()
    elif change == 'workspace':
        envelope['request']['receipt']['path'] = r'C:\outside'
    else:
        envelope['request']['config_pin']['model'] = 'foreign-model'


class QualificationProtocolTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.find_spec('improvement_qualification_protocol')
        self.assertIsNotNone(spec, 'explicit startup3 grammar missing')
        self.protocol = importlib.import_module('improvement_qualification_protocol')

    def validate(self, value):
        return self.protocol.validate_startup3(value)

    def assert_invalid(self, value):
        with self.assertRaises(ValueError):
            self.validate(value)

    def test_all_three_kinds_roundtrip_defensively_with_same_actual_channel_binding_shape(self):
        protocol = self.protocol
        for kind in ('trial', 'operation', 'preflight'):
            with self.subTest(kind=kind):
                envelope = startup(kind)
                parsed = self.validate(envelope)
                self.assertEqual(parsed, envelope)
                # The parsed copy is detached from the input.
                parsed['qualification']['scope']['domain'] = 'caller-mutation'
                self.assertNotEqual(parsed, envelope)
                wire = protocol.encode_startup3(envelope)
                self.assertEqual(protocol.decode_startup3(wire), envelope)
                expected_binding = P.protocol.worker_binding(P.startup(kind))
                self.assertEqual(protocol.worker_binding3(envelope), expected_binding)
                with self.assertRaises(ValueError):
                    protocol.decode_startup3(wire + wire)

    def test_default_startup2_still_refuses_even_well_formed_engineering_envelope(self):
        envelope = startup()
        with self.assertRaises(ValueError):
            P.protocol.validate_startup2(envelope)
        # Dressed down to look like startup2 it is still refused.
        envelope.update(version=2, type='startup2')
        del envelope['qualification']
        with self.assertRaises(ValueError):
            P.protocol.validate_startup2(envelope)

    def test_rehashed_scope_cannot_claim_account_or_foreign_pin_or_open_bounds(self):
        for name, change in SCOPE_FORGERIES:
            with self.subTest(name=name, change=change):
                envelope = startup()
                qualification = envelope['qualification']
                qualification['scope'][name] = change
                # An infinite timestamp cannot be hashed canonically, so it is left unhashed.
                if change != float('inf'):
                    qualification['run_hash'] = digest(qualification['scope'])
                self.assert_invalid(envelope)

    def test_rehashed_environment_cannot_supply_real_auth_foreign_endpoint_or_home(self):
        for name, change in ENVIRONMENT_FORGERIES:
            with self.subTest(name=name, change=change):
                envelope = startup()
                envelope['environment'][name] = change
                envelope['qualification']['environment_hash'] = digest(envelope['environment'])
                self.assert_invalid(envelope)

    def test_query_requires_exact_run_kind_receipt_config_capability_and_actual_call_join_data(
        self,
    ):
        for field, change in LINK_FORGERIES.items():
            with self.subTest(field=field):
                envelope = startup()
                envelope['qualification']['attempt_link'][field] = change
                self.assert_invalid(envelope)
        for field, change in CALL_FORGERIES:
            with self.subTest(call_field=field):
                envelope = startup()
                envelope['qualification']['attempt_link']['call_binding'][field] = change
                self.assert_invalid(envelope)

    def test_missing_extra_oversize_and_preflight_attempt_links_refuse(self):
        for key in ('scope', 'run_hash', 'environment_hash', 'attempt_link'):
            envelope = startup()
            del envelope['qualification'][key]
            with self.subTest(key=key):
                self.assert_invalid(envelope)
        for level in ('envelope', 'qualification', 'link'):
            envelope = startup()
            qualification = envelope['qualification']
            target = {
                'envelope': envelope,
                'qualification': qualification,
                'link': qualification['attempt_link'],
            }[level]
            target['extra'] = True
            with self.subTest(level=level):
                self.assert_invalid(envelope)
        unlinked = startup()
        unlinked['qualification']['attempt_link'] = None
        self.assert_invalid(unlinked)
        # A preflight must not carry an attempt link borrowed from a trial.
        preflight = startup('preflight')
        preflight['qualification']['attempt_link'] = startup()['qualification']['attempt_link']
        self.assert_invalid(preflight)
        pathless = startup()
        del pathless['request']['receipt']['path']
        self.assert_invalid(pathless)
        with self.assertRaises(ValueError):
            self.protocol.decode_startup3(b'x' * (P.protocol.MAX_PRIVATE_BYTES + 1))

    def test_run_environment_hashes_and_ordered_image_nonces_cannot_be_forged_by_presence(self):
        edits = ('run_hash', 'environment_hash', 'image_nonce', 'image_order', 'workspace', 'pin')
        for change in edits:
            with self.subTest(change=change):
                envelope = startup()
                _forge_presence(envelope, change)
                self.assert_invalid(envelope)


if __name__ == '__main__':
    unittest.main()
