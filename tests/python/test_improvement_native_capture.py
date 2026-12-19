"""The native capture piece on its own.

Only one process is ever started: a private copy of cmd.exe printing a marker. There is
no SDK client and no account anywhere in these tests.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import importlib
import importlib.util
import math
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

CAPTURE_MODULE = 'improvement_native_capture'
MARKER = 'OWNED_CAPTURE_MARKER'
SECRET = 'SECRET_INPUT'
# Fields of the create frame, sorted by the thing each one names.
FRAME_HEADER = {'version', 'type', 'nonce', 'bootstrap_count', 'kill_on_exit'}
FRAME_WORKER = {'worker_pid', 'worker_birth', 'creator_thread'}
FRAME_NATIVE = {'native_pid', 'native_birth', 'native_tid', 'native_thread_birth'}
FRAME_HANDLES = {'hfile', 'hprocess', 'hthread'}
CREATE_FRAME_KEYS = FRAME_HEADER | FRAME_WORKER | FRAME_NATIVE | FRAME_HANDLES
# dwCreationFlags the capture must pass: DEBUG_ONLY_THIS_PROCESS | CREATE_SUSPENDED | NO_WINDOW.
EXPECTED_CREATION_FLAGS = 0x08000006
READ_CHUNK = 65536
RUNS_REAL_WIN32 = os.name == 'nt' and sys.flags.isolated


class LookalikeStr(str):
    """Behaves like text but is not the plain ``str`` a receipt has to be built from."""


class MatchesAnything:
    def __eq__(self, other):
        return True


def load_capture_class(case):
    found = importlib.util.find_spec(CAPTURE_MODULE)
    case.assertIsNotNone(found, 'canonical native capture missing')
    return importlib.import_module(CAPTURE_MODULE).NativeDebugInvocation


async def never_called_ack(frame):
    raise AssertionError('no process expected')


class CaptureOptionTests(unittest.TestCase):
    def test_bad_options_are_rejected_before_the_opener_is_touched(self):
        capture_cls = load_capture_class(self)

        async def opener_must_not_run(*args, **kwargs):
            raise AssertionError('no process expected')

        good_options = dict(
            purpose='sdk_version',
            nonce='a' * 64,
            validate_create=lambda args: True,
            image_ack=never_called_ack,
        )
        self.assertIsInstance(capture_cls(opener_must_not_run, **good_options), capture_cls)

        broken_overrides = (
            ('purpose', ''),
            ('purpose', 'ambient'),
            ('nonce', 'A' * 64),
            ('nonce', 'a' * 63),
            ('validate_create', None),
            ('image_ack', lambda value: value),
            ('spawn_timeout', True),
            ('ack_timeout', math.inf),
            ('drain_timeout', 0),
            ('spawn_timeout', -1),
        )
        for name, bad_value in broken_overrides:
            options = dict(good_options)
            options[name] = bad_value
            with self.subTest(change={name: bad_value}):
                with self.assertRaises((TypeError, ValueError)):
                    capture_cls(opener_must_not_run, **options)


@unittest.skipUnless(RUNS_REAL_WIN32, 'actual Win32 capture requires isolated test driver')
class CaptureWin32Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.capture = load_capture_class(self)
        from claude_agent_sdk._internal.transport import subprocess_cli

        self.transport = subprocess_cli
        self.real_open_process = subprocess_cli.anyio.open_process
        workdir = tempfile.TemporaryDirectory(prefix='canonical-capture-')
        self.addCleanup(workdir.cleanup)
        self.root = Path(workdir.name)
        fake_home = self.root / 'home'
        fake_home.mkdir()
        # A copy of cmd.exe whose path contains a space shows quoting works, no engine needed.
        self.cmd_copy = self.root / 'owned cmd.exe'
        system_cmd = Path(os.environ['SystemRoot']) / 'System32/cmd.exe'
        shutil.copyfile(system_cmd, self.cmd_copy)
        self.command = [str(self.cmd_copy), '/d', '/c', f'echo {MARKER}']
        windows_dir = 'C:\\Windows'
        self.env = dict(
            SystemRoot=windows_dir,
            WINDIR=windows_dir,
            PATH='C:\\Windows\\System32',
            HOME=str(fake_home),
            USERPROFILE=str(fake_home),
            TEMP=str(self.root),
            TMP=str(self.root),
        )
        self.seen_frames = []

    # --- helpers -----------------------------------------------------------------

    def check_create_args(self, args):
        """Inspect the nine CreateProcess arguments the capture is about to pass."""
        self.assertEqual(len(args), 9)
        application, command_line = args[0], args[1]
        self.assertIn(application, (None, str(self.cmd_copy)))
        self.assertEqual(command_line, subprocess.list2cmdline(self.command))
        self.assertEqual(args[5], EXPECTED_CREATION_FLAGS)
        self.assertEqual(args[6], self.env)
        self.assertEqual(args[7], str(self.root))
        return True

    def receipt_for(self, frame, decision='allow'):
        self.seen_frames.append(frame)
        self.assertEqual(set(frame), CREATE_FRAME_KEYS)
        receipt = dict(version=1, type='native_image_ack')
        for echoed in ('nonce', 'worker_birth', 'native_birth'):
            receipt[echoed] = frame[echoed]
        receipt['decision'] = decision
        return receipt

    def make_capture(self, image_ack=None, **options):
        async def approve(frame):
            return self.receipt_for(frame)

        return self.capture(
            self.real_open_process,
            purpose='isolated_preflight',
            nonce='b' * 64,
            validate_create=self.check_create_args,
            image_ack=image_ack or approve,
            **options,
        )

    async def start_marker(self, invocation):
        pipe = subprocess.PIPE
        return await invocation.open_process(
            self.command, stdin=pipe, stdout=pipe, stderr=pipe, env=self.env, cwd=str(self.root)
        )

    async def run_inside(self, invocation):
        async with invocation:
            await self.start_marker(invocation)

    async def read_all(self, process):
        received = bytearray()
        end_of_stream = self.transport.anyio.EndOfStream
        while True:
            try:
                chunk = await asyncio.wait_for(process.stdout.receive(READ_CHUNK), 3)
            except end_of_stream:
                return bytes(received)
            received.extend(chunk)

    def assert_drained(self, invocation, resume_counts=None):
        """The invocation finished and keeps no handle; resume counts are checked when given."""
        self.assertTrue(invocation.terminal)
        if resume_counts is not None:
            self.assertEqual(invocation.resume_counts, resume_counts)
        self.assertEqual(invocation.owned_handle_count, 0)

    def assert_refused_before_allow(self, invocation):
        self.assertTrue(invocation.terminal)
        self.assertIsNone(invocation.resume_counts[2])
        self.assertEqual(invocation.owned_handle_count, 0)

    async def retried_close(self, invocation, work):
        """Enter ``invocation`` by hand, run ``work``, and always close again on the way out."""
        await invocation.__aenter__()
        try:
            await work(invocation)
        finally:
            await invocation.aclose()

    # --- cases -------------------------------------------------------------------

    async def test_allow_hands_back_the_anyio_process_and_pumps_until_aclose(self):
        async with self.make_capture() as invocation:
            process = await self.start_marker(invocation)
            self.assertIs(process, invocation.process)
            printed = await self.read_all(process)
            self.assertIn(MARKER.encode(), printed)
            self.assertEqual(await asyncio.wait_for(process.wait(), 3), 0)
            await process.aclose()
        self.assert_drained(invocation, resume_counts=(1, 0, 1))

    async def test_deny_skips_the_allow_resume_and_still_drains(self):
        async def refuse(frame):
            return self.receipt_for(frame, 'deny')

        invocation = self.make_capture(refuse)
        with self.assertRaisesRegex(OSError, 'denied'):
            await self.run_inside(invocation)
        # A deny resumes once and never along the allow path.
        self.assert_drained(invocation, resume_counts=(1, None, None))

    async def test_bad_receipts_and_failing_callbacks_drain_without_leaking_text(self):
        async def malformed(frame):
            return {'private': SECRET}

        async def raises(frame):
            raise ValueError(SECRET)

        async def eof(frame):
            raise EOFError(SECRET)

        for callback in (malformed, raises, eof):
            invocation = self.make_capture(callback)
            with self.subTest(callback=callback.__name__):
                with self.assertRaises(OSError) as raised:
                    await self.run_inside(invocation)
            self.assertNotIn(SECRET, str(raised.exception))
            self.assert_refused_before_allow(invocation)

    async def test_capture_error_from_the_callback_keeps_its_text_private(self):
        from improvement_native_capture import NativeCaptureError

        async def leaky(frame):
            raise NativeCaptureError('SECRET_NATIVE_PAYLOAD')

        invocation = self.make_capture(leaky)
        with self.assertRaises(OSError) as raised:
            await self.run_inside(invocation)
        self.assert_drained(invocation)
        self.assertNotIn('SECRET_NATIVE_PAYLOAD', str(raised.exception))

    async def test_receipt_with_lookalike_keys_or_values_is_refused_before_allow(self):
        # The pseudo field 'keys' means every key of the receipt becomes a lookalike str.
        swaps = (
            ('type', LookalikeStr('native_image_ack')),
            ('nonce', LookalikeStr('b' * 64)),
            ('decision', LookalikeStr('allow')),
            ('nonce', MatchesAnything()),
            ('decision', MatchesAnything()),
            ('version', True),
            ('keys', None),
        )

        def forged_ack(field, value):
            async def answer(frame):
                genuine = self.receipt_for(frame)
                if field == 'keys':
                    return {LookalikeStr(key): item for key, item in genuine.items()}
                genuine[field] = value
                return genuine

            return answer

        for field, value in swaps:
            invocation = self.make_capture(forged_ack(field, value))
            with self.subTest(field=field, value_type=type(value).__name__):
                with self.assertRaises(OSError):
                    await self.run_inside(invocation)
                self.assert_refused_before_allow(invocation)

    async def test_single_and_repeated_cancel_both_drain_before_the_caller_resumes(self):
        for keep_cancelling in (False, True):
            reached = asyncio.Event()

            async def ack_and_hang(frame, reached=reached):
                self.receipt_for(frame)
                reached.set()
                await asyncio.Event().wait()

            invocation = self.make_capture(ack_and_hang)
            caller = asyncio.create_task(self.run_inside(invocation))
            await asyncio.wait_for(reached.wait(), 5)
            caller.cancel()
            extra_cancels = 8 if keep_cancelling else 0
            for _ in range(extra_cancels):
                await asyncio.sleep(0.001)
                caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller
            self.assert_drained(invocation)

    async def test_validator_failure_creates_nothing_and_keeps_its_text_private(self):
        def validator_refuses(args):
            raise ValueError('SECRET_ENV')

        invocation = self.make_capture()
        invocation.validate_create = validator_refuses
        with self.assertRaises(OSError) as raised:
            await self.run_inside(invocation)
        self.assertNotIn('SECRET_ENV', str(raised.exception))
        self.assertEqual(invocation.owned_handle_count, 0)
        self.assertFalse(invocation.created)

    async def test_duplicate_failure_after_create_drains_the_unreturned_handles(self):
        invocation = self.make_capture()
        async with invocation:
            duplicate_for_real = invocation._api.duplicate
            failures = []

            def first_duplicate_breaks(handle):
                if failures:
                    return duplicate_for_real(handle)
                failures.append(handle)
                raise OSError('injected duplicate failure')

            with patch.object(invocation._api, 'duplicate', side_effect=first_duplicate_breaks):
                with self.assertRaises(OSError):
                    await self.start_marker(invocation)
        self.assertTrue(invocation.created)
        self.assert_drained(invocation)

    async def test_failed_event_read_or_close_keeps_ownership_until_a_retry(self):
        # Part one: reading the debug event fails and the handles stay owned until closed.
        async def event_read_fails(invocation):
            broken_read = OSError('injected event failure')
            with patch.object(invocation._api, 'next_event', side_effect=broken_read):
                with self.assertRaises(OSError) as raised:
                    await self.start_marker(invocation)
            self.assertIs(raised.exception.owner, invocation)
            self.assertGreater(invocation.owned_handle_count, 0)
            await invocation.aclose()
            self.assert_drained(invocation)

        await self.retried_close(self.make_capture(), event_read_fails)

        # Part two: one handle close fails, and closing again completes the job.
        async def close_fails_once(invocation):
            process = await self.start_marker(invocation)
            await self.read_all(process)
            await process.wait()
            broken_close = OSError('injected close failure')
            with patch.object(invocation._api, 'close', side_effect=broken_close):
                with self.assertRaises(OSError) as raised:
                    await invocation.aclose()
            self.assertIs(raised.exception.owner, invocation)
            self.assertGreater(invocation.owned_handle_count, 0)
            await invocation.aclose()
            self.assertEqual(invocation.owned_handle_count, 0)

        await self.retried_close(self.make_capture(), close_fails_once)

    async def test_stubborn_receipt_callback_is_held_then_settled_and_retried(self):
        reached = asyncio.Event()
        let_go = asyncio.Event()

        async def shrugs_off_cancellation(frame):
            self.receipt_for(frame)
            reached.set()
            while not let_go.is_set():
                try:
                    await let_go.wait()
                except asyncio.CancelledError:
                    pass
            return self.receipt_for(frame, 'deny')

        invocation = self.make_capture(shrugs_off_cancellation, drain_timeout=0.3)

        async def cancel_the_launch(invocation):
            launching = asyncio.create_task(self.start_marker(invocation))
            try:
                await asyncio.wait_for(reached.wait(), 5)
                launching.cancel()
                with self.assertRaises(OSError) as raised:
                    await launching
                self.assertIs(raised.exception.owner, invocation)
                self.assertTrue(invocation.terminal)
                # The callback that will not stop is kept, not dropped, until released.
                self.assertFalse(invocation._ack_task.done())
                let_go.set()
                await invocation.aclose()
                self.assertEqual(invocation.owned_handle_count, 0)
            finally:
                let_go.set()

        await self.retried_close(invocation, cancel_the_launch)


if __name__ == '__main__':
    unittest.main()
