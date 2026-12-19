"""Grammar of stored native observations, checked with nothing but the standard library.

Only server/ is put on the import path, so loading the codec must not pull in the app, the
SDK or the database. Several other suites reuse the sample builders defined here (offer,
image, packet, receipt, invocations, canonical), so their names and outputs are fixed.
"""

import copy
import hashlib
import importlib
import json
import sys
import unittest
from pathlib import Path

# server/ alone is enough: the observation grammar has to import with no application setup.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'server'))


def load_codec():
    try:
        return importlib.import_module('improvement_native_observation')
    except ModuleNotFoundError as missing:
        if missing.name == 'improvement_native_observation':
            return None
        raise


codec = load_codec()

LAUNCH_NONCE = '1' * 64
WORKER_PID = 300
WORKER_BIRTH = 400
INPUT_HASH = 'c' * 64
INVOCATION_PURPOSES = ('adapter_version', 'auth_status', 'sdk_version', 'query')
UNKNOWN_COVERAGE = (
    'metadata_mutation_exclusion',
    'debug_event_origin',
    'loaded_image_identity',
    'comprehension',
)
BINDING_FIELDS = {'kind', 'launch_nonce', 'worker_pid', 'worker_birth', 'identity', 'invocations'}
FRAME_LIMIT = 8 * 1024 * 1024


def canonical(value, ascii=False):
    """Sorted, compact JSON bytes; ascii=True escapes every non-ASCII character."""
    text = json.dumps(
        value,
        sort_keys=True,
        separators=(',', ':'),
        ensure_ascii=ascii,
        allow_nan=False,
    )
    return text.encode('utf-8')


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def comparison():
    """A matching file comparison whose extra coverage is honestly left as 'unknown'."""
    file_identity = dict(volume_serial_64=7, file_id_128='a' * 32, sha256='b' * 64, size=100)
    result = dict(
        matches=True,
        selected=dict(file_identity),
        actual=dict(file_identity),
        proof_basis='observed_borrowed_file_identity_and_reopened_sha256',
    )
    for coverage in UNKNOWN_COVERAGE:
        result[coverage] = 'unknown'
    return result


def invocations():
    """The four expected invocations in order, nonces '2'*64 through '5'*64."""
    planned = []
    for digit, purpose in enumerate(INVOCATION_PURPOSES, start=2):
        planned.append({'purpose': purpose, 'nonce': str(digit) * 64})
    return planned


def packet(body, *, sequence=1, source='guardian', source_sequence=1):
    """Wrap a body in the observation envelope of the sample worker."""
    return dict(
        version=2,
        sequence=sequence,
        source=source,
        source_sequence=source_sequence,
        launch_nonce=LAUNCH_NONCE,
        worker_pid=WORKER_PID,
        worker_birth=WORKER_BIRTH,
        body=body,
    )


def offer():
    """The guardian's opening launch offer."""
    offer_body = dict(
        type='launch_offer',
        worker_tid=301,
        worker_thread_birth=401,
        root_image=comparison(),
        bootstrap_count=1,
        images=invocations(),
        offer_hash='f' * 64,
    )
    return packet(offer_body)


def receipt(kind='trial'):
    """The stored workspace receipt for a trial, or for an operation when kind says so."""
    stored = {'attempt': 1, 'input_hash': INPUT_HASH, 'path': 'stored-workspace', 'version': 1}
    if kind == 'trial':
        stored['trial_id'] = 'trial-a'
    else:
        stored.update(operation_id='operation-a', role='improver', purpose='improve_propose')
    return stored


def observation_digest(envelope_fields, body):
    """Hash recipe for image_observed: launch fields plus every body field except the type."""
    material = dict(envelope_fields)
    for key, item in body.items():
        if key not in ('type', 'observation_hash'):
            material[key] = item
    return sha256_hex(canonical(material, ascii=True))


def image():
    """The guardian's observation of the query image, with a correct observation hash."""
    observed = dict(
        type='image_observed',
        purpose='query',
        nonce='5' * 64,
        native_pid=500,
        native_birth=600,
        native_tid=501,
        native_thread_birth=601,
        comparison=comparison(),
        source_worker_incarnation_verified=True,
        exact_outer_job=True,
        association_basis='qualified_worker_create_capture_and_guardian_object_checks',
    )
    launch = dict(launch_nonce=LAUNCH_NONCE, worker_pid=WORKER_PID, worker_birth=WORKER_BIRTH)
    observed['observation_hash'] = observation_digest(launch, observed)
    return packet(observed, sequence=3, source_sequence=2)


class Integer(int):
    """Equal to a plain int, yet the parser must treat it as foreign."""


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(codec, 'pure native observation codec missing')
        self.binding = codec.observation_binding(offer(), kind='trial', receipt=receipt())

    def validate(self, value, binding=None):
        chosen = self.binding if binding is None else binding
        return codec.validate_observation2(
            value,
            binding=chosen,
            expected_sequence=value['sequence'],
            expected_source_sequence=value['source_sequence'],
        )

    def binding_for(self, kind):
        return codec.observation_binding(offer(), kind=kind, receipt=receipt(kind))

    def assert_invalid(self, value, label, binding=None):
        with self.subTest(case=label), self.assertRaises(ValueError):
            self.validate(value, binding)

    def worker_event(self, event, *, identity=None, sequence=2, **envelope):
        body = {'type': 'engine_event', **(identity or self.binding['identity']), 'event': event}
        return packet(body, sequence=sequence, source='worker', **envelope)

    def test_trial_and_operation_bindings_hold_only_identity_and_invocations(self):
        for kind in ('trial', 'operation'):
            derived = self.binding_for(kind)
            self.assertEqual(set(derived), BINDING_FIELDS)
            self.assertEqual(derived['kind'], kind)
            self.assertEqual(derived['identity']['input_hash'], INPUT_HASH)
            self.assertEqual(derived['invocations'], invocations())
            self.assertEqual(self.validate(offer(), derived), offer())

    def test_binding_needs_the_first_guardian_offer_and_a_matching_receipt(self):
        envelope_changes = (
            {'sequence': 2},
            {'source_sequence': 2},
            {'source': 'worker'},
            {'version': 1},
        )
        for changes in envelope_changes:
            not_first = {**offer(), **changes}
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                codec.observation_binding(not_first, kind='trial', receipt=receipt())

        wrong_receipts = (
            ('preflight', receipt()),
            ('trial', dict(receipt(), attempt=True)),
            ('operation', dict(receipt('operation'), role='owner')),
        )
        for kind, stored in wrong_receipts:
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                codec.observation_binding(offer(), kind=kind, receipt=stored)

    def test_offer_carrying_any_live_handle_or_share_is_refused(self):
        for handle_field in ('process', 'stdio', 'share', 'control_share', 'private_share'):
            leaking = offer()
            leaking['body'][handle_field] = {'handle': 300}
            self.assert_invalid(leaking, handle_field)

        leaking_image = offer()
        leaking_image['body']['images'][0]['share'] = 'secret'
        with self.assertRaises(ValueError):
            self.validate(leaking_image)

    def test_offer_images_order_nonces_hash_and_count_are_strict(self):
        def reversed_images(body):
            body['images'].reverse()

        def missing_image(body):
            body['images'].pop()

        def repeated_nonce(body):
            body['images'][1]['nonce'] = body['images'][0]['nonce']

        def launch_nonce_reused(body):
            body['images'][0]['nonce'] = LAUNCH_NONCE

        def uppercase_offer_hash(body):
            body['offer_hash'] = 'F' * 64

        def bool_count(body):
            body['bootstrap_count'] = True

        for mutate in (
            reversed_images,
            missing_image,
            repeated_nonce,
            launch_nonce_reused,
            uppercase_offer_hash,
            bool_count,
        ):
            altered = offer()
            mutate(altered['body'])
            self.assert_invalid(altered, mutate.__name__)

    def test_image_observation_follows_the_ascii_hash_recipe_exactly(self):
        self.assertEqual(self.validate(image()), image())
        tampering = {
            'native_pid': 501,
            'native_birth': 601,
            'nonce': '4' * 64,
            'observation_hash': '0' * 64,
            'source_worker_incarnation_verified': 1,
            'exact_outer_job': False,
        }
        for key, wrong in tampering.items():
            altered = image()
            altered['body'][key] = wrong
            self.assert_invalid(altered, key)

    def test_mismatch_and_unknown_coverage_never_turn_into_an_authorization(self):
        for key, overclaim in (
            ('matches', False),
            ('loaded_image_identity', 'proved'),
            ('debug_event_origin', True),
        ):
            altered = offer()
            altered['body']['root_image'][key] = overclaim
            self.assert_invalid(altered, key)

        # A correctly hashed observation of a mismatching file is valid, but stays a mismatch.
        mismatch = image()
        observed = mismatch['body']
        observed['comparison']['actual']['sha256'] = 'd' * 64
        observed['comparison']['matches'] = False
        launch = {key: mismatch[key] for key in ('launch_nonce', 'worker_pid', 'worker_birth')}
        observed['observation_hash'] = observation_digest(launch, observed)
        self.assertFalse(self.validate(mismatch)['body']['comparison']['matches'])
        self.assertNotIn('decision', self.validate(mismatch)['body'])

    def test_wrong_counters_other_worker_and_padded_binding_are_refused(self):
        observed = image()
        for counters in (
            {'expected_sequence': 2, 'expected_source_sequence': 2},
            {'expected_sequence': 3, 'expected_source_sequence': 1},
            {'expected_sequence': True, 'expected_source_sequence': 2},
        ):
            with self.subTest(options=counters), self.assertRaises(ValueError):
                codec.validate_observation2(observed, binding=self.binding, **counters)

        for key, foreign in (
            ('launch_nonce', '9' * 64),
            ('worker_pid', 301),
            ('worker_birth', 401),
            ('version', True),
        ):
            self.assert_invalid({**observed, key: foreign}, key)

        with self.assertRaises(ValueError):
            self.validate(observed, {**self.binding, 'authorized': True})

        replayed_offer = offer()
        replayed_offer.update(sequence=2, source_sequence=2)
        with self.assertRaises(ValueError):
            self.validate(replayed_offer)

    def test_worker_events_keep_unicode_crlf_nul_none_and_float_byte_exact(self):
        event = {
            'type': 'usage',
            'content': 'Tiếng Việt 😀 "quoted"\r\n\x00',
            'usage': None,
            'ratio': 0.25,
        }
        for kind in ('trial', 'operation'):
            derived = self.binding_for(kind)
            message = self.worker_event(
                event, identity=derived['identity'], sequence=7, source_sequence=3
            )
            pins = dict(binding=derived, expected_sequence=7, expected_source_sequence=3)
            encoded = codec.encode_observation2(message, **pins)
            self.assertEqual(encoded, canonical(message))
            self.assertFalse(encoded.startswith(b'\x00'))
            self.assertEqual(codec.decode_observation2(encoded, **pins), message)
            self.assertEqual(codec.decode_observation2(encoded, **pins)['body']['event'], event)

    def test_worker_and_guardian_streams_are_not_forced_into_one_order(self):
        self.validate(image())

        adopted = packet({'type': 'endpoints_adopted'}, sequence=4, source='worker')
        self.assertEqual(self.validate(adopted), adopted)

        dispatch_proof = {'basis': 'query_argument_consistency'}
        dispatched = packet(
            dict(
                type='dispatch_observed',
                purpose='query',
                nonce='5' * 64,
                native_pid=500,
                native_birth=600,
                dispatch=dispatch_proof,
                dispatch_hash=sha256_hex(canonical(dispatch_proof)),
            ),
            sequence=5,
            source='worker',
            source_sequence=2,
        )
        self.assertEqual(self.validate(dispatched), dispatched)

    def test_sealed_and_drained_accept_only_their_exact_literal_values(self):
        sealed = packet(
            {'type': 'stdio_sealed', 'all_data_pipes_closed': True}, sequence=2, source_sequence=2
        )
        self.assertEqual(self.validate(sealed), sealed)

        drained = packet(
            dict(
                type='drained',
                root_terminal=True,
                debug_exit=True,
                job_active=0,
                guards_closed=True,
                reason='completed',
            ),
            sequence=8,
            source_sequence=4,
        )
        self.validate(drained)
        near_misses = (
            ('root_terminal', 1),
            ('debug_exit', False),
            ('job_active', False),
            ('guards_closed', 'true'),
            ('reason', 'assumed'),
        )
        for key, wrong in near_misses:
            altered = copy.deepcopy(drained)
            altered['body'][key] = wrong
            self.assert_invalid(altered, key)

    def test_old_version_bodies_wrong_source_and_foreign_trial_are_refused(self):
        foreign_identity = {**self.binding['identity'], 'trial_id': 'foreign'}
        candidates = (
            packet({'version': 1, 'type': 'worker_ready'}, source='worker', sequence=2),
            packet({'type': 'image_authorize'}, sequence=2, source_sequence=2),
            packet({'type': 'endpoints_adopted'}, sequence=2, source_sequence=2),
            self.worker_event({'type': 'usage'}, identity=foreign_identity),
        )
        for candidate in candidates:
            self.assert_invalid(candidate, candidate)

    def test_inputs_and_outputs_are_copied_both_ways(self):
        first_offer = offer()
        stored_receipt = receipt()
        derived = codec.observation_binding(first_offer, kind='trial', receipt=stored_receipt)
        # Editing what we passed in must not reach the binding...
        first_offer['body']['images'].clear()
        stored_receipt['trial_id'] = 'mutated'
        self.assertEqual(derived['identity']['trial_id'], 'trial-a')
        self.assertEqual(len(derived['invocations']), 4)

        # ...and editing what came back must not reach the input.
        observed = image()
        returned = self.validate(observed)
        returned['body']['comparison']['selected'].clear()
        self.assertEqual(observed, image())
        self.assertEqual(self.binding['invocations'], invocations())

    def test_decoder_refuses_noncanonical_deep_oversized_and_foreign_values(self):
        pins = dict(binding=self.binding, expected_sequence=1, expected_source_sequence=1)
        encoded = canonical(offer())
        for data in (
            b' ' + encoded,
            encoded + b'\n',
            encoded[:-1] + b',"version":2}',
            encoded.replace(b'"bootstrap_count":1', b'"bootstrap_count":1.0'),
            b'{"x":' + b'[' * 34 + b'0' + b']' * 34 + b'}',
            b'x' * (FRAME_LIMIT + 1),
            b'\xff',
            b'NaN',
        ):
            with self.subTest(prefix=data[:20]), self.assertRaises(ValueError):
                codec.decode_observation2(data, **pins)

        for odd_value in (Integer(2), object(), float('nan'), '\ud800', [None] * 131073):
            message = self.worker_event({'type': 'usage', 'extra': odd_value})
            with self.subTest(extra=type(odd_value)), self.assertRaises(ValueError):
                self.validate(message)

    def test_loading_the_codec_pulls_in_no_transport_sdk_or_database(self):
        for heavy_module in ('improvement_native_transport', 'claude_agent_sdk', 'sqlite3'):
            self.assertNotIn(heavy_module, sys.modules)


if __name__ == '__main__':
    unittest.main()
