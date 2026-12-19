"""Grammar of the private worker wire, tested with the standard library alone.

The protocol module is loaded straight from its file so no other NAOTA module is imported, and
nothing here touches the network, the environment or a native process.
"""

import base64
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import unittest


def load_protocol():
    """Execute server/improvement_native_protocol.py in isolation, or None if it is missing."""
    location = Path(__file__).resolve().parents[2] / 'server' / 'improvement_native_protocol.py'
    if not location.exists():
        return None
    module_spec = importlib.util.spec_from_file_location('native_protocol_under_test', location)
    loaded = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(loaded)
    return loaded


protocol = load_protocol()

HASH = 'a' * 64
SHARE = base64.b64encode(b'inert-share-not-a-real-socket').decode('ascii')
PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
PRIVATE_DIR = r'C:\private'
WORKER_PID = 123
WORKER_BIRTH = 456
FRAME_LIMIT = 8 * 1024 * 1024

# Every location variable the worker inherits; all point at the same private folder.
LOCATION_VARIABLES = (
    'PATH',
    'HOME',
    'USERPROFILE',
    'TEMP',
    'TMP',
    'NAOTA_STATE_DIR',
    'BRAINS_DIR',
    'OBSIDIAN_VAULT_PATH',
    'BRAIN_PATH',
    'SOURCES_PATH',
    'APPDATA',
    'LOCALAPPDATA',
)
# Switches that keep the child quiet and offline apart from the query itself.
HARDENING_VARIABLES = dict(
    ENABLE_TOOL_SEARCH='false',
    DISABLE_TELEMETRY='1',
    DISABLE_ERROR_REPORTING='1',
    DISABLE_NON_ESSENTIAL_MODEL_CALLS='1',
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC='1',
    PYTHONIOENCODING='utf-8',
)
RECEIPT_IDENTITY = {
    'trial': dict(trial_id='trial-a', attempt=1, input_hash=HASH),
    'operation': dict(
        operation_id='operation-a',
        attempt=1,
        role='improver',
        purpose='improve_propose',
        input_hash=HASH,
    ),
}


def canonical(value):
    """The one byte form the protocol accepts: sorted keys, compact, UTF-8, no NaN."""
    text = json.dumps(
        value,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=False,
        allow_nan=False,
    )
    return text.encode('utf-8')


def startup(kind='trial'):
    """A valid startup2 message for 'trial', 'operation' or 'preflight'."""
    environment = dict.fromkeys(LOCATION_VARIABLES, PRIVATE_DIR)
    environment.update(HARDENING_VARIABLES)

    request = {'version': 1, 'config_pin': {'fixture': 'no credentials'}}
    is_preflight = kind == 'preflight'
    if not is_preflight:
        receipt = dict(RECEIPT_IDENTITY['trial' if kind == 'trial' else 'operation'])
        receipt['path'] = PRIVATE_DIR + r'\attempt'
        request['workspace_root'] = PRIVATE_DIR
        request['receipt'] = receipt
        request['capability_hash'] = HASH

    purposes = PURPOSES[:2] if is_preflight else PURPOSES
    images = []
    for position, purpose in enumerate(purposes, start=1):
        images.append({'purpose': purpose, 'nonce': str(position) * 64, 'share': SHARE})

    return dict(
        version=2,
        type='startup2',
        kind=kind,
        launch_nonce=HASH,
        worker_pid=WORKER_PID,
        worker_birth=WORKER_BIRTH,
        private_share=SHARE,
        images=images,
        request=request,
        environment=environment,
    )


def length_prefixed(payload):
    return struct.pack('!I', len(payload)) + payload


class Text(str):
    """A str subclass that compares equal to plain text but must not pass validation."""


class Number(int):
    """An int subclass, likewise refused even when equal."""


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(protocol, 'private native protocol is absent')
        self.value = startup()
        self.binding = protocol.worker_binding(self.value)

    def packet(self, body, sequence=1):
        return dict(
            version=2,
            sequence=sequence,
            launch_nonce=HASH,
            worker_pid=WORKER_PID,
            worker_birth=WORKER_BIRTH,
            body=body,
        )

    def validate(self, value, direction='worker', sequence=1):
        return protocol.validate_private_packet2(
            value, binding=self.binding, direction=direction, expected_sequence=sequence
        )

    def decode_from_worker(self, frame):
        return protocol.decode_private_packet2(
            frame, binding=self.binding, direction='worker', expected_sequence=1
        )

    def identity_body(self, body_type, **extra):
        return {'type': body_type, **self.binding['identity'], **extra}

    def refuse_startup(self, candidate):
        with self.assertRaises(ValueError):
            protocol.validate_startup2(candidate)

    def refuse_packet(self, candidate, **options):
        with self.assertRaises(ValueError):
            self.validate(candidate, **options)

    def startup_with(self, edit):
        """Deep copy of the default startup with edit(copy) applied."""
        changed = copy.deepcopy(self.value)
        edit(changed)
        return changed

    def startup_setting(self, *path, to):
        """Deep copy of the default startup with the nested field at path set to `to`."""
        changed = copy.deepcopy(self.value)
        parent = changed
        for key in path[:-1]:
            parent = parent[key]
        parent[path[-1]] = to
        return changed

    def test_every_kind_round_trips_as_a_defensive_single_line_frame(self):
        for kind in ('trial', 'operation', 'preflight'):
            message = startup(kind)
            checked = protocol.validate_startup2(message)
            self.assertEqual(checked, message)
            # The validator returns its own copy, so editing it leaves the input alone.
            checked['environment']['HOME'] = 'changed-copy'
            self.assertNotEqual(checked, message)

            line = protocol.encode_startup2(message)
            self.assertEqual(line, canonical(message) + b'\n')
            self.assertEqual(protocol.decode_startup2(line), message)
            # Reading must stop at one frame; two concatenated lines are an error.
            with self.assertRaises(ValueError):
                protocol.decode_startup2(line + line)

    def test_credentials_overrides_bad_switches_and_extra_fields_are_refused(self):
        poisoned_environment = [
            ('ANTHROPIC_API_KEY', 'secret'),
            ('CLAUDE_CONFIG_DIR', 'override'),
            ('DISABLE_TELEMETRY', '0'),
            ('HOME', 'x\x00y'),
        ]
        for name, setting in poisoned_environment:
            self.refuse_startup(self.startup_setting('environment', name, to=setting))
        self.refuse_startup(self.startup_setting('extra', to=True))

    def test_images_must_match_purposes_in_order_with_fresh_nonces_and_clean_shares(self):
        def swap_order(m):
            m['images'].reverse()

        def drop_last(m):
            m['images'].pop()

        first_nonce = self.value['images'][0]['nonce']
        candidates = [
            self.startup_with(swap_order),
            self.startup_with(drop_last),
            self.startup_setting('images', 1, 'nonce', to=first_nonce),
            self.startup_setting('private_share', to=SHARE + '\n'),
            self.startup_setting('images', 0, 'purpose', to='arbitrary_shell'),
        ]
        for candidate in candidates:
            self.refuse_startup(candidate)

    def test_bool_and_subclassed_builtins_are_not_accepted_as_equal_values(self):
        lookalikes = {
            'version': True,
            'worker_pid': True,
            'worker_birth': Number(456),
            'launch_nonce': Text(HASH),
            'kind': Text('trial'),
        }
        for name, lookalike in lookalikes.items():
            self.refuse_startup(self.startup_setting(name, to=lookalike))
        self.refuse_startup(self.startup_setting('request', 'receipt', 'attempt', to=True))

    def test_engine_event_with_unicode_none_and_float_encodes_and_decodes_exactly(self):
        event = {
            'type': 'tool_result',
            'is_error': None,
            'content': 'Tiếng Việt\r\n',
            'cost': 0.125,
        }
        message = self.packet(self.identity_body('engine_event', event=event))
        frame = protocol.encode_private_packet2(
            message, binding=self.binding, direction='worker', expected_sequence=1
        )
        self.assertEqual(frame, length_prefixed(canonical(message)))
        self.assertEqual(self.decode_from_worker(frame), message)

        returned = self.validate(message)
        returned['body']['event']['content'] = 'copy'
        self.assertNotEqual(returned, message)

    def test_wrong_sequence_worker_launch_direction_or_attempt_is_refused(self):
        start_request = self.packet(self.identity_body('engine_start_requested'))
        header_changes = {
            'sequence': 2,
            'worker_pid': 124,
            'worker_birth': 457,
            'launch_nonce': 'b' * 64,
        }
        for name, wrong in header_changes.items():
            altered = copy.deepcopy(start_request)
            altered[name] = wrong
            self.refuse_packet(altered)

        self.refuse_packet(start_request, direction='host')

        other_attempt = copy.deepcopy(start_request)
        other_attempt['body']['attempt'] = 2
        self.refuse_packet(other_attempt)

        acknowledgement = self.packet(self.identity_body('engine_start_ack'))
        self.assertEqual(self.validate(acknowledgement, direction='host'), acknowledgement)

    def test_dispatch_observation_pins_purpose_process_and_proof_hash(self):
        proof = {'version': 1, 'basis': 'query_argument_consistency', 'argv_hash': HASH}
        proof_digest = hashlib.sha256(canonical(proof)).hexdigest()
        message = self.packet(
            dict(
                type='dispatch_observed',
                purpose='query',
                nonce='4' * 64,
                native_pid=321,
                native_birth=654,
                dispatch=proof,
                dispatch_hash=proof_digest,
            )
        )
        self.assertEqual(self.validate(message), message)

        for name, wrong in (
            ('purpose', 'arbitrary'),
            ('nonce', HASH),
            ('native_pid', False),
            ('dispatch_hash', HASH),
        ):
            altered = copy.deepcopy(message)
            altered['body'][name] = wrong
            self.refuse_packet(altered)

    def test_before_ready_only_bare_adoption_and_known_error_reasons_pass(self):
        adopted = self.validate(self.packet({'type': 'endpoints_adopted'}))
        self.assertEqual(adopted['body']['type'], 'endpoints_adopted')

        failure = self.packet(
            {'type': 'worker_error', 'reason': 'trial_worker_failed', 'error_type': 'ValueError'}
        )
        self.assertEqual(self.validate(failure), failure)

        rejected_bodies = [
            {'type': 'endpoints_adopted', 'private_input': 'leak'},
            {'type': 'future_generic_payload'},
            {'type': 'worker_error', 'reason': 'raw input: secret', 'error_type': 'ValueError'},
        ]
        for body in rejected_bodies:
            self.refuse_packet(self.packet(body))

    def test_fixture_broker_event_uses_the_existing_fixture_type(self):
        broker_event = dict(
            sequence=1,
            status='fixture_hit',
            snapshot_id='snapshot-a',
            capability_id='fixture.read',
        )
        message = self.packet(self.identity_body('fixture_event', event=broker_event))
        self.assertEqual(self.validate(message), message)

    def test_preflight_completion_allows_only_the_closed_runtime_fields(self):
        self.binding = protocol.worker_binding(startup('preflight'))
        account = dict(logged_in=True, method='subscription', provider='anthropic', plan=None)
        observed_runtime = dict(
            platform='win32',
            cli_hash=HASH,
            sdk_version='0.2.116',
            profile_hash=HASH,
            managed_policy='absent',
            cli_version='2.1.309',
            auth=account,
        )
        message = self.packet({'type': 'preflight_complete', 'runtime': observed_runtime})
        self.assertEqual(self.validate(message), message)

        for forbidden in ('pid', 'nonce', 'auth_token'):
            altered = copy.deepcopy(message)
            altered['body']['runtime'][forbidden] = 'forbidden'
            self.refuse_packet(altered)

    def test_malformed_frames_are_all_refused_by_the_decoder(self):
        message = self.packet({'type': 'endpoints_adopted'})
        payload = canonical(message)
        broken_bodies = (
            payload.replace(b'"version":2', b'"version":2,"version":2'),
            json.dumps(message).encode(),
            b'[' * 40 + b'0' + b']' * 40,
        )
        frames = [
            b'',
            struct.pack('!I', len(payload) + 1) + payload,
            struct.pack('!I', FRAME_LIMIT + 1),
            length_prefixed(payload) + b'x',
        ]
        frames.extend(length_prefixed(body) for body in broken_bodies)
        for frame in frames:
            with self.assertRaises(ValueError):
                self.decode_from_worker(frame)


if __name__ == '__main__':
    unittest.main()
