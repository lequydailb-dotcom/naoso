"""Native capture component in isolation.

The only process ever started is a private copy of cmd.exe that echoes a marker; no SDK
client and no account are involved.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import importlib
import importlib.util
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

# The create frame, grouped by what each field identifies.
CREATE_FRAME_KEYS = (
    {'version', 'type', 'nonce', 'bootstrap_count', 'kill_on_exit'}
    | {'worker_pid', 'worker_birth', 'creator_thread'}
    | {'native_pid', 'native_birth', 'native_tid', 'native_thread_birth'}
    | {'hfile', 'hprocess', 'hthread'}
)
MARKER = 'OWNED_CAPTURE_MARKER'


class StrSubclass(str):
    """Looks like a string but is not the built-in type the receipt must use."""


class EqualsEverything:
    def __eq__(self, other):
        return True


def capture_class(test):
    test.assertIsNotNone(
        importlib.util.find_spec('improvement_native_capture'), 'canonical native capture missing'
    )
    return importlib.import_module('improvement_native_capture').NativeDebugInvocation


async def unused_receipt(frame):
    raise AssertionError('no process expected')


class NativeCaptureContractTests(unittest.TestCase):
    def test_invalid_contract_refuses_before_any_opener_call(self):
        capture = capture_class(self)

        async def forbidden_opener(*args, **kwargs):
            raise AssertionError('no process expected')

        valid = {
            'purpose': 'sdk_version',
            'nonce': 'a' * 64,
            'validate_create': lambda args: True,
            'image_ack': unused_receipt,
        }
        self.assertIsInstance(capture(forbidden_opener, **valid), capture)

        invalid_options = [
            {'purpose': ''},
            {'purpose': 'ambient'},
            {'nonce': 'A' * 64},
            {'nonce': 'a' * 63},
            {'validate_create': None},
            {'image_ack': lambda value: value},
            {'spawn_timeout': True},
            {'ack_timeout': math.inf},
            {'drain_timeout': 0},
            {'spawn_timeout': -1},
        ]
        for override in invalid_options:
            with self.subTest(change=override), self.assertRaises((TypeError, ValueError)):
                capture(forbidden_opener, **{**valid, **override})


@unittest.skipUnless(
    os.name == 'nt' and sys.flags.isolated, 'actual Win32 capture requires isolated test driver'
)
class NativeCaptureWindowsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.capture = capture_class(self)
        from claude_agent_sdk._internal.transport import subprocess_cli

        self.sdk = subprocess_cli
        self.real_open_process = subprocess_cli.anyio.open_process
        scratch = tempfile.TemporaryDirectory(prefix='canonical-capture-')
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        home = self.root / 'home'
        home.mkdir()
        # A copied cmd.exe under a path with a space proves quoting without a real engine.
        self.exe = self.root / 'owned cmd.exe'
        shutil.copyfile(Path(os.environ['SystemRoot']) / 'System32/cmd.exe', self.exe)
        self.command = [str(self.exe), '/d', '/c', 'echo ' + MARKER]
        self.env = {
            'SystemRoot': 'C:\\Windows',
            'WINDIR': 'C:\\Windows',
            'PATH': 'C:\\Windows\\System32',
            'HOME': str(home),
            'USERPROFILE': str(home),
            'TEMP': str(self.root),
            'TMP': str(self.root),
        }
        self.frames = []

    def validate(self, args):
        """Check the CreateProcess argument tuple the capture is about to use."""
        self.assertEqual(len(args), 9)
        self.assertIn(args[0], (None, str(self.exe)))
        self.assertEqual(args[1], subprocess.list2cmdline(self.command))
        self.assertEqual(args[5], 0x08000006)
        self.assertEqual(args[6], self.env)
        self.assertEqual(args[7], str(self.root))
        return True

    def ack(self, frame, decision='allow'):
        self.frames.append(frame)
        self.assertEqual(set(frame), CREATE_FRAME_KEYS)
        return {
            'version': 1,
            'type': 'native_image_ack',
            'nonce': frame['nonce'],
            'worker_birth': frame['worker_birth'],
            'native_birth': frame['native_birth'],
            'decision': decision,
        }

    def owner(self, image_ack=None, **options):
        async def allow(frame):
            return self.ack(frame)

        return self.capture(
            self.real_open_process,
            purpose='isolated_preflight',
            nonce='b' * 64,
            validate_create=self.validate,
            image_ack=image_ack or allow,
            **options,
        )

    async def launch(self, owner):
        return await owner.open_process(
            self.command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
            cwd=str(self.root),
        )

    async def launch_inside(self, owner):
        async with owner:
            await self.launch(owner)

    async def output(self, process):
        collected = bytearray()
        while True:
            try:
                collected.extend(await asyncio.wait_for(process.stdout.receive(65536), 3))
            except self.sdk.anyio.EndOfStream:
                return bytes(collected)

    def assert_drained(self, owner, resume_counts=None):
        """The owner reached its end state and holds no handle; optionally check resumes."""
        self.assertTrue(owner.terminal)
        if resume_counts is not None:
            self.assertEqual(owner.resume_counts, resume_counts)
        self.assertEqual(owner.owned_handle_count, 0)

    async def test_selected_allow_returns_initial_anyio_process_and_pumps_through_await_for_and_aclose(
        self,
    ):
        async with self.owner() as owner:
            process = await self.launch(owner)
            self.assertIs(process, owner.process)
            self.assertIn(MARKER.encode(), await self.output(process))
            self.assertEqual(await asyncio.wait_for(process.wait(), 3), 0)
            await process.aclose()
        self.assert_drained(owner, resume_counts=(1, 0, 1))

    async def test_deny_never_performs_allow_resume_and_drains(self):
        async def deny(frame):
            return self.ack(frame, 'deny')

        owner = self.owner(deny)
        with self.assertRaisesRegex(OSError, 'denied'):
            await self.launch_inside(owner)
        # A deny resumes the process exactly once, never through the allow path.
        self.assert_drained(owner, resume_counts=(1, None, None))

    async def test_malformed_receipt_and_callback_exception_drain_without_private_error_text(self):
        async def malformed(frame):
            return {'private': 'SECRET_INPUT'}

        async def raises(frame):
            raise ValueError('SECRET_INPUT')

        async def eof(frame):
            raise EOFError('SECRET_INPUT')

        for callback in (malformed, raises, eof):
            owner = self.owner(callback)
            with self.subTest(callback=callback.__name__), self.assertRaises(OSError) as caught:
                await self.launch_inside(owner)
            self.assertNotIn('SECRET_INPUT', str(caught.exception))
            self.assertTrue(owner.terminal)
            self.assertEqual(owner.resume_counts[2], None)
            self.assertEqual(owner.owned_handle_count, 0)

    async def test_callback_native_error_cannot_leak_private_text(self):
        from improvement_native_capture import NativeCaptureError

        async def private_error(frame):
            raise NativeCaptureError('SECRET_NATIVE_PAYLOAD')

        owner = self.owner(private_error)
        with self.assertRaises(OSError) as caught:
            await self.launch_inside(owner)
        self.assert_drained(owner)
        self.assertNotIn('SECRET_NATIVE_PAYLOAD', str(caught.exception))

    async def test_receipt_rejects_non_builtin_keys_and_payloads_before_allow(self):
        # ('keys', None) means: rebuild every key of the receipt as a str subclass.
        tampering = [
            ('type', StrSubclass('native_image_ack')),
            ('nonce', StrSubclass('b' * 64)),
            ('decision', StrSubclass('allow')),
            ('nonce', EqualsEverything()),
            ('decision', EqualsEverything()),
            ('version', True),
            ('keys', None),
        ]
        for field, replacement in tampering:

            async def tampered_ack(frame, field=field, replacement=replacement):
                receipt = self.ack(frame)
                if field == 'keys':
                    return {StrSubclass(name): value for name, value in receipt.items()}
                receipt[field] = replacement
                return receipt

            owner = self.owner(tampered_ack)
            with self.subTest(field=field, value_type=type(replacement).__name__):
                with self.assertRaises(OSError):
                    await self.launch_inside(owner)
                self.assertTrue(owner.terminal)
                self.assertIsNone(owner.resume_counts[2])
                self.assertEqual(owner.owned_handle_count, 0)

    async def test_ordinary_and_repeated_cancellation_drain_before_caller_returns(self):
        for cancel_repeatedly in (False, True):
            ack_reached = asyncio.Event()

            async def ack_then_hang(frame, ack_reached=ack_reached):
                self.ack(frame)
                ack_reached.set()
                await asyncio.Event().wait()

            owner = self.owner(ack_then_hang)
            caller = asyncio.create_task(self.launch_inside(owner))
            await asyncio.wait_for(ack_reached.wait(), 5)
            caller.cancel()
            if cancel_repeatedly:
                for _ in range(8):
                    await asyncio.sleep(0.001)
                    caller.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await caller
            self.assert_drained(owner)

    async def test_before_create_validator_failure_does_not_create_or_leak_private_text(self):
        def refuse_create(args):
            raise ValueError('SECRET_ENV')

        owner = self.owner()
        owner.validate_create = refuse_create
        with self.assertRaises(OSError) as caught:
            await self.launch_inside(owner)
        self.assertNotIn('SECRET_ENV', str(caught.exception))
        self.assertEqual(owner.owned_handle_count, 0)
        self.assertFalse(owner.created)

    async def test_post_create_duplicate_failure_drains_unparsed_unreturned_handles(self):
        owner = self.owner()
        async with owner:
            real_duplicate = owner._api.duplicate
            already_failed = False

            def fail_first_duplicate(handle):
                nonlocal already_failed
                if not already_failed:
                    already_failed = True
                    raise OSError('injected duplicate failure')
                return real_duplicate(handle)

            with patch.object(owner._api, 'duplicate', side_effect=fail_first_duplicate):
                with self.assertRaises(OSError):
                    await self.launch(owner)
        self.assertTrue(owner.created)
        self.assert_drained(owner)

    async def test_debug_read_failure_and_close_failure_retain_account_owner_until_retry(self):
        # First: the debug event read fails, handles stay owned until an explicit close.
        owner = self.owner()
        await owner.__aenter__()
        try:
            with patch.object(
                owner._api, 'next_event', side_effect=OSError('injected event failure')
            ):
                with self.assertRaises(OSError) as caught:
                    await self.launch(owner)
            self.assertIs(caught.exception.owner, owner)
            self.assertGreater(owner.owned_handle_count, 0)
            await owner.aclose()
            self.assert_drained(owner)
        finally:
            await owner.aclose()

        # Second: closing a handle fails once, and a retried close finishes the job.
        owner = self.owner()
        await owner.__aenter__()
        try:
            process = await self.launch(owner)
            await self.output(process)
            await process.wait()
            with patch.object(owner._api, 'close', side_effect=OSError('injected close failure')):
                with self.assertRaises(OSError) as caught:
                    await owner.aclose()
            self.assertIs(caught.exception.owner, owner)
            self.assertGreater(owner.owned_handle_count, 0)
            await owner.aclose()
            self.assertEqual(owner.owned_handle_count, 0)
        finally:
            await owner.aclose()

    async def test_uncooperative_receipt_is_retained_then_can_be_settled_and_retried(self):
        ack_reached = asyncio.Event()
        release = asyncio.Event()

        async def ignores_cancellation(frame):
            self.ack(frame)
            ack_reached.set()
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass
            return self.ack(frame, 'deny')

        owner = self.owner(ignores_cancellation, drain_timeout=0.3)
        await owner.__aenter__()
        launching = asyncio.create_task(self.launch(owner))
        try:
            await asyncio.wait_for(ack_reached.wait(), 5)
            launching.cancel()
            with self.assertRaises(OSError) as caught:
                await launching
            self.assertIs(caught.exception.owner, owner)
            self.assertTrue(owner.terminal)
            # The stubborn callback is kept, not abandoned, until it is let go.
            self.assertFalse(owner._ack_task.done())
            release.set()
            await owner.aclose()
            self.assertEqual(owner.owned_handle_count, 0)
        finally:
            release.set()
            await owner.aclose()


if __name__ == '__main__':
    unittest.main()
