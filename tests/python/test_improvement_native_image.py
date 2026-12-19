"""Windows protections around the chosen executable, tried against files the test creates.

No CLI, model or account is started. The only real resource touched is an NTFS handle.
"""

from _paths import ROOT, SERVER  # noqa: F401

import ctypes
import hashlib
import os
import stat
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

INERT_BYTES = b'OWNED_INERT_BYTES'
EDITED = b'CHANGED'
READ_WRITE = stat.S_IREAD | stat.S_IWRITE
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
STATUS_PENDING = 0x103
ERROR_ACCESS_DENIED = 5
MAX_IMAGE_BYTES = 512 * 1024 * 1024
# CreateFileW arguments for the hand-made handles below.
FILE_READ_ATTRIBUTES = 0x80
GENERIC_READ = 0x80000000
SHARE_READ = 1
OPEN_EXISTING = 3
BACKUP_AND_OPEN_REPARSE = 0x02200000
BACKUP_REPARSE_OVERLAPPED = 0x42200000
UNKNOWN_FIELDS = (
    'metadata_mutation_exclusion',
    'debug_event_origin',
    'loaded_image_identity',
    'comprehension',
)
SIDE_FIELDS = {'volume_serial_64', 'file_id_128', 'sha256', 'size'}
WINDOWS_ONLY = os.name == 'nt'


def sha256_of(content):
    return hashlib.sha256(content).hexdigest()


@contextmanager
def read_only(path):
    """Set the read-only attribute (a metadata change) for the block, then put it back."""
    path.chmod(stat.S_IREAD)
    try:
        yield
    finally:
        path.chmod(READ_WRITE)


def win32_failure(error_code, returned):
    """A stand-in for a Win32 call that sets the last error and returns ``returned``."""

    def failing_call(*_args):
        ctypes.set_last_error(error_code)
        return returned

    return failing_call


class OwnedExecutableMixin:
    """Lays out <sandbox>/parent/selected.exe holding known bytes for each test."""

    def setUp(self):
        import improvement_native_image as native

        self.native = native
        sandbox = tempfile.TemporaryDirectory(prefix='image-guard-')
        self.addCleanup(sandbox.cleanup)
        self.sandbox = Path(sandbox.name).resolve()
        self.exe = self.sandbox.joinpath('parent', 'selected.exe')
        self.exe.parent.mkdir()
        self.exe.write_bytes(INERT_BYTES)
        self.expected_sha = sha256_of(self.exe.read_bytes())

    def open_guard(self, digest=None):
        return self.native.ImageReadGuard(self.exe, digest or self.expected_sha)

    def guard_closed_at_cleanup(self):
        lock = self.open_guard()
        self.addCleanup(lock.close)
        return lock

    def block_raw_reads(self):
        win32 = self.native._kernel()
        return patch.object(win32, 'ReadFile', side_effect=AssertionError('unsafe read'))

    def failing_close(self, message):
        return patch.object(self.native, '_close', side_effect=OSError(message))

    def assert_write_blocked(self):
        with self.assertRaises(PermissionError):
            self.exe.write_bytes(EDITED)


@unittest.skipUnless(WINDOWS_ONLY, 'Windows native file sharing')
class SelectedImageGuardTests(OwnedExecutableMixin, unittest.TestCase):
    def make_junction(self, link, target):
        # Only ever point a junction inside this test's own sandbox.
        inside = link.is_relative_to(self.sandbox) and target.is_relative_to(self.sandbox)
        self.assertTrue(inside)
        command = ['cmd.exe', '/c', 'mklink', '/J', str(link), str(target)]
        completed = subprocess.run(
            command, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW, timeout=10
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertTrue(link.is_junction())

    def test_bytes_stay_pinned_until_close_and_writes_work_after(self):
        with self.open_guard() as lock:
            self.assertEqual(lock.snapshot()['sha256'], self.expected_sha)
            self.assertEqual(lock.snapshot()['filesystem'], 'NTFS')
            self.assert_write_blocked()
        self.exe.write_bytes(EDITED)
        lock.close()
        with self.assertRaisesRegex(ValueError, 'closed'):
            lock.snapshot()

    def test_swapping_the_file_or_renaming_its_folder_waits_for_release(self):
        stand_in = self.sandbox / 'replacement.exe'
        stand_in.write_bytes(b'REPLACEMENT')
        new_folder = self.sandbox / 'renamed'
        with self.open_guard():
            with self.assertRaises(PermissionError):
                os.replace(stand_in, self.exe)
            with self.assertRaises(PermissionError):
                self.exe.parent.rename(new_folder)
        # After release both moves are allowed.
        self.exe.parent.rename(new_folder)
        os.replace(stand_in, new_folder / self.exe.name)

    def test_wrong_digest_drops_every_handle_before_raising(self):
        with self.assertRaisesRegex(ValueError, 'hash'):
            self.open_guard('0' * 64)
        # Moving the folder and the sandbox proves no ancestor handle stayed open.
        self.exe.parent.rename(self.sandbox / 'released')
        sandbox_elsewhere = self.sandbox.with_name(self.sandbox.name + '-released')
        self.sandbox.rename(sandbox_elsewhere)
        sandbox_elsewhere.rename(self.sandbox)

    def test_an_open_writer_blocks_the_guard_and_leaks_no_ancestor(self):
        with open(self.exe, 'r+b'):
            with self.assertRaises(OSError):
                self.open_guard()
        self.exe.parent.rename(self.sandbox / 'released')

    def test_junction_in_the_path_is_refused_even_when_bytes_match(self):
        true_folder = self.sandbox / 'real'
        self.exe.parent.rename(true_folder)
        self.make_junction(self.exe.parent, true_folder)
        try:
            with self.assertRaisesRegex(ValueError, 'reparse'):
                self.open_guard()
        finally:
            os.rmdir(self.exe.parent)
            true_folder.rename(self.exe.parent)

    def test_held_ancestors_stop_a_swap_while_later_parts_are_opened(self):
        open_for_real = self.native._open
        folder = self.exe.parent
        parking = self.sandbox / 'held'
        swap_results = []

        def open_and_try_swap(target):
            # By the time the parent is opened the sandbox is held, so moving it must fail.
            if Path(target) == folder and not swap_results:
                try:
                    folder.rename(parking)
                except PermissionError:
                    swap_results.append('blocked')
                else:
                    swap_results.append('moved')
                    parking.rename(folder)
            return open_for_real(target)

        open_patch = patch.object(self.native, '_open', side_effect=open_and_try_swap)
        with open_patch, self.open_guard():
            self.assertEqual(swap_results, ['blocked'])
        folder.rename(parking)
        parking.rename(folder)

    def test_swap_before_the_first_handle_is_caught_on_the_reparse_handle(self):
        open_for_real = self.native._open
        folder = self.exe.parent
        parking = self.sandbox / 'held'
        swapped = []

        def swap_then_open(target):
            # Before anything is open, turn the parent into a junction to its old self.
            if not swapped:
                folder.rename(parking)
                self.make_junction(folder, parking)
                swapped.append(True)
            return open_for_real(target)

        try:
            with (
                patch.object(self.native, '_open', side_effect=swap_then_open),
                self.assertRaisesRegex(ValueError, 'reparse'),
            ):
                self.open_guard()
        finally:
            if swapped:
                os.rmdir(folder)
                parking.rename(folder)

    def test_digest_comes_from_the_held_handle_not_a_new_path_read(self):
        path_read = AssertionError('Path hash is not retained-handle proof')
        with patch.object(Path, 'read_bytes', side_effect=path_read):
            with self.open_guard() as lock:
                self.assertEqual(lock.snapshot()['sha256'], self.expected_sha)

    def test_a_failed_close_keeps_protection_so_a_retry_can_finish(self):
        lock = self.open_guard()
        with self.failing_close('controlled_close_failure'):
            with self.assertRaisesRegex(OSError, 'controlled_close_failure'):
                lock.close()
        # The guard is still open and still protects the bytes.
        self.assertFalse(lock._closed)
        self.assertTrue(lock._handles)
        self.assert_write_blocked()
        lock.close()
        self.exe.write_bytes(EDITED)

    def test_half_closed_guard_never_serves_a_snapshot(self):
        lock = self.guard_closed_at_cleanup()
        close_for_real = self.native._close
        closed_so_far = []

        def second_close_breaks(handle):
            closed_so_far.append(handle)
            if len(closed_so_far) == 2:
                raise OSError('controlled_partial_close')
            return close_for_real(handle)

        with patch.object(self.native, '_close', side_effect=second_close_breaks):
            with self.assertRaisesRegex(OSError, 'controlled_partial_close'):
                lock.close()
        # The file handle went first, so the bytes are no longer protected.
        self.exe.write_bytes(b'NO_LONGER_GUARDED')
        with self.assertRaisesRegex(ValueError, 'closed|closing'):
            lock.snapshot()

    def test_closed_guard_refuses_to_act_as_a_context_again(self):
        lock = self.open_guard()
        lock.close()
        with self.assertRaisesRegex(ValueError, 'closed'):
            with lock:
                self.fail('A closed guard cannot claim an active ownership scope')

    def test_refused_entry_frees_its_handles_without_an_exit(self):
        lock = self.guard_closed_at_cleanup()
        with read_only(self.exe):
            with self.assertRaisesRegex(ValueError, 'identity'):
                with lock:
                    self.fail('Drift must refuse entry')
        self.exe.write_bytes(b'RELEASED')

    def test_cleanup_failure_on_entry_hands_the_guard_back_for_retry(self):
        lock = self.guard_closed_at_cleanup()
        with read_only(self.exe), self.failing_close('entry_cleanup_failed'):
            with self.assertRaisesRegex(OSError, 'entry_cleanup_failed') as raised:
                with lock:
                    self.fail('Drift must refuse entry')
        self.assertIs(raised.exception.guard, lock)

    def test_cleanup_failure_on_exit_hands_the_guard_back_for_retry(self):
        lock = self.guard_closed_at_cleanup()
        with self.failing_close('exit_cleanup_failed'):
            with self.assertRaisesRegex(OSError, 'exit_cleanup_failed') as raised:
                with lock:
                    pass
        self.assertIs(raised.exception.guard, lock)

    def test_metadata_drift_is_seen_but_exclusion_is_not_claimed(self):
        with self.open_guard() as lock:
            with read_only(self.exe):
                with self.assertRaisesRegex(ValueError, 'identity'):
                    lock.snapshot()
            # Attribute edits are noticed, not prevented, and the snapshot admits it.
            self.assertEqual(lock.snapshot()['metadata_mutation_exclusion'], 'unknown')
            self.assertEqual(lock.snapshot()['loaded_image_identity'], 'unknown')

    def test_other_files_in_the_folder_stay_writable(self):
        neighbour = self.exe.with_name('other.bin')
        with self.open_guard():
            neighbour.write_bytes(b'UNRELATED')
            neighbour.unlink()
            self.assertEqual(sha256_of(self.exe.read_bytes()), self.expected_sha)

    def test_a_directory_in_place_of_the_executable_is_refused(self):
        self.exe.unlink()
        self.exe.mkdir()
        with self.assertRaisesRegex(ValueError, 'kind'):
            self.open_guard()


@unittest.skipUnless(WINDOWS_ONLY, 'Windows borrowed file objects')
class BorrowedHandleComparisonTests(OwnedExecutableMixin, unittest.TestCase):
    def check(self, lock, handle):
        has_method = callable(getattr(lock, 'compare_file_handle', None))
        self.assertTrue(has_method, 'public borrowed-handle comparison missing')
        return lock.compare_file_handle(handle)

    def assert_refused(self, lock, handle, pattern=None, error=ValueError):
        if pattern is None:
            with self.assertRaises(error):
                self.check(lock, handle)
        else:
            with self.assertRaisesRegex(error, pattern):
                self.check(lock, handle)

    def borrow(self, target=None):
        """Open a file as an outside caller would; return (file object, raw OS handle)."""
        import msvcrt

        caller_file = open(target or self.exe, 'rb', buffering=0)
        self.addCleanup(caller_file.close)
        return caller_file, msvcrt.get_osfhandle(caller_file.fileno())

    def twin(self, content=INERT_BYTES):
        copy_path = self.sandbox / 'foreign.exe'
        copy_path.write_bytes(content)
        return copy_path

    def hand_made_handle(self, access, flags):
        win32 = self.native._kernel()
        handle = win32.CreateFileW(
            str(self.exe), access, SHARE_READ, None, OPEN_EXISTING, flags, None
        )
        self.addCleanup(self.native._close, handle)
        return handle

    def test_matching_handle_reports_closed_metadata_and_keeps_the_cursor(self):
        caller_file, handle = self.borrow()
        caller_file.seek(7)
        reopen_guard = AssertionError('comparison must not reopen bytes')
        with self.open_guard() as lock:
            with patch.object(Path, 'read_bytes', side_effect=reopen_guard):
                report = self.check(lock, handle)
            expected_keys = {'matches', 'selected', 'actual', 'proof_basis'} | set(UNKNOWN_FIELDS)
            self.assertEqual(set(report), expected_keys)
            self.assertIs(report['matches'], True)
            for identity in (report['selected'], report['actual']):
                self.assertEqual(set(identity), SIDE_FIELDS)
                self.assertIs(type(identity['volume_serial_64']), int)
                self.assertRegex(identity['file_id_128'], '^[0-9a-f]{32}$')
                self.assertEqual(identity['sha256'], self.expected_sha)
                self.assertEqual(identity['size'], len(INERT_BYTES))
            self.assertEqual(
                report['proof_basis'], 'observed_borrowed_file_identity_and_reopened_sha256'
            )
            for name in UNKNOWN_FIELDS:
                self.assertEqual(report[name], 'unknown')
            # The caller owns the returned copy; scribbling on it changes no later answer.
            report['selected']['sha256'] = 'changed'
            report['actual']['file_id_128'] = 'changed'
            self.assertTrue(self.check(lock, handle)['matches'])
        self.assertEqual(caller_file.tell(), 7)
        self.assertEqual(caller_file.read(), INERT_BYTES[7:])

    def test_same_bytes_in_another_file_is_not_a_match(self):
        _, handle = self.borrow(self.twin())
        with self.open_guard() as lock:
            report = self.check(lock, handle)
        self.assertFalse(report['matches'])
        self.assertEqual(report['actual']['sha256'], self.expected_sha)
        self.assertNotEqual(report['actual']['file_id_128'], report['selected']['file_id_128'])

    def test_other_bytes_are_not_a_match(self):
        other_content = b'DIFFERENT'
        _, handle = self.borrow(self.twin(other_content))
        with self.open_guard() as lock:
            report = self.check(lock, handle)
        self.assertFalse(report['matches'])
        self.assertEqual(report['actual']['sha256'], sha256_of(other_content))
        self.assertEqual(report['actual']['size'], len(other_content))

    def test_closed_or_half_closed_guard_will_not_compare(self):
        _, handle = self.borrow()
        closed_lock = self.open_guard()
        closed_lock.close()
        self.assert_refused(closed_lock, handle, 'closed')

        half_closed = self.guard_closed_at_cleanup()
        with self.failing_close('close failed'):
            with self.assertRaises(OSError):
                half_closed.close()
        self.assert_refused(half_closed, handle, 'closed')

    def test_bad_numbers_and_stale_handles_are_refused_before_reading(self):
        caller_file, stale = self.borrow()
        caller_file.close()
        rejected = [True, False, 0, -1, None, '123', 1 << 100, ctypes.c_void_p(-1).value, stale]
        with self.open_guard() as lock, self.block_raw_reads():
            for candidate in rejected:
                with self.subTest(handle=candidate):
                    self.assert_refused(lock, candidate, error=(ValueError, OSError))

    def test_pipes_and_devices_are_refused_before_reading(self):
        import msvcrt

        read_end, write_end = os.pipe()
        self.addCleanup(os.close, write_end)
        self.addCleanup(os.close, read_end)
        null_device = open('NUL', 'rb', buffering=0)
        self.addCleanup(null_device.close)
        non_files = [msvcrt.get_osfhandle(read_end), msvcrt.get_osfhandle(null_device.fileno())]
        with self.open_guard() as lock, self.block_raw_reads():
            for candidate in non_files:
                with self.subTest(handle=candidate):
                    self.assert_refused(lock, candidate, 'kind')

    def test_directories_and_reparse_points_are_refused_before_reading(self):
        folder_handle = self.native._open(self.exe.parent)
        self.addCleanup(self.native._close, folder_handle)
        with self.open_guard() as lock, self.block_raw_reads():
            self.assert_refused(lock, folder_handle, 'kind')

        _, handle = self.borrow()
        info_for_real = self.native._info

        def claim_reparse_point(queried):
            details = info_for_real(queried)
            if queried == handle:
                details.attributes |= FILE_ATTRIBUTE_REPARSE_POINT
            return details

        with (
            self.open_guard() as lock,
            patch.object(self.native, '_info', side_effect=claim_reparse_point),
            self.block_raw_reads(),
        ):
            self.assert_refused(lock, handle, 'reparse|kind')

    def test_handle_without_read_access_is_refused_before_reading(self):
        win32 = self.native._kernel()
        with self.open_guard() as lock:
            # Opened with FILE_READ_ATTRIBUTES alone, so it cannot read the content.
            handle = self.hand_made_handle(FILE_READ_ATTRIBUTES, BACKUP_AND_OPEN_REPARSE)
            reopen_guard = AssertionError('must refuse before reopening')
            with (
                self.block_raw_reads(),
                patch.object(win32, 'ReOpenFile', side_effect=reopen_guard),
            ):
                self.assert_refused(lock, handle, 'read', error=(ValueError, OSError))

    def test_overlapped_borrowed_handle_is_never_read_directly(self):
        win32 = self.native._kernel()
        with self.open_guard() as lock:
            # GENERIC_READ plus FILE_FLAG_OVERLAPPED: reading it synchronously is unsafe.
            handle = self.hand_made_handle(GENERIC_READ, BACKUP_REPARSE_OVERLAPPED)
            read_for_real = win32.ReadFile

            def read_anything_but_borrowed(target, *args):
                if target == handle:
                    raise AssertionError('async borrowed read is unsafe')
                return read_for_real(target, *args)

            with patch.object(win32, 'ReadFile', side_effect=read_anything_but_borrowed):
                self.assertTrue(self.check(lock, handle)['matches'])

    def test_empty_and_too_large_files_are_refused_before_reading(self):
        for size in (0, MAX_IMAGE_BYTES + 1):
            sized_file = self.sandbox / f'size-{size}.bin'
            with sized_file.open('wb') as writer:
                writer.truncate(size)
            _, handle = self.borrow(sized_file)
            with self.open_guard() as lock, self.block_raw_reads():
                with self.subTest(size=size):
                    self.assert_refused(lock, handle, 'size')

    def test_failed_read_puts_the_cursor_back_and_keeps_the_handle(self):
        caller_file, handle = self.borrow()
        caller_file.seek(4)
        denied = win32_failure(ERROR_ACCESS_DENIED, 0)
        with (
            self.open_guard() as lock,
            patch.object(self.native._kernel(), 'ReadFile', side_effect=denied),
        ):
            self.assert_refused(lock, handle, error=OSError)
        self.assertEqual(caller_file.tell(), 4)
        self.assertEqual(caller_file.read(), INERT_BYTES[4:])

    def test_private_seek_failure_gives_no_answer_and_leaves_the_cursor(self):
        caller_file, handle = self.borrow()
        caller_file.seek(7)
        with self.open_guard() as lock:
            win32 = self.native._kernel()

            def seek_breaks(target, *args):
                self.assertNotEqual(
                    target, handle, 'borrowed cursor must never be queried or changed'
                )
                ctypes.set_last_error(1)
                return 0

            with (
                patch.object(win32, 'SetFilePointerEx', side_effect=seek_breaks),
                self.block_raw_reads(),
            ):
                self.assert_refused(lock, handle, error=OSError)
        self.assertFalse(caller_file.closed)
        self.assertEqual(caller_file.tell(), 7)

    def test_borrowed_file_changing_mid_read_is_refused_and_cursor_restored(self):
        copy_path = self.twin()
        caller_file, handle = self.borrow(copy_path)
        caller_file.seek(3)
        win32 = self.native._kernel()
        read_for_real = win32.ReadFile

        def read_then_touch_copy(*args):
            outcome = read_for_real(*args)
            copy_path.chmod(stat.S_IREAD)
            return outcome

        try:
            with (
                self.open_guard() as lock,
                patch.object(win32, 'ReadFile', side_effect=read_then_touch_copy),
            ):
                self.assert_refused(lock, handle, 'changed')
            self.assertEqual(caller_file.tell(), 3)
        finally:
            copy_path.chmod(READ_WRITE)

    def test_guarded_file_changing_before_or_during_compare_is_refused(self):
        _, handle = self.borrow(self.twin())
        win32 = self.native._kernel()
        read_for_real = win32.ReadFile

        def read_then_touch_selected(*args):
            outcome = read_for_real(*args)
            self.exe.chmod(stat.S_IREAD)
            return outcome

        with self.open_guard() as lock:
            # The change is already there when the comparison begins.
            with read_only(self.exe):
                self.assert_refused(lock, handle, 'changed')
            # The change lands while the borrowed bytes are being read.
            try:
                with patch.object(win32, 'ReadFile', side_effect=read_then_touch_selected):
                    self.assert_refused(lock, handle, 'changed')
            finally:
                self.exe.chmod(READ_WRITE)

    def test_private_reader_close_failure_keeps_a_retryable_guard(self):
        caller_file, handle = self.borrow()
        lock = self.guard_closed_at_cleanup()
        close_targets = []

        def close_breaks(target):
            close_targets.append(target)
            raise OSError('private_reader_close_failed')

        with patch.object(self.native, '_close', side_effect=close_breaks):
            with self.assertRaisesRegex(OSError, 'private_reader_close_failed') as raised:
                self.check(lock, handle)
        self.assertIs(raised.exception.guard, lock)
        # Only the guard's own reader was closed; the caller's handle was left alone.
        self.assertEqual(len(close_targets), 1)
        self.assertNotEqual(close_targets[0], handle)
        self.assert_refused(lock, handle, 'closed|closing')
        lock.close()
        self.assertEqual(caller_file.read(), INERT_BYTES)

    def test_access_query_failure_is_refused_without_a_reopen(self):
        _, handle = self.borrow()
        reopen_guard = AssertionError('unsafe reopen')
        with (
            self.open_guard() as lock,
            patch.object(self.native._objects(), 'NtQueryObject', return_value=STATUS_PENDING),
            patch.object(self.native._kernel(), 'ReOpenFile', side_effect=reopen_guard),
        ):
            self.assert_refused(lock, handle, error=OSError)

    def test_failed_reopen_leaves_caller_and_guard_usable(self):
        caller_file, handle = self.borrow()
        invalid_handle = win32_failure(ERROR_ACCESS_DENIED, ctypes.c_void_p(-1).value)
        with self.open_guard() as lock:
            reopen_patch = patch.object(
                self.native._kernel(), 'ReOpenFile', side_effect=invalid_handle
            )
            with reopen_patch:
                self.assert_refused(lock, handle, error=OSError)
            # The guard survives a failed reopen and can still compare.
            self.assertTrue(self.check(lock, handle)['matches'])
        self.assertEqual(caller_file.read(), INERT_BYTES)

    def test_file_id_or_after_read_metadata_failure_gives_no_answer(self):
        caller_file, handle = self.borrow()
        caller_file.seek(5)
        win32 = self.native._kernel()
        with self.open_guard() as lock:
            with patch.object(win32, 'GetFileInformationByHandleEx', return_value=0):
                self.assert_refused(lock, handle, error=OSError)

            read_for_real = win32.ReadFile
            info_for_real = self.native._info
            reads_done = []

            def count_reads(*args):
                reads_done.append(True)
                return read_for_real(*args)

            def info_breaks_after_read(target):
                if target == handle and reads_done:
                    raise OSError('post_read_metadata_failed')
                return info_for_real(target)

            with (
                patch.object(win32, 'ReadFile', side_effect=count_reads),
                patch.object(self.native, '_info', side_effect=info_breaks_after_read),
            ):
                self.assert_refused(lock, handle, 'post_read_metadata_failed', error=OSError)
        self.assertEqual(caller_file.tell(), 5)


if __name__ == '__main__':
    unittest.main()
