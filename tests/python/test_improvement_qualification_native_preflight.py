"""Native preflight of a throwaway qualification Session.

Every candidate here is synthetic. The registry review table, the static runtime
observation and the release scan are replaced by fixed values; the Session, its
encrypted stores and the Guardian objects themselves are the real ones.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
from contextlib import closing
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

import improvement_native_qualifications as registry
import improvement_qualification_session as qs
import improvement_native_parent as parent
import improvement_native_transport as transport
from test_improvement_native_sdk import pin
from test_improvement_native_transport_v2 import fixture_manifest
import test_improvement_native_transport_v2 as kernel

LOOPBACK_ENDPOINT = 'http://127.0.0.1:15432'
OWNED_PROFILE = 'claude-owned-images-v3'
REVIEW_KEY_FIELDS = ('cli_version', 'cli_hash', 'sdk_version', 'profile_version', 'profile_hash')
RUNTIME_FIELDS = ('cli_hash', 'sdk_version', 'profile_hash')

EVIDENCE_ROWS_SQL = (
    "SELECT COUNT(*) FROM improvement_events WHERE operation='native_preflight_evidence'"
)
AGENT_CALLS_SQL = 'SELECT COUNT(*) FROM agent_calls'


def review_key(config, fingerprint):
    """The tuple the reviewed-candidate registry is indexed by."""
    identity = [config[field] for field in REVIEW_KEY_FIELDS]
    return (sys.platform, *identity, fingerprint)


def static_runtime(config):
    """A runtime observation that matches `config` exactly."""
    copied = {field: config[field] for field in RUNTIME_FIELDS}
    return dict(platform=sys.platform, managed_policy='absent', **copied)


def install_candidate_seams(case, key, review_hash, runtime, release):
    """Pin review, runtime and release scan for the life of `case`.

    The release scan hands out a fresh deep copy on each call, so later
    in-place edits of `release` are seen by the next scan.
    """
    seams = (
        patch.object(registry, 'REVIEWED_QUALIFICATION_CANDIDATES', {key: review_hash}),
        patch.object(qs, '_runtime_identity', return_value=runtime),
        patch.object(qs, 'observe_release', side_effect=lambda _pin: copy.deepcopy(release)),
    )
    for seam in seams:
        seam.start()
        case.addCleanup(seam.stop)


def open_session(config, fingerprint):
    return qs.QualificationSession.open(
        pin=config,
        endpoint=LOOPBACK_ENDPOINT,
        expected_fingerprint=fingerprint,
        lifetime_seconds=300,
        maximum_queries=4,
    )


def scalar(store, sql):
    with closing(store._conn()) as connection:
        return connection.execute(sql).fetchone()[0]


def sha256_of(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def no_host_api(reason):
    """Any touch of the Windows host API fails the test with `reason`."""
    return patch.object(transport, '_host_windows', side_effect=AssertionError(reason))


def joined_blobs(session, hashes):
    return b''.join(session.assets.blobs.read(session.principal.brain_id, h) for h in hashes)


class QualificationNativeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.pin = pin()
        self.pin['profile_version'] = OWNED_PROFILE
        self.runtime = static_runtime(self.pin)
        self.fingerprint = 'a' * 64
        self.review = 'b' * 64
        self.release = dict(
            version=1,
            fingerprint=self.fingerprint,
            content={'fixture': 'synthetic-candidate'},
            manifests={
                'guardian': fixture_manifest('guardian'),
                'trial': fixture_manifest('trial'),
            },
        )
        self.key = review_key(self.pin, self.fingerprint)
        install_candidate_seams(self, self.key, self.review, self.runtime, self.release)
        self.session = open_session(self.pin, self.fingerprint)
        self.addAsyncCleanup(self.cleanup_session)

    async def cleanup_session(self):
        if hasattr(self.session, 'aclose_native'):
            await self.session.aclose_native()
        self.session.cleanup()

    async def test_authority_refuses_stale_review_expiry_foreign_assets_and_close(self):
        session = self.session
        swapped_attributes = {
            'assets': object(),
            'principal': object(),
            '_root': session.root.parent,
            'run_hash': 'f' * 64,
            '_pin': {**self.pin, 'model': 'foreign'},
        }
        with no_host_api('early native API'):
            # Missing review, then a review hash that no longer matches.
            for table in ({}, {self.key: 'c' * 64}):
                with patch.object(registry, 'REVIEWED_QUALIFICATION_CANDIDATES', table):
                    with self.assertRaises(PermissionError):
                        session._assert_native_current()
            deadline = session.scope()['deadline_at']
            with patch.object(qs.time, 'time', return_value=deadline):
                with self.assertRaisesRegex(PermissionError, 'expired'):
                    session._assert_native_current()
            for attribute, replacement in swapped_attributes.items():
                with patch.object(session, attribute, replacement):
                    with self.assertRaises(Exception):
                        session._assert_native_current()
            session.close()
            with self.assertRaisesRegex(PermissionError, 'closed'):
                await session.verify_native()
        self.assertFalse(session._owners)

    async def test_launch_rescans_release_and_runtime_before_any_native_work(self):
        scratch = self.session.root / 'preflight'
        scratch.mkdir()
        drifted = (
            dict(self.release, fingerprint='f' * 64),
            dict(self.release, content={'drift': True}),
            dict(self.release, manifests={}),
        )
        for release in drifted:
            with patch.object(qs, 'observe_release', return_value=release):
                with self.assertRaisesRegex(PermissionError, 'source_drift'):
                    self.session._preflight_launch(scratch)
        managed = dict(self.runtime, managed_policy='present')
        with patch.object(qs, '_runtime_identity', return_value=managed):
            with self.assertRaisesRegex(PermissionError, 'runtime_drift'):
                self.session._preflight_launch(scratch)
        self.assertFalse(self.session._owners)

    async def test_close_racing_the_runtime_recheck_still_refuses(self):
        def close_then_observe(_pin):
            self.session.close()
            return self.runtime

        with patch.object(qs, '_runtime_identity', side_effect=close_then_observe):
            with self.assertRaisesRegex(PermissionError, 'closed'):
                self.session._assert_native_current()

    async def test_review_dropped_during_runtime_recheck_still_refuses(self):
        saved = registry.REVIEWED_QUALIFICATION_CANDIDATES
        self.addCleanup(setattr, registry, 'REVIEWED_QUALIFICATION_CANDIDATES', saved)

        def drop_review_then_observe(_pin):
            registry.REVIEWED_QUALIFICATION_CANDIDATES = {}
            return self.runtime

        with patch.object(qs, '_runtime_identity', side_effect=drop_review_then_observe):
            with self.assertRaisesRegex(PermissionError, 'unreviewed'):
                self.session._assert_native_current()

    async def test_qualification_boundary_is_one_shot_and_closed_to_product_paths(self):
        boundary = parent.NativeParentBoundary.for_qualification(self.session)
        product_execute = dict(
            adapter=object(),
            workspace_root='x',
            brain_id='x',
            before_engine_start=None,
            system_prompt='',
            tool_policy='pinned_skill',
            on_closing_observations=None,
        )
        with self.assertRaisesRegex(PermissionError, 'product_forbidden'):
            await boundary.verify(object())
        with self.assertRaisesRegex(PermissionError, 'product_forbidden'):
            await anext(boundary.execute('trial', {}, {}, **product_execute))
        # The Session has already handed out its single boundary.
        with self.assertRaisesRegex(PermissionError, 'already_used'):
            await self.session.verify_native()
        with self.assertRaisesRegex(PermissionError, 'already_used'):
            parent.NativeParentBoundary.for_qualification(self.session)
        with self.assertRaises(TypeError):
            qs.QualificationPreflight(object(), {})

    async def test_unknown_technical_auth_passes_and_subscription_markers_refuse(self):
        from improvement_qualification_protocol import validate_technical_observation

        observed = {field: self.pin[field] for field in ('cli_version', *RUNTIME_FIELDS)}
        observed.update(
            platform='win32',
            managed_policy='absent',
            auth=dict(logged_in=False, method='unknown-fixture-label', provider=None, plan=None),
        )
        accepted = validate_technical_observation(observed, pin=self.pin)
        self.assertEqual(accepted, observed)
        self.assertIsNot(accepted, observed)
        for subscription_hint in ({'method': 'claude.ai'}, {'plan': 'max'}):
            tainted = {**observed, 'auth': {**observed['auth'], **subscription_hint}}
            with self.assertRaises(PermissionError):
                validate_technical_observation(tainted, pin=self.pin)
        pinned_fields = (
            'platform',
            'managed_policy',
            'cli_hash',
            'cli_version',
            'sdk_version',
            'profile_hash',
        )
        for field in pinned_fields:
            with self.assertRaises(ValueError):
                validate_technical_observation({**observed, field: 'changed'}, pin=self.pin)

    async def test_worker_entrypoints_exit_silently_on_startup3_and_mixed_frames(self):
        frames = (
            {'version': 3, 'type': 'startup3'},
            {'version': 2, 'type': 'startup3'},
            {'version': 3, 'type': 'startup2'},
            {'version': 3, 'type': 'request'},
        )
        for entrypoint in ('improvement_worker.py', 'improvement_operation_worker.py'):
            command = [sys.executable, '-I', '-S', '-B', str(SERVER / entrypoint)]
            for frame in frames:
                child = await asyncio.to_thread(
                    subprocess.run,
                    command,
                    input=json.dumps(frame).encode() + b'\n',
                    capture_output=True,
                    timeout=10,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
                )
                # Exit 1 with nothing on stdout: no v1 reply is ever written.
                self.assertEqual(child.returncode, 1)
                self.assertEqual(child.stdout, b'')

    @unittest.skipUnless(os.name == 'nt', 'Guardian capability fixture uses Windows manifests')
    async def test_session_registers_real_owner_before_the_first_native_acquisition(self):
        # The setUp Session already wrote its run event and no agent call.
        store = self.session.assets.store
        self.assertEqual(scalar(store, 'SELECT COUNT(*) FROM improvement_events'), 1)
        self.assertEqual(scalar(store, AGENT_CALLS_SQL), 0)

        async def refuse_persist(joined):
            raise AssertionError('fixture construction must not persist')

        invocations = [
            dict(purpose='adapter_version', nonce='2' * 64),
            dict(purpose='auth_status', nonce='3' * 64),
        ]
        probe = transport.GuardianSessionV2(
            self.release['manifests']['guardian'],
            dict(version=1, bootstrap=self.release['manifests']['trial'], scratch=r'C:\scratch'),
            image_policy=dict(version=1, path=self.pin['cli_path'], sha256=self.pin['cli_hash']),
            fences=[r'C:\scratch\a.lock', r'C:\scratch\b.lock'],
            launch_nonce='1' * 64,
            invocations=invocations,
            persist_before_allow=refuse_persist,
        )
        # Building a Guardian alone acquires nothing.
        self.assertIsNone(probe._api)
        await probe.aclose()
        self.assertTrue(probe.closed)

        seen_owners = []

        def stop_at_acquisition(owner):
            self.assertIn(owner, self.session._owners)
            self.assertIs(self.session._native_boundaries[owner]._guardian, owner)
            seed = owner._startup_seed['qualification']
            self.assertEqual(seed['run_hash'], self.session.run_hash)
            seen_owners.append(owner)
            raise OSError('engineering_before_native_acquisition')

        with patch.object(transport.GuardianSessionV2, '_prepare_guards', stop_at_acquisition):
            with self.assertRaises(OSError):
                await self.session.verify_native()
        self.assertEqual(len(seen_owners), 1)
        self.assertTrue(seen_owners[0].closed)
        self.assertFalse(self.session._owners)
        self.assertEqual(scalar(store, EVIDENCE_ROWS_SQL), 1)


# Prepended to the guarded copy of improvement_worker.py. The native SDK keeps
# its real constructor and preflight, but every process it would open becomes
# an inert `cmd.exe /d /c exit 0` created with the real flags, and its stdout is
# replaced by a fixed version line or auth reply. This proves ownership of the
# processes only; it never qualifies an installed CLI.
_CAPTURE_FIXTURE = r"""
import builtins
import sys
import os
import asyncio
import json
import subprocess
from types import SimpleNamespace

_real_import = builtins.__import__


class _StreamEnd(Exception):
    pass


class _OneShotStream:
    def __init__(self, payload):
        self.payload = payload

    async def receive(self, maximum=65536):
        if self.payload is None:
            raise _StreamEnd
        payload, self.payload = self.payload, None
        if not payload:
            raise _StreamEnd
        return payload


class _InertChild:
    def __init__(self, popen, payload):
        self.p = popen
        self.pid = popen.pid
        self.stdout = _OneShotStream(payload)
        self.stderr = _OneShotStream(b'')

    async def wait(self):
        return await asyncio.to_thread(self.p.wait)

    async def aclose(self):
        await self.wait()
        for pipe in (self.p.stdin, self.p.stdout, self.p.stderr):
            if pipe is not None:
                pipe.close()
        self.p._handle.Close()


async def _refuse_default_opener(*args, **kwargs):
    raise AssertionError('fixture default opener forbidden')


_capture_installed = False


def _fixed_reply(argv):
    if argv[1:] == ['--version']:
        return b'2.1.99 (inert capture fixture)\n'
    status = dict(loggedIn=False, authMethod='fixture-unknown', apiProvider=None, subscriptionType=None)
    return json.dumps(status).encode()


def _patched_import(name, *args, **kwargs):
    global _capture_installed
    module = _real_import(name, *args, **kwargs)
    if name != 'improvement_native_sdk' or _capture_installed:
        return module
    _capture_installed = True
    assert os.environ.get('ANTHROPIC_API_KEY') == 'naota-native-qualification-dummy'
    from improvement_native_capture import NativeDebugInvocation as RealCapture

    class FixedCapture:
        def __init__(self, opener, **options):
            self.options = options
            self.owner = None

        async def __aenter__(self):
            return self

        async def open_process(self, argv, **kwargs):
            payload = _fixed_reply(argv)
            expected = (None, subprocess.list2cmdline(argv), None, None, True, 0x08000006,
                        kwargs['env'], kwargs['cwd'], None)

            def validate(actual):
                assert actual[5] == 0x08000006
                assert actual[6] == kwargs['env'] and actual[7] == kwargs['cwd']
                return self.options['validate_create'](expected)

            async def inert(command, **opts):
                popen = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=opts['creationflags'],
                    env=opts['env'],
                    cwd=opts['cwd'],
                )
                return _InertChild(popen, payload)

            self.owner = RealCapture(inert, **{**self.options, 'validate_create': validate})
            await self.owner.__aenter__()
            return await self.owner.open_process([argv[0], '/d', '/c', 'exit 0'], **kwargs)

        async def aclose(self):
            if self.owner is not None:
                await self.owner.aclose()

    module.NativeDebugInvocation = FixedCapture
    module.NativeInvocationSet._sdk = lambda self: SimpleNamespace(
        anyio=SimpleNamespace(EndOfStream=_StreamEnd, open_process=_refuse_default_opener)
    )
    return module


builtins.__import__ = _patched_import
"""

# Copied unchanged from server/ into the guarded source folder.
KERNEL_SOURCE_COPIES = (
    'winproc.py',
    'improvement_native_worker.py',
    'improvement_native_sdk.py',
    'improvement_query_dispatch.py',
    'improvement_qualification_protocol.py',
    'improvement_qualification_environment.py',
)

# Stand-in improvement_claude.py: a fixed, matching runtime observation.
RUNTIME_STUB = (
    'import sys\n'
    '\n'
    'def _runtime_identity(pin):\n'
    '    fields = ("cli_hash", "sdk_version", "profile_hash")\n'
    '    return dict(platform=sys.platform, managed_policy="absent", **{f: pin[f] for f in fields})\n'
)

# Which refusal each late revocation must surface.
REVOCATION_MESSAGES = {'close': 'closed', 'review': 'unreviewed', 'expiry': 'expired'}

DECISION_AND_TRACE_SQL = (
    'SELECT operation,event_key,result_json FROM improvement_events '
    "WHERE operation IN ('native_image_decision','native_preflight_evidence') ORDER BY rowid"
)


def guarded_worker_source():
    text = (SERVER / 'improvement_worker.py').read_text(encoding='utf-8')
    return _CAPTURE_FIXTURE + '\n' + text.replace('from __future__ import annotations', '')


def store_snapshot(session):
    """Decision/trace rows plus the agent call count, read in one connection."""
    with closing(session.assets.store._conn()) as connection:
        rows = tuple(tuple(row) for row in connection.execute(DECISION_AND_TRACE_SQL))
        calls = connection.execute(AGENT_CALLS_SQL).fetchone()[0]
    return rows, calls


@unittest.skipUnless(os.name == 'nt', 'actual Windows guardian/worker/image kernel capabilities')
class QualificationKernelTests(unittest.IsolatedAsyncioTestCase):
    cleanup_diagnostic = kernel.HostGuardianWindowsTests.cleanup_diagnostic
    persist = kernel.HostGuardianWindowsTests.persist

    # asyncSetUp and cleanup are also borrowed unbound by
    # test_improvement_qualification_query, so they only use module helpers.
    async def asyncSetUp(self):
        self.qualification = None
        await kernel.HostGuardianWindowsTests.asyncSetUp(self)
        for name in KERNEL_SOURCE_COPIES:
            shutil.copyfile(SERVER / name, self.source / name)
        (self.source / 'improvement_claude.py').write_text(RUNTIME_STUB, encoding='utf-8')
        (self.source / 'improvement_worker.py').write_text(
            guarded_worker_source(), encoding='utf-8'
        )
        self.guardian['source']['files'] = {
            path.name: sha256_of(path) for path in self.source.iterdir()
        }
        self.config = pin()
        self.config.update(
            cli_path=str(self.selected),
            cli_hash=sha256_of(self.selected),
            profile_version=OWNED_PROFILE,
        )
        self.static = static_runtime(self.config)
        self.candidate = dict(
            version=1,
            fingerprint='a' * 64,
            content={'engineering': 'guarded-inert-bootstrap'},
            manifests={'guardian': self.guardian, 'trial': self.policy['bootstrap']},
        )
        self.candidate_key = review_key(self.config, self.candidate['fingerprint'])
        install_candidate_seams(self, self.candidate_key, 'b' * 64, self.static, self.candidate)
        self.qualification = open_session(self.config, self.candidate['fingerprint'])

    async def cleanup(self):
        if self.qualification is not None:
            await self.qualification.aclose_native()
            self.assertFalse(self.qualification._owners)
            self.qualification.cleanup()
        await kernel.HostGuardianWindowsTests.cleanup(self)

    def _rewrite_source(self, name, edit):
        """Edit one guarded source file and reopen the Session over the new snapshot."""
        target = self.source / name
        target.write_text(edit(target.read_text()), encoding='utf-8')
        self.guardian['source']['files'][name] = sha256_of(target)
        self.qualification.cleanup()
        self.qualification = open_session(self.config, self.candidate['fingerprint'])
        return self.qualification

    async def _revoke_after_final_check(self, mutation):
        """Revoke authority after the last off-loop check passed, before the result returns."""
        from contextlib import ExitStack
        import threading

        session = self.qualification
        reached, resume = threading.Event(), threading.Event()
        transaction_type = session.assets.store._Tx
        real_exit = transaction_type.__exit__
        checking_threads = []
        loop_thread = threading.get_ident()

        def pause_after_final_check(transaction, error_type, error, traceback):
            # Patched straight onto __exit__, so frame 1 is the `with` inside check().
            caller = sys._getframe(1)
            boundary = caller.f_locals.get('self')
            is_final_check = (
                caller.f_globals.get('__name__') == parent.__name__
                and caller.f_code.co_name == 'check'
                and type(boundary) is parent.NativeParentBoundary
                and boundary._qualification is session
                and error_type is None
            )
            if is_final_check:
                # _assert_native_current has passed; keep its transaction open.
                checking_threads.append(threading.get_ident())
                reached.set()
                if not resume.wait(15):
                    raise AssertionError('fixture final-current release timeout')
            return real_exit(transaction, error_type, error, traceback)

        def revoke(changes):
            if mutation == 'close':
                session.close()
            elif mutation == 'review':
                changes.enter_context(
                    patch.object(registry, 'REVIEWED_QUALIFICATION_CANDIDATES', {})
                )
            elif mutation == 'expiry':
                deadline = session.scope()['deadline_at']
                changes.enter_context(patch.object(qs.time, 'time', return_value=deadline))
            else:
                raise AssertionError('fixture mutation invalid')

        result, failure = None, None
        with (
            ExitStack() as changes,
            patch.object(transaction_type, '__exit__', pause_after_final_check),
        ):
            verification = asyncio.create_task(session.verify_native())
            try:
                self.assertTrue(
                    await asyncio.to_thread(reached.wait, 15),
                    'fixture never reached successful final check',
                )
                boundary = session._native_parent
                owner = boundary._guardian
                self.assertEqual(len(checking_threads), 1)
                self.assertNotEqual(checking_threads[0], loop_thread)
                self.assertFalse(verification.done())
                self.assertTrue(owner.closed)
                self.assertTrue(owner.native_drained)
                self.assertEqual((owner._worker_exit_code, owner._guardian_exit_code), (0, 0))
                self.assertEqual(boundary._owner_state, 'DETACHED')
                self.assertFalse(session._owners)
                self.assertTrue(boundary._evidence_settled)
                before = await asyncio.to_thread(store_snapshot, session)
                self.assertEqual(
                    [row[0] for row in before[0]],
                    ['native_image_decision', 'native_image_decision', 'native_preflight_evidence'],
                )
                self.assertEqual(before[1], 0)
                revoke(changes)
                resume.set()
                try:
                    result = await verification
                except BaseException as caught:
                    failure = caught
                # The refusal adds nothing to the store and keeps the owner settled.
                self.assertEqual(await asyncio.to_thread(store_snapshot, session), before)
                self.assertTrue(session.root.exists())
                self.assertTrue(owner.closed)
                self.assertFalse(session._owners)
                self.assertTrue(boundary._evidence_settled)
            finally:
                resume.set()
                if not verification.done():
                    try:
                        await verification
                    except BaseException:
                        pass  # let the real owner finish its finally block first
        with no_host_api('final refusal cannot relaunch'):
            with self.assertRaisesRegex(PermissionError, 'already_used'):
                await session.verify_native()
            await session.aclose_native()
        summary = (
            ('successful_offloop_checks', len(checking_threads)),
            ('closed', owner.closed),
            ('drained', owner.native_drained),
            ('decisions_and_trace', len(before[0])),
            ('qualification_calls', before[1]),
            ('returned_result', type(result).__name__),
            ('failure', type(failure).__name__),
        )
        print('I1_FINAL_HANDOFF', mutation, *(part for pair in summary for part in pair))
        self.assertIsInstance(
            failure,
            PermissionError,
            'revocation after a successful final worker check must refuse result issuance',
        )
        self.assertIsNone(result)
        self.assertRegex(str(failure), REVOCATION_MESSAGES[mutation])

    async def test_close_after_final_check_refuses_result(self):
        await self._revoke_after_final_check('close')

    async def test_review_revoked_after_final_check_refuses_result(self):
        await self._revoke_after_final_check('review')

    async def test_expiry_after_final_check_refuses_result(self):
        await self._revoke_after_final_check('expiry')

    async def test_dirty_home_and_foreign_guardian_refuse_before_kernel_work(self):
        session = self.qualification
        real_environment = session.environment

        def environment_with_marker(cwd):
            environment = real_environment(cwd)
            marker = Path(environment['HOME']) / 'foreign-login-marker'
            marker.write_text('synthetic contamination')
            return environment

        with (
            patch.object(session, 'environment', side_effect=environment_with_marker),
            no_host_api('HOME refused before API'),
        ):
            with self.assertRaisesRegex(PermissionError, 'home_inconsistent'):
                await session.verify_native()
        self.assertFalse(session._owners)
        boundary = session._native_parent
        # An owner the Session never attached cannot start under its boundary.
        stranger = transport.GuardianSessionV2(self.guardian, self.policy, **self.options)
        try:
            with self.assertRaises(PermissionError):
                await stranger.start_qualification(boundary)
            with self.assertRaises(ValueError):
                await stranger.start(boundary._qualification_seed)
        finally:
            await stranger.aclose()

    async def test_owner_closed_before_start_cannot_acquire(self):
        session = self.qualification
        real_start = transport.GuardianSessionV2.start_qualification

        async def close_then_start(owner, boundary):
            self.assertIn(owner, session._owners)
            await owner.aclose()  # only constructed so far, nothing native to release
            self.assertTrue(owner.closed)
            return await real_start(owner, boundary)

        with (
            patch.object(transport.GuardianSessionV2, 'start_qualification', close_then_start),
            no_host_api('closed owner cannot acquire'),
        ):
            with self.assertRaises(PermissionError):
                await session.verify_native()
        self.assertFalse(session._owners)

    async def test_symlinked_home_refuses_before_kernel_work(self):
        session = self.qualification
        link_target = session.root / 'owned-link-target'
        link_target.mkdir()
        real_environment = session.environment

        def environment_with_linked_home(cwd):
            environment = real_environment(cwd)
            home = Path(environment['HOME'])
            home.rmdir()
            try:
                os.symlink(link_target, home, target_is_directory=True)
            except OSError as error:
                raise unittest.SkipTest(
                    'actual Windows symlink privilege unavailable: ' + str(error.winerror)
                )
            return environment

        with (
            patch.object(session, 'environment', side_effect=environment_with_linked_home),
            no_host_api('linked HOME cannot acquire'),
        ):
            with self.assertRaisesRegex(qs.AssetUnavailable, 'linked_asset_path'):
                await session.verify_native()
        self.assertFalse(session._owners)

    async def test_trace_write_failure_retains_owner_and_late_retry_never_relaunches(self):
        session = self.qualification
        with patch.object(
            parent.NativeParentBoundary,
            '_save_preflight',
            side_effect=OSError('fixture trace write failed'),
        ):
            with self.assertRaises(OSError):
                await session.verify_native()
        boundary = session._native_parent
        owner = boundary._guardian
        self.assertTrue(owner.closed)
        self.assertTrue(owner.native_drained)
        self.assertIn(owner, session._owners)
        self.assertFalse(boundary._evidence_settled)
        scratch = Path(boundary._scratch.name)
        self.assertTrue(scratch.exists())
        with self.assertRaisesRegex(RuntimeError, 'owners_unsettled'):
            session.cleanup()
        past_deadline = session.scope()['deadline_at'] + 1
        with (
            patch.object(qs.time, 'time', return_value=past_deadline),
            no_host_api('retry cannot launch'),
        ):
            await session.aclose_native()
        self.assertFalse(session._owners)
        self.assertFalse(scratch.exists())
        self.assertEqual(scalar(session.assets.store, EVIDENCE_ROWS_SQL), 1)

    async def test_close_after_durable_image_append_never_sends_the_allow(self):
        session = self.qualification
        import threading

        reached, resume = threading.Event(), threading.Event()
        real_write = session.assets.blobs.write
        authorizations = []

        def hold_image_dispatch(brain, raw):
            if b'"dispatch"' in raw and b'"image"' in raw:
                reached.set()
                if not resume.wait(8):
                    raise OSError('fixture release timeout')
            return real_write(brain, raw)

        real_send = transport.GuardianSessionV2._send_command

        async def record_authorize(owner, kind, **extra):
            if kind == 'image_authorize':
                authorizations.append(extra)
            return await real_send(owner, kind, **extra)

        with (
            patch.object(session.assets.blobs, 'write', side_effect=hold_image_dispatch),
            patch.object(transport.GuardianSessionV2, '_send_command', record_authorize),
        ):
            task = asyncio.create_task(session.verify_native())
            try:
                self.assertTrue(await asyncio.to_thread(reached.wait, 8))
                owner = session._native_parent._guardian
                session.close()
                self.assertIn(owner, session._owners)
                with self.assertRaises(RuntimeError):
                    session.cleanup()
            finally:
                resume.set()
            with self.assertRaises((PermissionError, OSError, RuntimeError)):
                await task
        self.assertEqual(authorizations, [])
        self.assertFalse(session._owners)
        self.assertEqual(scalar(session.assets.store, AGENT_CALLS_SQL), 0)
        self.assertEqual(scalar(session.assets.store, EVIDENCE_ROWS_SQL), 1)

    async def test_guardian_exit_17_is_never_readiness(self):
        # The guardian still reports its drain, then exits with 17 on purpose.
        session = self._rewrite_source(
            'improvement_native_lifetime.py',
            lambda text: text + '\nif __name__ == "__main__": raise SystemExit(17)\n',
        )
        with self.assertRaisesRegex(RuntimeError, 'cleanup_unproven'):
            await session.verify_native()
        boundary = session._native_parent
        self.assertTrue(boundary._guardian.closed)
        self.assertEqual(boundary._guardian._guardian_exit_code, 17)
        self.assertFalse(session._owners)

    async def test_worker_exit_19_is_never_readiness_and_trace_is_kept(self):
        session = self._rewrite_source(
            'improvement_worker.py',
            lambda text: text.replace(
                "return asyncio.run(startup(first, entrypoint='trial'))",
                "asyncio.run(startup(first, entrypoint='trial'))\n                return 19",
            ),
        )
        with self.assertRaisesRegex(RuntimeError, 'cleanup_unproven'):
            await session.verify_native()
        boundary = session._native_parent
        self.assertEqual(boundary._guardian._worker_exit_code, 19)
        self.assertTrue(boundary._guardian.closed)
        self.assertTrue(boundary._evidence_settled)
        self.assertFalse(session._owners)

    async def test_unreadable_decision_after_full_drain_mints_nothing(self):
        from improvement_native_decisions import NativeImageDecisionStore

        unreadable = PermissionError('fixture missing decision')
        with patch.object(NativeImageDecisionStore, 'read', side_effect=unreadable):
            with self.assertRaisesRegex(PermissionError, 'missing decision'):
                await self.qualification.verify_native()
        self.assertTrue(self.qualification._native_parent._guardian.closed)
        self.assertFalse(self.qualification._owners)

    async def test_review_revoked_while_allow_waits_for_control_lock_refuses_first(self):
        session = self.qualification
        persisted, resume = asyncio.Event(), asyncio.Event()
        real_persist = parent.NativeParentBoundary._persist

        def gated_persist(boundary, **kwargs):
            persist_decision = real_persist(boundary, **kwargs)

            async def pending(joined):
                # Real encrypted append plus final authority check, then wait.
                decision = await persist_decision(joined)
                persisted.set()
                await resume.wait()
                return decision

            return pending

        with patch.object(parent.NativeParentBoundary, '_persist', gated_persist):
            task = asyncio.create_task(session.verify_native())
            await asyncio.wait_for(persisted.wait(), 10)
            owner = session._native_parent._guardian
            await owner._control_lock.acquire()
            try:
                resume.set()
                await asyncio.sleep(0.02)
                sent_before = owner._out_sequence
                with patch.object(registry, 'REVIEWED_QUALIFICATION_CANDIDATES', {}):
                    owner._control_lock.release()
                    with self.assertRaises((PermissionError, OSError)):
                        await task
                self.assertEqual(owner._allowed, set())
                # At most a stop command follows; no image allow went out.
                self.assertLessEqual(owner._out_sequence, sent_before + 1)
            finally:
                resume.set()
                if owner._control_lock.locked():
                    owner._control_lock.release()
                if not task.done():
                    task.cancel()
                    with self.assertRaises(BaseException):
                        await task
        self.assertTrue(owner.closed)
        self.assertFalse(session._owners)

    async def test_failed_handle_close_keeps_owner_until_a_later_retry(self):
        session = self.qualification
        real_close = transport.GuardianSessionV2._close_handle

        def refuse_guardian_handle(owner, key, handle):
            if key == 'guardian_process':
                raise OSError('fixture known handle-close refusal')
            return real_close(owner, key, handle)

        with patch.object(transport.GuardianSessionV2, '_close_handle', refuse_guardian_handle):
            with self.assertRaises(OSError):
                await session.verify_native()
        boundary = session._native_parent
        owner = boundary._guardian
        self.assertTrue(owner.native_drained)
        self.assertFalse(owner.closed)
        self.assertIn(owner, session._owners)
        self.assertTrue(boundary._evidence_settled)
        with self.assertRaises(RuntimeError):
            session.cleanup()
        await session.aclose_native()
        self.assertTrue(owner.closed)
        self.assertFalse(session._owners)

    async def test_cancel_after_real_popen_keeps_owner_while_start_is_in_flight(self):
        session = self.qualification
        import threading

        spawned, resume = threading.Event(), threading.Event()
        real_popen = transport.subprocess.Popen

        def slow_popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            spawned.set()
            if not resume.wait(8):
                raise OSError('fixture popen delay timeout')
            return child

        with patch.object(transport.subprocess, 'Popen', side_effect=slow_popen):
            task = asyncio.create_task(session.verify_native())
            try:
                self.assertTrue(await asyncio.to_thread(spawned.wait, 8))
                owner = session._native_parent._guardian
                for _ in range(2):
                    task.cancel()
                    await asyncio.sleep(0.01)
                self.assertIn(owner, session._owners)
                self.assertFalse(task.done())
                with self.assertRaises(RuntimeError):
                    session.cleanup()
            finally:
                resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(owner.closed)
        self.assertFalse(session._owners)

    async def test_repeated_cancel_keeps_owner_until_real_close_finishes(self):
        session = self.qualification
        closing_started, resume = asyncio.Event(), asyncio.Event()
        real_aclose = transport.GuardianSessionV2.aclose

        async def slow_aclose(owner):
            closing_started.set()
            await resume.wait()
            await real_aclose(owner)

        with patch.object(transport.GuardianSessionV2, 'aclose', slow_aclose):
            task = asyncio.create_task(session.verify_native())
            await asyncio.wait_for(closing_started.wait(), 12)
            owner = session._native_parent._guardian
            for _ in range(3):
                task.cancel()
                await asyncio.sleep(0)
            self.assertFalse(task.done())
            self.assertIn(owner, session._owners)
            with self.assertRaises(RuntimeError):
                session.cleanup()
            resume.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(owner.closed)
        self.assertFalse(session._owners)

    async def test_partial_trace_retry_writes_new_hash_without_duplicate_packets(self):
        session = self.qualification

        async def fail_before_close(owner):
            # Close is never attempted, so the attached owner stays as it is.
            raise OSError('fixture before close')

        with patch.object(transport.GuardianSessionV2, 'aclose', fail_before_close):
            with self.assertRaises(OSError):
                await session.verify_native()
        boundary = session._native_parent
        owner = boundary._guardian
        self.assertIn(owner, session._owners)
        self.assertFalse(owner.closed)
        partial_hash = boundary._trace_record['trace_hash']
        with self.assertRaises(RuntimeError):
            session.cleanup()
        await session.aclose_native()
        self.assertTrue(owner.closed)
        self.assertFalse(session._owners)
        final_hash = boundary._trace_record['trace_hash']
        self.assertNotEqual(partial_hash, final_hash)
        with closing(session.assets.store._conn()) as connection:
            rows = connection.execute(
                "SELECT result_json FROM improvement_events WHERE operation='native_preflight_evidence'"
            ).fetchall()
        envelopes = [json.loads(row[0]) for row in rows]
        self.assertEqual(len(rows), 2)
        self.assertEqual({e['trace_hash'] for e in envelopes}, {partial_hash, final_hash})
        for envelope in envelopes:
            packets = json.loads(joined_blobs(session, envelope['blob_hashes']))
            self.assertEqual(len(packets), len({packet['sequence'] for packet in packets}))

    async def test_real_startup3_preflight_records_decisions_and_encrypted_trace(self):
        session = self.qualification
        acquired = []
        diagnostic = []
        real_prepare = transport.GuardianSessionV2._prepare_guards

        def record_acquisition(owner):
            self.assertIn(owner, session._owners)
            self.assertIs(session._native_boundaries[owner]._guardian, owner)
            acquired.append(owner)
            return real_prepare(owner)

        async def collect_output(owner, handle):
            while True:
                read = owner._task(asyncio.to_thread(owner._api.read, handle))
                chunk = await owner._wait(read, owner._lifetime)
                if not chunk:
                    return
                diagnostic.append(chunk)

        with (
            patch.object(transport.GuardianSessionV2, '_prepare_guards', record_acquisition),
            patch.object(transport.GuardianSessionV2, '_drain_handle', collect_output),
        ):
            try:
                result = await session.verify_native()
            except BaseException:
                print('INERT_WORKER_DIAGNOSTIC', b''.join(diagnostic).decode(errors='replace'))
                raise
        self.assertEqual(len(acquired), 1)
        owner = acquired[0]
        self.assertTrue(owner.native_drained)
        self.assertTrue(owner.closed)
        self.assertEqual((owner._worker_exit_code, owner._guardian_exit_code), (0, 0))
        self._assert_preflight_shape(result)
        self.assertFalse(session._owners)
        with closing(session.assets.store._conn()) as connection:
            self.assertEqual(connection.execute(AGENT_CALLS_SQL).fetchone()[0], 0)
            decisions = connection.execute(
                "SELECT * FROM improvement_events WHERE operation='native_image_decision' ORDER BY rowid"
            ).fetchall()
            self.assertEqual(len(decisions), 2)
            self.assertEqual(
                tuple(qs.IM._hash(json.loads(row['result_json'])) for row in decisions),
                result.decision_hashes,
            )
            latest_trace = connection.execute(
                "SELECT result_json FROM improvement_events WHERE operation='native_preflight_evidence' ORDER BY rowid DESC"
            ).fetchone()
        envelope = json.loads(latest_trace[0])
        self.assertEqual(envelope['trace_hash'], result.trace_hash)
        raw = joined_blobs(session, envelope['blob_hashes'])
        packets = json.loads(raw)
        self.assertTrue(any(packet['body']['type'] == 'drained' for packet in packets))
        self.assertTrue(any(packet['body']['type'] == 'preflight_complete' for packet in packets))
        for row in decisions:
            first_blob = json.loads(row['result_json'])['blob_hashes'][0]
            stored = session.assets.blobs._path(session.principal.brain_id, first_blob)
            self.assertTrue(stored.read_text().startswith('enc:'))
        self.assertEqual(result.trace_hash, hashlib.sha256(raw).hexdigest())

    def _assert_preflight_shape(self, result):
        """A frozen technical-only result: never supported, never account ready."""
        self.assertIs(type(result), qs.QualificationPreflight)
        self.assertEqual(
            set(result.__dataclass_fields__),
            {
                'version',
                'domain',
                'supported',
                'account_ready',
                'technical_ready',
                'run_hash',
                'pin_hash',
                'release_fingerprint',
                'review_hash',
                'launch_nonce',
                'environment_hash',
                'observation_hash',
                'trace_hash',
                'decision_hashes',
                'cleanup',
            },
        )
        self.assertFalse(result.supported)
        self.assertFalse(result.account_ready)
        self.assertTrue(result.technical_ready)
        self.assertFalse(hasattr(result, 'capability_hash'))
        self.assertEqual(result.cleanup, 'proven')
        self.assertEqual(len(result.decision_hashes), 2)
        with self.assertRaises((AttributeError, TypeError)):
            result.supported = True

    async def test_real_and_spoofed_results_are_refused_by_every_product_owner(self):
        import test_improvement_qualification_admission_fences as fences

        real_result = await self.qualification.verify_native()
        spoofed = dict(
            supported=True,
            account_ready=False,
            domain='qualification',
            capability_hash='c' * 64,
        )
        for value in (real_result, spoofed):
            label = type(value).__name__
            with (
                self.subTest(type=label, owner='admission'),
                fences.scratch(fences.admission_fixtures.AdmissionTests) as case,
            ):
                self._admission_refuses(case, value)
            with (
                self.subTest(type=label, owner='operation-reservation'),
                fences.scratch(fences.operation_fixtures.OperationExecutionTests) as case,
            ):
                self._reservation_refuses(case, value)
            with (
                self.subTest(type=label, owner='trial-runner'),
                fences.scratch(fences.trial_runner_fixtures.TrialRunnerTests) as case,
            ):
                await self._trial_runner_refuses(case, value)
            with (
                self.subTest(type=label, owner='operation-runner'),
                fences.scratch(fences.operation_runner_fixtures.OperationRunnerTests) as case,
            ):
                await self._operation_runner_refuses(case, value)

    def _admission_refuses(self, case, value):
        case.verify.return_value = value
        with self.assertRaisesRegex(ValueError, 'trial_native_unavailable'):
            case.admit()
        case.assert_no_admission()

    def _reservation_refuses(self, case, value):
        service = case.execution()
        with patch(
            'improvement_operation_adapter.ClaudeOperationAdapter.verify',
            return_value=value,
        ):
            with self.assertRaisesRegex(ValueError, 'operation_native_unavailable'):
                service.reserve(
                    case.owner,
                    case.operation['operation_id'],
                    expected_generation=1,
                    event_key='preflight-product-refusal',
                )
        self.assertEqual(scalar(case.store, AGENT_CALLS_SQL), 0)

    async def _trial_runner_refuses(self, case, value):
        def adapter_with_value(*args, **kwargs):
            adapter = case.factory(*args, **kwargs)
            adapter.verify = lambda: value
            return adapter

        row = await case.runner(adapter_factory=adapter_with_value).run(
            case.f.owner, case.trial['trial_id']
        )
        self.assertEqual(row['status'], 'not_run')
        self.assertIsNone(case.call()['engine_at'])
        self.assertEqual(case.call()['status'], 'refunded')
        self.assertNotIn('execute', case.log)

    async def _operation_runner_refuses(self, case, value):
        runner = case.runner()
        base_factory = runner.adapter_factory

        def adapter_with_value(*args, **kwargs):
            adapter = base_factory(*args, **kwargs)
            adapter.verify = lambda: value
            return adapter

        runner.adapter_factory = adapter_with_value
        row = await runner.run(case.owner, case.row['operation_id'])
        call = case.execution.ledger.get(row['attempts'][0]['call_id'])
        self.assertEqual(row['status'], 'not_run')
        self.assertEqual(call['status'], 'refunded')
        self.assertIsNone(call['engine_at'])
        self.assertEqual(getattr(case, 'native_queries', 0), 0)


async def _retained_unknown_case(mode):
    """Leave one deliberately unprovable owner alive, then hard-exit.

    Runs inside a throwaway child process. Nothing in the Session's owner map
    or retained set is cleared here; the OS reclaims the last handles when this
    process exits, after every fixture child has been seen dead.
    """
    case = QualificationKernelTests()
    await case.asyncSetUp()
    session = case.qualification
    if mode == 'missing_drain':
        session = case._rewrite_source(
            'improvement_native_lifetime.py',
            lambda text: text.replace(
                "self._event('drained',", "self._event('fixture_missing_drain',"
            ),
        )
    children = []
    real_popen = transport.subprocess.Popen
    real_write = transport.GuardianSessionV2._write_public

    def tracked_popen(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        if mode == 'popen_ambiguity':
            raise OSError('fixture after successful Popen')
        return child

    def maybe_partial_write(owner, raw):
        if mode != 'partial_public':
            return real_write(owner, raw)
        owner._process.stdin.write(raw[:2])
        owner._process.stdin.flush()
        raise OSError('fixture partial public frame')

    with (
        patch.object(transport.subprocess, 'Popen', side_effect=tracked_popen),
        patch.object(transport.GuardianSessionV2, '_write_public', maybe_partial_write),
    ):
        with case.assertRaises(OSError):
            await session.verify_native()
    boundary = session._native_parent
    owner = boundary._guardian
    case.assertIn(owner, session._owners)
    case.assertFalse(owner.closed)
    with case.assertRaises(RuntimeError):
        session.cleanup()
    for child in children:
        if child.stdin is not None and not child.stdin.closed:
            child.stdin.close()
        await asyncio.to_thread(child.wait, timeout=10)
    if owner._worker_identity is not None:
        case.assertTrue(owner._api.terminal(owner._slots['process'].value))
    with case.assertRaises(OSError):
        await session.aclose_native()
    case.assertIn(owner, session._owners)
    case.assertFalse(owner.closed)
    case.assertTrue(boundary._evidence_settled)
    # The parent test deletes these folders only after this process is gone.
    report = dict(
        mode=mode,
        retained=True,
        closed=False,
        readiness=False,
        children_terminal=all(child.returncode is not None for child in children),
        root=str(session.root),
        fixture_root=str(case.root),
    )
    print(json.dumps(report), flush=True)
    os._exit(0)


# Folder name prefix expected for each path the child reports.
RETAINED_PATH_PREFIXES = {'root': 'jnqual-', 'fixture_root': 'jh2-'}


@unittest.skipUnless(os.name == 'nt', 'enclosing real Windows process lifetime')
class QualificationRetainedProcessTests(unittest.IsolatedAsyncioTestCase):
    async def test_unprovable_launches_keep_owner_until_the_child_process_exits(self):
        runner = (
            'import sys,asyncio;sys.path.insert(0,sys.argv[1]);'
            'import test_improvement_qualification_native_preflight as m;'
            'asyncio.run(m._retained_unknown_case(sys.argv[2]))'
        )
        here = str(Path(__file__).parent)
        for mode in ('partial_public', 'popen_ambiguity', 'missing_drain'):
            with self.subTest(mode=mode):
                child = await asyncio.to_thread(
                    subprocess.run,
                    [sys.executable, '-I', '-B', '-c', runner, here, mode],
                    capture_output=True,
                    timeout=45,
                    creationflags=0x08000000,
                )
                self.assertEqual(child.returncode, 0, child.stderr.decode(errors='replace'))
                report = json.loads(child.stdout)
                self.assertTrue(report['retained'])
                self.assertFalse(report['closed'])
                self.assertFalse(report['readiness'])
                self.assertTrue(report['children_terminal'])
                # Removal happens only now that the child and its processes
                # have exited; this is not evidence of product cleanup.
                for key, prefix in RETAINED_PATH_PREFIXES.items():
                    path = Path(report[key])
                    self.assertTrue(path.is_absolute())
                    self.assertTrue(path.name.startswith(prefix))
                    shutil.rmtree(path)
                    self.assertFalse(path.exists())


# Server files whose bytes the observed release must carry.
CLOSURE_CONSUMERS = (
    'improvement_qualification_session.py',
    'improvement_native_parent.py',
    'improvement_native_transport.py',
    'improvement_native_worker.py',
    'improvement_native_sdk.py',
    'improvement_qualification_protocol.py',
    'improvement_worker.py',
    'improvement_operation_worker.py',
)


@unittest.skipUnless(
    os.name == 'nt', 'actual static Windows runtime/source/installed import inventory'
)
class QualificationClosureTests(unittest.TestCase):
    def test_observed_closure_covers_changed_consumers_and_registers_nothing(self):
        from improvement_claude import profile_hash, PROFILE_VERSION
        from improvement_native_release import observe_release

        candidates_before = copy.deepcopy(registry.REVIEWED_QUALIFICATION_CANDIDATES)
        releases_before = copy.deepcopy(registry.REVIEWED_RELEASES)
        config = pin()
        config.update(profile_hash=profile_hash(), profile_version=OWNED_PROFILE)
        # Reads installed bytes and metadata only: the fixture CLI path is never
        # opened or run, and observing does not register a fingerprint.
        observed = observe_release(config)
        sources = observed['content']['source']
        for name in CLOSURE_CONSUMERS:
            self.assertEqual(sources[name], sha256_of(SERVER / name))
        self.assertNotIn('improvement_native_qualifications.py', sources)
        self.assertEqual(registry.REVIEWED_QUALIFICATION_CANDIDATES, candidates_before)
        self.assertEqual(registry.REVIEWED_RELEASES, releases_before)
        self.assertEqual(PROFILE_VERSION, 'claude-isolated-roles-v2')


if __name__ == '__main__':
    unittest.main()
