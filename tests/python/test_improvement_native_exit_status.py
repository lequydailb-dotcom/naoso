"""A run is complete only when worker and guardian really exit with status 0.

'worker_complete' followed by a bad exit is still a failure, and the closing evidence
(such as usage) must be handed over first. No account or SDK client is used.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import hashlib
import os
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import test_improvement_native_transport_v2 as transport_fixture

USAGE = {'input_tokens': 7, 'output_tokens': None}
EXIT_FAILED = 'trial_worker_exit_failed'
MISSING = 'missing'


async def noop(*args):
    pass


def _scripted_session_class(worker_exit, guardian_exit, created):
    """A GuardianSessionV2 stand-in that completes at once with the given exit codes.

    MISSING leaves the exit code attribute unset, as if it was never observed.
    """

    class ScriptedSession:
        def __init__(self, *args, **kwargs):
            self.closed = False
            if worker_exit != MISSING:
                self._worker_exit_code = worker_exit
            if guardian_exit != MISSING:
                self._guardian_exit_code = guardian_exit
            created.append(self)

        async def start(self, startup):
            pass

        async def receive(self):
            return {'sequence': 1, 'body': {'type': 'worker_complete'}}

        async def aclose(self):
            self.closed = True

        @property
        def closing_observations(self):
            usage_event = {'type': 'usage', 'usage': dict(USAGE)}
            return ({'sequence': 2, 'body': {'type': 'engine_event', 'event': usage_event}},)

    return ScriptedSession


def _usage_events(packets):
    return [
        packet['body']['event']['usage']
        for packet in packets
        if packet['body']['type'] == 'engine_event' and packet['body']['event']['type'] == 'usage'
    ]


class NativeExitStatusContractTests(unittest.IsolatedAsyncioTestCase):
    def iterator(self, worker=0, guardian=0, *, closing=None):
        self.mod = transport_fixture.component(self)
        self.instances = []
        session_class = _scripted_session_class(worker, guardian, self.instances)
        self.factory_patch = patch.object(self.mod, 'GuardianSessionV2', session_class)
        self.factory_patch.start()
        self.addCleanup(self.factory_patch.stop)
        return self.mod.execute_worker_v2(
            'trial',
            {'deadline_at': time.time() + 30, 'capability_hash': 'c' * 64},
            {'trial_id': 'engineering', 'attempt': 1, 'path': r'C:\scratch'},
            config_pin={},
            workspace_root=r'C:\scratch',
            brain_id='engineering',
            before_engine_start=noop,
            guardian_manifest={},
            policy={},
            image_policy={},
            launch_nonce='1' * 64,
            invocations=[],
            persist_before_allow=transport_fixture.persist,
            on_closing_observations=closing or noop,
            environment={},
        )

    async def test_engineering_absent_bool_or_nonzero_terminal_state_label_refuses_after_evidence(
        self,
    ):
        # Non-zero, never observed, or a bool that merely equals 0: none of these is success.
        bad_exit_pairs = (
            (7, 0),
            (0, 7),
            (MISSING, 0),
            (0, MISSING),
            (False, 0),
            (0, False),
        )
        for worker, guardian in bad_exit_pairs:
            handed_over = []

            async def keep_closing_evidence(observations):
                self.assertTrue(self.instances[0].closed)
                handed_over.extend(observations)

            with self.subTest(worker=worker, guardian=guardian):
                run = self.iterator(worker, guardian, closing=keep_closing_evidence)
                with self.assertRaisesRegex(RuntimeError, EXIT_FAILED):
                    async for _packet in run:
                        pass
                self.assertEqual(handed_over[0]['body']['event']['usage'], USAGE)
                self.factory_patch.stop()

    async def test_engineering_exact_zero_statuses_allow_completion(self):
        packets = [packet async for packet in self.iterator()]
        self.assertEqual(packets[0]['body']['type'], 'worker_complete')
        self.assertTrue(self.instances[0].closed)

    async def test_close_at_yielded_completion_still_refuses_nonzero_state_label(self):
        handed_over = []

        async def keep_closing_evidence(observations):
            handed_over.extend(observations)

        run = self.iterator(7, closing=keep_closing_evidence)
        self.assertEqual((await anext(run))['body']['type'], 'worker_complete')
        # Closing the stream right after completion still checks the exit status.
        with self.assertRaisesRegex(RuntimeError, EXIT_FAILED):
            await run.aclose()
        self.assertTrue(self.instances[0].closed)
        self.assertEqual(len(handed_over), 1)

    async def test_cancellation_at_completion_preserves_cancellation_priority(self):
        run = self.iterator(7)
        await anext(run)
        with self.assertRaises(asyncio.CancelledError):
            await run.athrow(asyncio.CancelledError())
        self.assertTrue(self.instances[0].closed)


@unittest.skipUnless(os.name == 'nt', 'Actual retained worker/guardian Windows exit statuses')
class NativeExitStatusWindowsTests(unittest.IsolatedAsyncioTestCase):
    _windows_tests = transport_fixture.HostGuardianWindowsTests
    asyncSetUp = _windows_tests.asyncSetUp
    cleanup = _windows_tests.cleanup
    cleanup_diagnostic = _windows_tests.cleanup_diagnostic
    persist = _windows_tests.persist

    def install_worker_that_exits_7(self):
        """Swap in a worker that reports usage, completes, then exits with status 7."""
        worker_file = self.source / 'improvement_worker.py'
        script = transport_fixture._WORKER_STUB.replace(
            "{'type':'engineering_marker','content':'PRIVATE_ENGINE_MARKER'}",
            "{'type':'usage','usage':{'input_tokens':7,'output_tokens':None}}",
        )
        self.assertNotEqual(script, transport_fixture._WORKER_STUB)
        worker_file.write_text(
            'SELECTED=' + repr(str(self.selected)) + '\n' + script + '\nraise SystemExit(7)\n',
            encoding='utf-8',
        )
        # Re-pin the edited file in both manifests so it is allowed to run.
        file_hash = hashlib.sha256(worker_file.read_bytes()).hexdigest()
        self.guardian['source']['files'][worker_file.name] = file_hash
        self.policy['bootstrap']['source']['files'][worker_file.name] = file_hash

    async def test_actual_complete_then_exit7_is_execution_failure_after_drain_and_closing_evidence(
        self,
    ):
        self.install_worker_that_exits_7()
        for folder in ('.executions', '.lifetimes'):
            (self.root / folder).mkdir()
        real_session_class = self.mod.GuardianSessionV2

        def tracked_session(*args, **kwargs):
            session = real_session_class(*args, **kwargs)
            self.owners.append(session)
            return session

        handed_over = []
        order = []

        async def keep_closing_evidence(observations):
            order.append('closing')
            # Evidence is handed over only after the session is closed and drained.
            self.assertTrue(self.owners[0].closed)
            self.assertTrue(self.owners[0].native_drained)
            handed_over.extend(observations)

        run = self.mod.execute_worker_v2(
            'trial',
            {'deadline_at': time.time() + 30, 'capability_hash': 'c' * 64},
            {**self.identity, 'path': str(self.scratch)},
            config_pin=self.startup['request']['config_pin'],
            workspace_root=str(self.root),
            brain_id='engineering',
            before_engine_start=noop,
            guardian_manifest=self.guardian,
            policy=self.policy,
            image_policy=self.options['image_policy'],
            launch_nonce=self.options['launch_nonce'],
            invocations=self.invocations,
            persist_before_allow=self.persist,
            on_closing_observations=keep_closing_evidence,
            environment=self.startup['environment'],
            timeout=12,
            close_timeout=8,
        )
        failure = None
        with patch.object(self.mod, 'GuardianSessionV2', side_effect=tracked_session):
            try:
                async for packet in run:
                    self.packets.append(packet)
            except RuntimeError as error:
                failure = error
                order.append('error')

        self.assertEqual(len(self.owners), 1)
        session = self.owners[0]
        self.assertTrue(session.closed)
        self.assertTrue(session.native_drained)
        self.assertEqual((session._worker_exit_code, session._guardian_exit_code), (7, 0))
        self.assertTrue(any(packet['body']['type'] == 'worker_complete' for packet in self.packets))
        usages = _usage_events((*self.packets, *handed_over))
        self.assertEqual(usages, [{'input_tokens': 7, 'output_tokens': None}])
        # No fence left a non-empty '.native' folder behind.
        self.assertTrue(
            all(
                not Path(fence + '.native').exists() or not any(Path(fence + '.native').iterdir())
                for fence in session._fences
            )
        )
        print(
            'ACTUAL_EXIT_STATUS',
            session._worker_exit_code,
            session._guardian_exit_code,
            'closed',
            session.closed,
            'drained',
            session.native_drained,
            'usage',
            usages,
            'phases',
            order,
        )
        self.assertIsNotNone(
            failure, 'worker_complete followed by actual exit7 was incorrectly successful'
        )
        self.assertNotIsInstance(failure, self.mod.GuardianSessionV2CleanupError)
        self.assertEqual(str(failure), 'trial_worker_exit_failed')
        self.assertEqual(order, ['closing', 'error'])


if __name__ == '__main__':
    unittest.main()
