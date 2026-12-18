"""The CLI binary may be hashed at most twice per bounded observation, and never trusted blindly.

Everything here runs on throwaway files: no native program and no model is ever started.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import improvement_trial_selection as selection
import improvement_claude as native
import test_improvement_trial_selection as scaffolds


def spy_on_stable_reads():
    """Wrap _read_stable so the real read still happens but every call is recorded."""
    return patch.object(selection, '_read_stable', wraps=selection._read_stable)


class BinaryObservationTests(unittest.TestCase):
    # Borrow the fake brain (settings file, binary, profile stub) from the selection suite.
    setUp = scaffolds.SelectionTests.setUp
    write = scaffolds.SelectionTests.write
    pin = scaffolds.SelectionTests.pin

    def bounded(self, function):
        """Wrap a function in the observation scope, failing loudly if the scope is missing."""
        scope = getattr(selection, '_bounded_binary_reads', None)
        self.assertTrue(callable(scope), 'Bounded fresh CLI observation is absent')
        return scope(function)

    def binary_hashes(self, spy):
        """Only full digest reads of the CLI binary count; other files are read freely."""
        return [
            recorded
            for recorded in spy.call_args_list
            if recorded.kwargs.get('digest') and recorded.args[0] == self.binary
        ]

    # Hash budget

    def test_twelve_pins_use_two_full_reads_but_all_settings_sdk_and_profile_checks(self):
        @self.bounded
        def pin_twelve_times():
            return [self.pin() for _ in range(12)]

        with spy_on_stable_reads() as spy:
            results = pin_twelve_times()
            self.assertEqual(len(self.binary_hashes(spy)), 2)
            self.assertEqual(results, [results[0]] * 12)
            # The cheap checks are not cached: two per pin, every pin.
            self.assertEqual(native.profile_hash.call_count, 24)
            self.assertEqual(selection.importlib.metadata.version.call_count, 24)
            pin_twelve_times()
            self.assertEqual(len(self.binary_hashes(spy)), 4, 'No cache across view resolutions')

    def test_memo_hit_reopens_and_checks_actual_descriptor_without_reading_body(self):
        @self.bounded
        def pin_twice():
            self.pin()
            with patch.object(selection.os, 'fstat', wraps=selection.os.fstat) as fstat:
                self.pin()
                # Reusing the hash still means opening the file: settings twice plus the binary.
                self.assertGreaterEqual(fstat.call_count, 6)

        with spy_on_stable_reads() as spy:
            pin_twice()
        self.assertEqual(len(self.binary_hashes(spy)), 2)

    # What must never be cached

    def test_settings_and_profile_are_not_memoized_with_the_binary_digest(self):
        fresh_profile = 'c' * 64

        @self.bounded
        def change_everything_but_the_binary():
            before = self.pin()
            self.config['model']['main']['model'] = 'new-owner-selected-model'
            self.write()
            native.profile_hash.return_value = fresh_profile
            after = self.pin()
            self.assertNotEqual(before['model'], after['model'])
            self.assertEqual(after['profile_hash'], fresh_profile)
            unknown_sdk = patch.object(
                selection.importlib.metadata, 'version', return_value='unverified-sdk'
            )
            with unknown_sdk, self.assertRaisesRegex(ValueError, 'runtime_unverified'):
                self.pin()

        change_everything_but_the_binary()

    def test_other_digest_sources_are_always_fresh_inside_the_scope(self):
        other_file = self.root / 'source.py'
        other_file.write_bytes(b'first source')

        def digest_of_other_file():
            return selection._read_stable(other_file, 1024, digest=True)[0]

        @self.bounded
        def rewrite_other_file():
            self.pin()
            before = digest_of_other_file()
            other_file.write_bytes(b'other source')
            after = digest_of_other_file()
            self.assertNotEqual(before, after)
            self.assertEqual(after, hashlib.sha256(b'other source').hexdigest())

        rewrite_other_file()

    # Tampering with the binary between the two hashes

    def test_metadata_restored_same_size_edit_is_refused_by_final_full_byte_read(self):
        real_identity = selection._identity
        original_stat = self.binary.stat()
        original_identity = real_identity(original_stat)

        def identity_that_hides_the_edit(info):
            # Pretend nothing changed: same inode reports the pre-edit identity.
            if info.st_ino == original_stat.st_ino:
                return original_identity
            return real_identity(info)

        @self.bounded
        def flip_one_byte():
            self.pin()
            self.pin()
            content = self.binary.read_bytes()
            self.binary.write_bytes(b'X' + content[1:])
            os.utime(self.binary, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
            return 'must not escape'

        with (
            patch.object(selection, '_identity', side_effect=identity_that_hides_the_edit),
            spy_on_stable_reads() as spy,
            self.assertRaisesRegex(ValueError, 'source_changed'),
        ):
            flip_one_byte()
        self.assertEqual(len(self.binary_hashes(spy)), 2)

    def test_permission_denial_on_a_memo_hit_is_not_hidden_until_scope_exit(self):
        real_open = selection.os.open

        def open_refusing_the_binary(path, *args, **kwargs):
            if path == self.binary:
                raise PermissionError('Synthetic read revocation')
            return real_open(path, *args, **kwargs)

        @self.bounded
        def lose_access_mid_scope():
            self.pin()
            with patch.object(selection.os, 'open', side_effect=open_refusing_the_binary):
                self.pin()
            self.fail('A pin must not escape the permission denial')

        with self.assertRaisesRegex(ValueError, 'source_unavailable'):
            lose_access_mid_scope()

    def test_replaced_and_missing_paths_cannot_reuse_a_memo(self):
        @self.bounded
        def swap_binary_for_a_copy():
            self.pin()
            copy = self.binary.with_name('replacement.exe')
            copy.write_bytes(self.binary.read_bytes())
            copy.replace(self.binary)
            self.pin()

        @self.bounded
        def delete_binary():
            self.pin()
            self.binary.unlink()
            self.pin()

        with self.assertRaisesRegex(ValueError, 'source_changed'):
            swap_binary_for_a_copy()
        with self.assertRaisesRegex(ValueError, 'source_unavailable'):
            delete_binary()

    # Scope lifetime

    def test_exception_and_cancellation_discard_memo_without_masking_the_error(self):
        for raised in (RuntimeError('original failure'), asyncio.CancelledError()):

            @self.bounded
            def pin_then_raise():
                self.pin()
                raise raised

            with spy_on_stable_reads() as spy:
                with self.assertRaises(type(raised)) as caught:
                    pin_then_raise()
                self.assertIs(caught.exception, raised)
                # A pin after the failed scope must hash again, not inherit its memo.
                self.pin()
                self.assertEqual(len(self.binary_hashes(spy)), 2)

    def test_nested_scope_refuses_and_does_not_leak_the_outer_memo(self):
        @self.bounded
        def inner_scope():
            self.pin()

        @self.bounded
        def outer_scope():
            self.pin()
            inner_scope()

        with self.assertRaisesRegex(ValueError, 'observation_nested'):
            outer_scope()
        self.pin()

    def test_thread_scopes_cannot_reuse_another_threads_digest(self):
        both_threads_pinned = threading.Barrier(2)
        real_read = selection._read_stable
        hashes_per_thread = {}
        counter_lock = threading.Lock()

        def counting_read(path, *args, **kwargs):
            if path == self.binary and kwargs.get('digest'):
                with counter_lock:
                    thread_id = threading.get_ident()
                    hashes_per_thread[thread_id] = hashes_per_thread.get(thread_id, 0) + 1
            return real_read(path, *args, **kwargs)

        @self.bounded
        def pin_in_worker(_):
            self.pin()
            both_threads_pinned.wait(timeout=10)
            return [self.pin() for _ in range(11)]

        with (
            patch.object(selection, '_read_stable', side_effect=counting_read),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            per_worker = list(pool.map(pin_in_worker, (1, 2)))
        self.assertEqual(sorted(hashes_per_thread.values()), [2, 2])
        self.assertEqual(per_worker[0], per_worker[1])

    def test_async_and_generator_functions_cannot_escape_the_sync_boundary(self):
        async def coroutine_body():
            self.pin()

        def generator_body():
            yield self.pin()

        async def async_generator_body():
            yield self.pin()

        for body in (coroutine_body, generator_body, async_generator_body):
            with self.assertRaisesRegex(TypeError, 'requires_sync'):
                self.bounded(body)


if __name__ == '__main__':
    unittest.main()
