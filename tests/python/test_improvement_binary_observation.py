"""Inside one bounded observation the CLI binary is hashed no more than twice, and any reuse of
that hash is double-checked rather than trusted.

All of it runs on scratch files: no real program is launched and no model is called.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import improvement_claude as native
import improvement_trial_selection as selection
import test_improvement_trial_selection as scaffolds


def recording_stable_reads():
    """Keep the real _read_stable behaviour while logging each call on the returned mock."""
    return patch.object(selection, '_read_stable', wraps=selection._read_stable)


class BoundedBinaryHashTests(unittest.TestCase):
    # The selection suite already builds a fake brain (settings, binary, profile stub); reuse it.
    setUp = scaffolds.SelectionTests.setUp
    write = scaffolds.SelectionTests.write
    pin = scaffolds.SelectionTests.pin

    def in_scope(self, function):
        """Decorate `function` with the observation scope; fail clearly if the scope is missing."""
        wrapper = getattr(selection, '_bounded_binary_reads', None)
        self.assertTrue(callable(wrapper), 'Bounded fresh CLI observation is absent')
        return wrapper(function)

    def pin_repeatedly(self, times):
        return [self.pin() for _ in range(times)]

    def full_binary_reads(self, recorder):
        """Count only whole-file digest reads of the binary; reads of other files are free."""
        return [
            call
            for call in recorder.call_args_list
            if call.kwargs.get('digest') and call.args[0] == self.binary
        ]

    # How many times the binary gets hashed.

    def test_twelve_pins_hash_the_binary_twice_yet_check_everything_else_each_time(self):
        twelve_pins = self.in_scope(lambda: self.pin_repeatedly(12))

        with recording_stable_reads() as recorder:
            pins = twelve_pins()
            self.assertEqual(len(self.full_binary_reads(recorder)), 2)
            self.assertEqual(pins, [pins[0]] * 12)
            # The inexpensive checks are never cached: two of them on every single pin.
            self.assertEqual(native.profile_hash.call_count, 24)
            self.assertEqual(selection.importlib.metadata.version.call_count, 24)
            twelve_pins()
            self.assertEqual(
                len(self.full_binary_reads(recorder)), 4, 'No cache across view resolutions'
            )

    def test_reusing_the_hash_still_reopens_the_file_and_checks_its_descriptor(self):
        def first_pin_then_watched_pin():
            self.pin()
            with patch.object(selection.os, 'fstat', wraps=selection.os.fstat) as fstat_spy:
                self.pin()
                # Even with the hash reused, both settings reads and the binary are opened again.
                self.assertGreaterEqual(fstat_spy.call_count, 6)

        with recording_stable_reads() as recorder:
            self.in_scope(first_pin_then_watched_pin)()
        self.assertEqual(len(self.full_binary_reads(recorder)), 2)

    # Things that must stay uncached.

    def test_settings_profile_and_sdk_are_read_fresh_next_to_a_cached_binary_hash(self):
        new_profile = 'c' * 64

        def change_all_but_the_binary():
            first = self.pin()
            self.config['model']['main']['model'] = 'new-owner-selected-model'
            self.write()
            native.profile_hash.return_value = new_profile
            second = self.pin()
            self.assertNotEqual(first['model'], second['model'])
            self.assertEqual(second['profile_hash'], new_profile)
            sdk_unknown = patch.object(
                selection.importlib.metadata, 'version', return_value='unverified-sdk'
            )
            with sdk_unknown, self.assertRaisesRegex(ValueError, 'runtime_unverified'):
                self.pin()

        self.in_scope(change_all_but_the_binary)()

    def test_digests_of_other_files_are_never_cached_inside_the_scope(self):
        side_file = self.root / 'source.py'
        side_file.write_bytes(b'first source')

        def side_digest():
            return selection._read_stable(side_file, 1024, digest=True)[0]

        def edit_side_file():
            self.pin()
            old_digest = side_digest()
            side_file.write_bytes(b'other source')
            new_digest = side_digest()
            self.assertNotEqual(old_digest, new_digest)
            self.assertEqual(new_digest, hashlib.sha256(b'other source').hexdigest())

        self.in_scope(edit_side_file)()

    # Changing the binary while a cached hash exists.

    def test_same_size_edit_with_metadata_restored_is_caught_by_the_final_full_read(self):
        genuine_identity = selection._identity
        stat_before = self.binary.stat()
        identity_before = genuine_identity(stat_before)

        def identity_blind_to_edit(info):
            # Report the pre-edit identity for the same inode, as if nothing had happened.
            if info.st_ino == stat_before.st_ino:
                return identity_before
            return genuine_identity(info)

        def pin_twice_then_flip_a_byte():
            self.pin_repeatedly(2)
            original = self.binary.read_bytes()
            self.binary.write_bytes(b'X' + original[1:])
            os.utime(self.binary, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
            return 'must not escape'

        flip = self.in_scope(pin_twice_then_flip_a_byte)
        with (
            patch.object(selection, '_identity', side_effect=identity_blind_to_edit),
            recording_stable_reads() as recorder,
            self.assertRaisesRegex(ValueError, 'source_changed'),
        ):
            flip()
        self.assertEqual(len(self.full_binary_reads(recorder)), 2)

    def test_losing_read_access_on_a_cached_hash_surfaces_immediately(self):
        genuine_open = selection.os.open

        def open_except_binary(path, *args, **kwargs):
            if path == self.binary:
                raise PermissionError('Synthetic read revocation')
            return genuine_open(path, *args, **kwargs)

        def access_revoked_between_pins():
            self.pin()
            with patch.object(selection.os, 'open', side_effect=open_except_binary):
                self.pin()
            self.fail('A pin must not escape the permission denial')

        revoked = self.in_scope(access_revoked_between_pins)
        with self.assertRaisesRegex(ValueError, 'source_unavailable'):
            revoked()

    def test_a_replaced_or_deleted_binary_cannot_use_the_cached_hash(self):
        def replace_with_identical_copy():
            self.pin()
            twin = self.binary.with_name('replacement.exe')
            twin.write_bytes(self.binary.read_bytes())
            twin.replace(self.binary)
            self.pin()

        def remove_binary():
            self.pin()
            self.binary.unlink()
            self.pin()

        with self.assertRaisesRegex(ValueError, 'source_changed'):
            self.in_scope(replace_with_identical_copy)()
        with self.assertRaisesRegex(ValueError, 'source_unavailable'):
            self.in_scope(remove_binary)()

    # When a scope ends, and which scopes are allowed.

    def test_errors_and_cancellation_drop_the_cache_and_propagate_unchanged(self):
        for error in (RuntimeError('original failure'), asyncio.CancelledError()):

            def pin_and_fail(error=error):
                self.pin()
                raise error

            failing = self.in_scope(pin_and_fail)
            with recording_stable_reads() as recorder:
                with self.assertRaises(type(error)) as caught:
                    failing()
                self.assertIs(caught.exception, error)
                # Pinning after the failed scope hashes from scratch; it inherits no cache.
                self.pin()
                self.assertEqual(len(self.full_binary_reads(recorder)), 2)

    def test_a_scope_inside_another_is_refused_and_leaks_nothing(self):
        inner = self.in_scope(lambda: self.pin())

        def outer_body():
            self.pin()
            inner()

        with self.assertRaisesRegex(ValueError, 'observation_nested'):
            self.in_scope(outer_body)()
        self.pin()

    def test_one_thread_never_reuses_a_hash_taken_by_another(self):
        rendezvous = threading.Barrier(2)
        genuine_read = selection._read_stable
        digests_by_thread = {}
        tally_lock = threading.Lock()

        def tallying_read(path, *args, **kwargs):
            if path == self.binary and kwargs.get('digest'):
                with tally_lock:
                    me = threading.get_ident()
                    digests_by_thread[me] = digests_by_thread.get(me, 0) + 1
            return genuine_read(path, *args, **kwargs)

        def worker_body(_):
            self.pin()
            rendezvous.wait(timeout=10)
            return self.pin_repeatedly(11)

        worker = self.in_scope(worker_body)
        with (
            patch.object(selection, '_read_stable', side_effect=tallying_read),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            outputs = list(pool.map(worker, (1, 2)))
        self.assertEqual(sorted(digests_by_thread.values()), [2, 2])
        self.assertEqual(outputs[0], outputs[1])

    def test_only_plain_sync_functions_may_be_wrapped(self):
        async def as_coroutine():
            self.pin()

        def as_generator():
            yield self.pin()

        async def as_async_generator():
            yield self.pin()

        for body in (as_coroutine, as_generator, as_async_generator):
            with self.assertRaisesRegex(TypeError, 'requires_sync'):
                self.in_scope(body)


if __name__ == '__main__':
    unittest.main()
