"""Query-phase qualification tests for the owned baseline5 path.

Nothing here touches an installed CLI, a signed-in account or a model provider. The
candidate and runtime seams are engineering stand-ins; the real source capture,
admission, encrypted SQL store, ledger and workspace owners are wired together by
hand so each test can watch exactly one boundary.
"""

from _paths import ROOT, SERVER  # noqa: F401

import asyncio
import copy
import hashlib
import json
import os
import shutil
import sys
import sysconfig
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import improvement_store as IM
from improvement_assets import capture_source
from improvement_cases import CaseStore
from improvement_trial_admission import TrialAdmission
from improvement_trial_file_sources import BrainFileFixtures
from improvement_trial_host import HostContextStore
import improvement_qualification_session as QS
import improvement_native_qualifications as registry
import test_improvement_trial_associations as associations
import test_improvement_qualification_session as session_fixtures
import test_improvement_qualification_native_preflight as preflight_fixture
import test_improvement_native_transport_v2 as kernel_fixture


# Owner brain content the borrowed association fixture is rebuilt around.
_SKILL_DOCUMENT = (
    b'---\nname: Owner report\ndescription: Summarize an authorized fixture.\n---\n'
    b'Retain owner rules.\n'
)
_OWNER_RULES = b'Complete synthetic owner instructions.\n'
_SELECTED_SOURCE = b'Private selected engineering source.\n'
_SOURCE_REF = 'brain-file:reports/source.txt'
_SOURCE_METADATA = {
    'timezone': 'UTC',
    'data_period': 'engineering',
    'cutoff': '2026-10-22T00:00:00+00:00',
    'schema': 'text/plain',
    'freshness_policy': 'require_current_version',
}


def _host_setup_for(session):
    """Replacement for HostSnapshotTests.setUp that points every owner at ``session``."""

    def setup(host_test):
        principal = session.principal
        assets = session.assets
        brain = Path(principal.brain_id)
        host_test.root = session.root
        host_test.brain = brain
        host_test.owner = principal
        host_test.assets = assets
        host_test.database = assets.store
        host_test.blobs = assets.blobs
        host_test.cases = CaseStore(assets)

        # The skill is captured before the other owner files exist, as the original
        # snapshot fixture does.
        host_test.skill = brain / 'skills' / 'report' / 'SKILL.md'
        host_test.skill.parent.mkdir(parents=True)
        host_test.skill.write_bytes(_SKILL_DOCUMENT)
        captured, captured_raw = capture_source(
            brain, 'skill', 'report', pack_state_dir=session.root / 'packs'
        )
        host_test.target = assets.capture(
            principal, captured, captured_raw, event_key='query-target'
        )

        host_test.protected = brain / 'owner.md'
        host_test.protected.write_bytes(_OWNER_RULES)
        host_test.path = brain / 'reports' / 'source.txt'
        host_test.path.parent.mkdir()
        host_test.raw = _SELECTED_SOURCE
        host_test.path.write_bytes(host_test.raw)
        host_test.ref = _SOURCE_REF
        host_test.metadata = dict(_SOURCE_METADATA)
        host_test.provider = BrainFileFixtures({_SOURCE_REF: host_test.metadata})
        host_test.surface = {'kind': 'synthetic-owner-test', 'session_id': ''}
        host_test.engine = copy.deepcopy(session._pin)
        host_test.host = HostContextStore(
            assets,
            context_capture=host_test.context_capture,
            selected_engine=lambda: copy.deepcopy(host_test.engine),
            target_observer=host_test.targets,
            fixture_observer=host_test.provider,
        )

    return setup


def owned_admission(test, session):
    """Compose a real TrialAdmission over ``session`` from the association fixtures.

    Only their authoring data is reused. Their reservation, phase and input-version
    seams never take part.
    """
    with patch.object(associations.fixtures.HostSnapshotTests, 'setUp', _host_setup_for(session)):
        fixture = associations.AssociationTests()
        fixture.setUp()
    test.addCleanup(fixture.doCleanups)
    associated = fixture.create()
    revision = fixture.f.target['revision_id']
    bundle_id = session.assets.create_bundle(session.principal, [revision], event_key='query-base')[
        'bundle_id'
    ]
    public = {
        'event_key': 'query-start',
        'experiment_id': 'association-experiment',
        'contract_id': fixture.saved['contract_id'],
        'case_set_id': associated['case_set_id'],
        'case_id': 'case-1',
        'base_bundle_id': bundle_id,
        'candidate_bundle_id': bundle_id,
        'variant': 'baseline',
        'repeat': 1,
        'timeout_seconds': 120,
        'expected_context_generation': 1,
    }
    return fixture, TrialAdmission(fixture.host), public


# Prepended to the guarded worker source. It swaps in a fake engine and a fixed
# capture wrapper, while the real SDK client, its options, the transport builder and
# connect, and the original stdin write all run untouched. The only executable that
# ever starts is a copied cmd.exe, which cannot reach any provider.
_QUERY_FIXTURE = r"""
import builtins
import sys
import os
import asyncio
import json
import subprocess
import types

original_import = builtins.__import__
configured = False


def install(name, *args, **kwargs):
    global configured
    module = original_import(name, *args, **kwargs)
    if name == 'improvement_native_sdk' and not configured:
        configured = True
        assert os.environ.get('ANTHROPIC_API_KEY') == 'naota-native-qualification-dummy'
        from improvement_native_capture import NativeDebugInvocation as RealCapture
        import anyio

        class Output:
            def __init__(self, data):
                self.data = data

            async def receive(self, maximum=65536):
                if not self.data:
                    raise anyio.EndOfStream
                data, self.data = self.data, None
                return data

            async def aclose(self):
                pass

        class FixedCapture:
            def __init__(self, opener, **options):
                self.opener = opener
                self.options = options
                self.owner = None

            @property
            def process(self):
                return None if self.owner is None else self.owner.process

            async def __aenter__(self):
                return self

            async def open_process(self, argv, **kwargs):
                query = self.options['purpose'] == 'sdk_query'
                expected = (
                    None,
                    subprocess.list2cmdline(argv),
                    None,
                    None,
                    True,
                    0x08000006,
                    kwargs['env'],
                    kwargs['cwd'],
                    None,
                )

                def validate(actual):
                    assert (
                        actual[5] == 0x08000006
                        and actual[6] == kwargs['env']
                        and actual[7] == kwargs['cwd']
                    )
                    return self.options['validate_create'](expected)

                async def inert(command, **opts):
                    proc = await self.opener(command, **opts)
                    if not query:
                        data = (
                            b'2.1.99 (inert fixture)\n'
                            if argv[1:] in (['--version'], ['-v'])
                            else json.dumps(
                                dict(
                                    loggedIn=False,
                                    authMethod='fixture-unknown',
                                    apiProvider=None,
                                    subscriptionType=None,
                                )
                            ).encode()
                        )
                        # Let the real inert child finish and close its pipes first;
                        # only the fixed diagnostic answer is substituted.
                        await proc.wait()
                        if proc.stdout is not None:
                            await proc.stdout.aclose()
                        if proc.stderr is not None:
                            await proc.stderr.aclose()
                        proc = types.SimpleNamespace(
                            pid=proc.pid,
                            stdout=Output(data),
                            stderr=Output(b''),
                            wait=proc.wait,
                            aclose=proc.aclose,
                        )
                    return proc

                self.owner = RealCapture(inert, **{**self.options, 'validate_create': validate})
                await self.owner.__aenter__()
                command = [argv[0], '/d', '/q'] if query else [argv[0], '/d', '/c', 'exit 0']
                return await self.owner.open_process(command, **kwargs)

            async def aclose(self):
                if self.owner is not None:
                    await self.owner.aclose()

        module.NativeDebugInvocation = FixedCapture
    if name == 'improvement_claude':
        module._runtime_identity = lambda pin: dict(
            platform=sys.platform,
            managed_policy='absent',
            **{key: pin[key] for key in ('cli_hash', 'sdk_version', 'profile_hash')},
        )
    return module


builtins.__import__ = install


class InertEngine:
    def __init__(self, **kwargs):
        self.cwd = kwargs['cwd']
        self.session_id = None
        self._on_stderr = lambda text: None

    async def query(self, prompt):
        from claude_agent_sdk import SystemMessage
        from improvement_native_profile import _frame
        from improvement_store import _hash

        profile = self.trial_profile
        options = profile.options(self)
        await checkpoint('sdk')
        client = profile.create_client(options)
        transport = client._custom_transport
        try:
            await transport.connect()
            await profile.before_query()
            await checkpoint('input')
            await transport.write(_frame(prompt))
            await checkpoint('receive')
            sid = '11111111-1111-4111-8111-111111111111'
            for event in profile.observe(
                SystemMessage(subtype='init', data={'session_id': sid, 'tools': profile._tools()})
            ):
                yield event
            receipt = profile.installation_receipt(sid)
            yield dict(type='installation_receipt', receipt=receipt, hash=_hash(receipt))
            yield dict(
                type='terminal',
                subtype='success',
                is_error=False,
                artifact_status='missing',
                session_id=sid,
                actual_models=[],
            )
        finally:
            await transport.close()


sys.modules['claude_cli'] = types.SimpleNamespace(claude_engine=InertEngine)


async def checkpoint(phase):
    from pathlib import Path

    root = Path(os.environ['HOME']).parent.parent
    if (root / ('hold-' + phase)).exists():
        (root / ('started-' + phase)).write_bytes(b'owned fixture phase')
        while not (root / ('release-' + phase)).exists():
            await asyncio.sleep(0.005)
"""

# Diagnostic hooks spliced into copies of the guarded sources. Each entry is
# (file, text that must exist in the NAOTA source, text that replaces it).
_DIAGNOSTIC_SPLICES = (
    (
        'improvement_native_worker.py',
        'except Exception as error:\n            await _report_failure(',
        "except Exception as error:\n            with open(Path(owner._packet['qualification']['scope']['root']) / 'fixture-error.log','a') as diagnostic: diagnostic.write(type(error).__name__ + ':' + str(error) + '\\n'); diagnostic.flush()\n            await _report_failure(",
    ),
    (
        'improvement_native_sdk.py',
        "raise NativeSDKError('native_sdk_preflight_failed') from None",
        "import traceback\n            with open(Path(os.environ['HOME']).parent.parent / 'fixture-error.log','a') as diagnostic: diagnostic.write(traceback.format_exc()); diagnostic.flush()\n            raise NativeSDKError('native_sdk_preflight_failed') from None",
    ),
)

# Splices for the worker itself, applied after the query fixture is prepended.
_WORKER_SPLICES = (
    ('from __future__ import annotations', ''),
    (
        'if native_route: return 1',
        'if native_route:\n            import traceback\n            traceback.print_exc()\n            return 1',
    ),
)
_DRAIN_CHECKPOINT = (
    '"tool_denials": profile.denials})',
    '"tool_denials": profile.denials})\n    await checkpoint("drain")',
)

# Guarded sources the query phase loads beyond what the preflight fixture declared.
_QUERY_SOURCES = (
    'improvement_claude.py',
    'improvement_native_profile.py',
    'improvement_native_sdk.py',
    'improvement_sandbox.py',
    'improvement_worker.py',
    'improvement_qualification_protocol.py',
    'improvement_qualification_results.py',
    'improvement_qualification_session.py',
)
_PIN_FIELDS = ('cli_version', 'cli_hash', 'sdk_version', 'profile_version', 'profile_hash')


def _sha256_file(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _splice(path, find, insert):
    path.write_text(path.read_text(encoding='utf-8').replace(find, insert), encoding='utf-8')


def _guarded_worker_source():
    text = (SERVER / 'improvement_worker.py').read_text(encoding='utf-8')
    for find, insert in _WORKER_SPLICES:
        text = text.replace(find, insert)
    text = _QUERY_FIXTURE + '\n' + text
    return text.replace(*_DRAIN_CHECKPOINT)


def _recording_drain(chunks, start_read):
    """Drain coroutine that keeps every chunk the worker writes, for failure dumps."""

    async def drain(owner, source):
        while True:
            pending = owner._task(asyncio.to_thread(*start_read(owner, source)))
            chunk = await owner._wait(pending, owner._lifetime)
            if not chunk:
                return
            chunks.append(chunk)

    return drain


def _ownership_receipt(session, boundary):
    owner = boundary._guardian
    return {
        'phase': 'query' if hasattr(boundary, '_query_binding') else 'preflight',
        'worker': owner._worker_identity,
        'guardian': owner._guardian_identity,
        'closed': owner.closed,
        'native_drained': owner.native_drained,
        'worker_exit': getattr(owner, '_worker_exit_code', None),
        'guardian_exit': getattr(owner, '_guardian_exit_code', None),
        'boundary_state': boundary._owner_state,
        'host_operations': len(session._host_operations),
        'retained_native': len(session._owners),
        'retained_resources': len(session._attempt_resources),
        'pending_proofs': len(session._pending_proofs),
        'archive_disposed': not session.root.exists(),
    }


def _report(label, sort_keys=False, **fields):
    print(label, json.dumps(fields, sort_keys=sort_keys), flush=True)


def _engine_event_sent(context):
    packets = context['boundary']._qualification_packets.values()
    return any(packet['body']['type'] == 'engine_event' for packet in packets)


class _Gate:
    """Pause point for a patched call running on a worker thread.

    ``hold`` signals ``reached`` and then blocks (at most 90 seconds) until the test
    sets ``opened``.
    """

    def __init__(self):
        self.reached = threading.Event()
        self.opened = threading.Event()

    def hold(self):
        self.reached.set()
        self.opened.wait(90)


def _pause_before(gate, call):
    def paused(*args):
        gate.hold()
        return call(*args)

    return paused


def _pause_after(gate, call):
    def paused(*args):
        answer = call(*args)
        gate.hold()
        return answer

    return paused


# (replay, expiry) pairs for the direct runner hand-off refusal test.
_HANDOFF_CASES = (
    (False, False),
    (True, False),
    (False, True),
    (True, True),
    ('pending', False),
    ('pending', True),
)


@unittest.skipUnless(
    os.name == 'nt' and sys.flags.isolated, 'actual Windows native owners and isolated SDK'
)
class QualificationQueryTests(unittest.IsolatedAsyncioTestCase):
    cleanup_diagnostic = kernel_fixture.HostGuardianWindowsTests.cleanup_diagnostic
    persist = kernel_fixture.HostGuardianWindowsTests.persist

    # -- fixture lifecycle ---------------------------------------------------------

    async def cleanup(self):
        session = getattr(self, 'qualification', None)
        boundaries = []
        if session is not None:
            await session.aclose_queries()
            if session._native_parent is not None:
                boundaries.append(session._native_parent)
            for context in session._queries.values():
                if context['boundary'] is not None:
                    boundaries.append(context['boundary'])
        await preflight_fixture.QualificationKernelTests.cleanup(self)
        for boundary in boundaries:
            if boundary._guardian is not None:
                _report(
                    'ACTUAL_OWNERSHIP_RECEIPT',
                    sort_keys=True,
                    **_ownership_receipt(session, boundary),
                )

    async def asyncSetUp(self):
        await preflight_fixture.QualificationKernelTests.asyncSetUp(self)
        self.session = self.qualification
        # Guarded bootstrap with the real SDK importable. No installed CLI is picked
        # up: the one selected executable is cmd.
        for module_file in SERVER.glob('*.py'):
            shutil.copyfile(module_file, self.source / module_file.name)
        for name, find, insert in _DIAGNOSTIC_SPLICES:
            _splice(self.source / name, find, insert)
        (self.source / 'improvement_worker.py').write_text(
            _guarded_worker_source(), encoding='utf-8'
        )
        guarded = set(self.guardian['source']['files']) | set(_QUERY_SOURCES)
        self.guardian['source']['files'] = {
            name: _sha256_file(self.source / name) for name in guarded
        }
        # The SDK imports resolve, but this bootstrap is not a candidate or release
        # qualification. The full installed closure is checked by its own root gate,
        # and containment here comes from cmd.exe alone.
        site_packages = Path(sysconfig.get_path('purelib'))
        self.guardian['imports'] = dict(site_packages=str(site_packages), files={})
        self.policy['bootstrap']['imports'] = self.guardian['imports']
        # Every candidate scan hands back copies of these exact manifests.
        self.candidate['manifests'].update(guardian=self.guardian, trial=self.policy['bootstrap'])
        self.session.cleanup()
        from improvement_claude import profile_hash

        self.config['profile_hash'] = profile_hash()
        self.static['profile_hash'] = self.config['profile_hash']
        reviewed_key = (
            sys.platform,
            *(self.config[field] for field in _PIN_FIELDS),
            self.candidate['fingerprint'],
        )
        registry.REVIEWED_QUALIFICATION_CANDIDATES[reviewed_key] = 'b' * 64
        self._start_query_session()

    def _start_query_session(self):
        self.session = self.qualification = QS.QualificationSession.open(
            pin=self.config,
            endpoint='http://127.0.0.1:15432',
            expected_fingerprint=self.candidate['fingerprint'],
            lifetime_seconds=300,
            maximum_queries=1,
        )
        self.fixture, self.admission, self.public = owned_admission(self, self.session)

    async def reopen(self):
        await self.session.aclose_queries()
        self.session.cleanup()
        self._start_query_session()

    # -- running one trial ---------------------------------------------------------

    async def execute(self, public=None):
        import improvement_native_transport as transport

        chunks = []
        handle_drain = _recording_drain(chunks, lambda owner, handle: (owner._api.read, handle))
        stream_drain = _recording_drain(chunks, lambda owner, stream: (stream.read, 4096))
        try:
            with (
                patch.object(transport.GuardianSessionV2, '_drain_handle', handle_drain),
                patch.object(transport.GuardianSessionV2, '_drain_stream', stream_drain),
            ):
                return await self.session.run_trial(self.admission, public or self.public)
        except BaseException:
            self._dump_failure(chunks)
            raise

    def _dump_failure(self, chunks):
        print(
            'OWNED_INERT_WORKER_DIAGNOSTIC', b''.join(chunks).decode(errors='replace'), flush=True
        )
        error_log = self.session.root / 'fixture-error.log'
        if error_log.exists():
            print(error_log.read_text(), flush=True)
        boundary = self.session._native_parent
        if boundary is None or boundary._guardian is None:
            return
        guardian = boundary._guardian
        print(
            'OWNER_STATE',
            boundary._owner_state,
            'GUARDS',
            len(guardian._guards),
            'OFFER',
            guardian._offer is not None,
            'WORKER',
            guardian._worker_identity,
            'FAILURE',
            repr(guardian._failure),
            flush=True,
        )

    # -- small readers -------------------------------------------------------------

    async def wait_event(self, event):
        async with asyncio.timeout(90):
            while not event.is_set():
                await asyncio.sleep(0.005)

    def _scalar(self, sql, *params):
        with closing(self.session.assets.store._conn()) as connection:
            return connection.execute(sql, params).fetchone()[0]

    def events(self, operation):
        return self._scalar('SELECT COUNT(*) FROM improvement_events WHERE operation=?', operation)

    def _stored(self, assets, principal, subject_id, attempt):
        from improvement_qualification_results import QualificationQueryResults

        return QualificationQueryResults.read_stored(
            assets,
            principal,
            kind='trial',
            subject_id=subject_id,
            attempt=attempt,
            expected_run_hash=self.session.run_hash,
        )

    def read_result(self, result):
        return self._stored(
            self.session.assets, self.session.principal, result.subject_id, result.attempt
        )

    def _first_context(self):
        return next(iter(self.session._queries.values()))

    def _ledger_call(self, context):
        return self.admission.trials.ledger.get(context['link']['call_id'])

    def _intercept_events(self, before=None, after=None):
        """Patch the event append; ``before`` may veto an operation, ``after`` sees it land."""
        append = self.session.assets._event

        def intercepted(connection, principal, key, operation, request, result):
            if before is not None:
                before(operation)
            answer = append(connection, principal, key, operation, request, result)
            if after is not None:
                after(operation)
            return answer

        return patch.object(self.session.assets, '_event', intercepted)

    @staticmethod
    async def _cancel_twice(task):
        task.cancel()
        await asyncio.sleep(0.005)
        task.cancel()

    # -- manual trial preparation --------------------------------------------------

    async def _prepared_trial(self, repeat):
        """Admit, claim, materialize and prepare one trial; return (row, lease token)."""
        from improvement_trial_runner import _settled_call as settled

        principal = self.session.principal
        trials = self.admission.trials
        request = {**self.public, 'event_key': 'prepared-' + str(repeat), 'repeat': repeat}
        admitted = await settled(
            self.admission.admit_qualification, self.session, principal, request
        )
        trial_id = admitted.trial_id
        fresh = await settled(trials.get, principal, trial_id)
        claimed = await settled(
            trials.claim, principal, trial_id, expected_generation=fresh['generation']
        )
        lease = claimed['lease_token']
        baseline = await settled(self.admission.host.context_loader, principal, admitted.request)
        manifest = await settled(
            trials.materialize,
            principal,
            trial_id,
            expected_generation=claimed['generation'],
            lease_token=lease,
            baseline_context=baseline,
        )
        self.assertEqual(manifest['version'], 5)
        receipt = await settled(trials.workspace.prepare, trial_id, 1, manifest)
        ready = await settled(
            trials.prepared,
            principal,
            trial_id,
            expected_generation=claimed['generation'],
            lease_token=lease,
            receipt=receipt,
        )
        return ready, lease

    async def _discard_trial(self, row, lease):
        from improvement_trial_runner import _settled_call as settled

        principal = self.session.principal
        trials = self.admission.trials
        trial_id = row['trial_id']
        latest = await settled(trials.get, principal, trial_id)
        await settled(
            trials.abort,
            principal,
            trial_id,
            expected_generation=latest['generation'],
            lease_token=lease,
            reason='cancelled',
        )
        await settled(trials.cleanup_terminal, principal, trial_id)

    def _bind(self, row, lease, principal=None):
        return self.session._query_binding(
            self.admission.trials,
            principal or self.session.principal,
            row['trial_id'],
            expected_generation=row['generation'],
            lease_token=lease,
        )

    # -- end to end ----------------------------------------------------------------

    async def test_product_admission_refuses_but_owned_query_stores_cold_result(self):
        session = self.session
        principal = session.principal
        # RED first: the real owner preparation and source are valid, and still the
        # ordinary product admission refuses this pin, honestly.
        with closing(session.assets.store._conn()) as connection:
            plan, request, split, _ = self.admission._prepare(connection, principal, self.public)
            self.admission._available(connection, principal.brain_id, self.public, plan, request)
        self.admission.host.live_guard(principal, request)
        self.assertIn(split, ('tuning', 'qualification', 'regression'))
        with self.assertRaisesRegex(ValueError, 'trial_native_unavailable'):
            self.admission.admit(principal, self.public)
        self.assertEqual(self._scalar('SELECT COUNT(*) FROM agent_calls'), 0)
        print(
            'INTEGRATED_RED_VALID_REAL_OWNER ordinary product refusal; zero reserved calls',
            flush=True,
        )

        result = await self.execute()
        self.assertEqual(result.domain, 'qualification')
        self.assertIs(result.supported, False)
        self.assertIs(result.account_ready, False)
        self.assertIs(result.business_proof, False)
        self.assertFalse(hasattr(result, 'capability_hash'))
        session.close()
        cold_assets, cold_principal = session.open_forensic(
            session.root, expected_run_hash=session.run_hash
        )
        self.assertEqual(self._stored(cold_assets, cold_principal, result.subject_id, 1), result)

    async def test_worker_profile_decisions_and_replay_of_baseline5_trial(self):
        result = await self.execute()
        context = self.session._queries[(result.subject_id, 1)]
        boundary = context['boundary']
        guardian = boundary._guardian
        self.assertEqual(context['manifest']['version'], 5)
        self.assertEqual(
            guardian._allowed, {'adapter_version', 'auth_status', 'sdk_version', 'query'}
        )
        self.assertEqual(boundary._qualification_seed['qualification']['version'], 2)
        self.assertTrue(guardian.closed and guardian.native_drained)
        self.assertEqual((guardian._worker_exit_code, guardian._guardian_exit_code), (0, 0))
        self.assertEqual(self.events('native_image_decision'), 6)
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(result.input_delivery_hash, context['completion'].input_delivery_hash)
        self.assertIn(('id', 'native_qualification'), result.checks[2])
        self.assertFalse(self.session._host_operations or self.session._owners)
        self.assertIsNone(self._scalar('SELECT result_json FROM improvement_trial_attempts'))
        for table in (
            'improvement_trial_artifacts',
            'improvement_trial_receipts',
            'improvement_trial_results',
        ):
            self.assertEqual(self._scalar('SELECT COUNT(*) FROM ' + table), 0)
        # A real replay answers from the immutable cold result; no new owner starts.
        self.assertEqual(await self.execute(), result)
        self.assertEqual(self.events('native_qualification_attempt'), 1)

    # -- binding authority ---------------------------------------------------------

    async def test_two_racing_bindings_spend_the_single_query_budget_once(self):
        await self.session.verify_native()
        pairs = [await self._prepared_trial(repeat) for repeat in (1, 2)]

        def try_bind(pair):
            try:
                return self._bind(*pair)
            except PermissionError as error:
                return str(error)

        def race_both():
            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(try_bind, pairs))

        try:
            outcomes = await asyncio.to_thread(race_both)
            winners = sum(type(outcome) is QS.QualificationQueryBinding for outcome in outcomes)
            self.assertEqual(winners, 1, outcomes)
            self.assertIn('qualification_query_budget_exhausted', outcomes)
            self.assertEqual(self.events('native_qualification_attempt'), 1)
            self.assertFalse(self.session._owners)
        finally:
            for row, lease in pairs:
                await self._discard_trial(row, lease)

    async def test_foreign_principal_and_forged_binding_never_reach_native_guards(self):
        import improvement_native_parent as parent
        from resonance_store import Principal

        await self.session.verify_native()
        row, lease = await self._prepared_trial(1)
        try:
            with self.assertRaises(PermissionError):
                self._bind(row, lease, principal=Principal('owner', 'owner', 'foreign'))
            genuine = self._bind(row, lease)
            # Same fields with a different request hash, re-signed so the
            # authority hash is internally consistent.
            forged = asdict(genuine)
            forged['request_hash'] = 'c' * 64
            forged['authority_hash'] = IM._hash(
                {field: value for field, value in forged.items() if field != 'authority_hash'}
            )
            spoof = object.__new__(QS.QualificationQueryBinding)
            for field, value in forged.items():
                object.__setattr__(spoof, field, value)
            boundary_for = parent.NativeParentBoundary.for_qualification_query
            with patch(
                'improvement_native_transport.GuardianSessionV2._prepare_guards',
                side_effect=AssertionError('no native acquisition'),
            ):
                with self.assertRaises(PermissionError):
                    boundary_for(self.session, spoof)
                with self.assertRaises(PermissionError):
                    boundary_for(self.session, copy.copy(genuine))
            self.assertFalse(self.session._owners)
        finally:
            await self._discard_trial(row, lease)

    # -- ordering around the engine start ACK -------------------------------------

    async def test_ledger_commit_then_ack_then_recorder_finish_ordering(self):
        from improvement_telemetry import NativeUsageRecorder
        from improvement_native_transport import GuardianSessionV2

        trials = self.admission.trials
        commit_gate, finish_gate = _Gate(), _Gate()
        start_engine = trials.start_engine
        send_worker = GuardianSessionV2.send_worker
        finish = NativeUsageRecorder.finish
        order = []

        def held_commit(*args, **kwargs):
            commit_gate.hold()
            committed = start_engine(*args, **kwargs)
            order.append('commit')
            return committed

        async def checked_ack(owner, body):
            boundary = owner._qualification_boundary
            if boundary is not None and hasattr(boundary, '_query_binding'):
                context = boundary._qualification._query_context(boundary._query_binding)
                self.assertIs(type(context.get('recorder')), NativeUsageRecorder)
                self.assertIsNotNone(trials.ledger.get(context['link']['call_id'])['engine_at'])
                order.append('ack')
            return await send_worker(owner, body)

        def held_finish(recorder, status):
            finish_gate.hold()
            finished = finish(recorder, status)
            order.append('finish')
            return finished

        with (
            patch.object(trials, 'start_engine', held_commit),
            patch.object(GuardianSessionV2, 'send_worker', checked_ack),
            patch.object(NativeUsageRecorder, 'finish', held_finish),
        ):
            task = asyncio.create_task(self.execute())
            try:
                await self.wait_event(commit_gate.reached)
                context = self._first_context()
                self.assertIsNone(context['boundary']._guardian._ack_task)
                self.assertIsNone(self._ledger_call(context)['engine_at'])
                self.assertFalse(_engine_event_sent(context))
            finally:
                commit_gate.opened.set()
            try:
                await self.wait_event(finish_gate.reached)
                self.assertEqual(self.events('native_qualification_query_evidence'), 0)
                self.assertEqual(order, ['commit', 'ack'])
            finally:
                finish_gate.opened.set()
            result = await task
        self.assertEqual(order, ['commit', 'ack', 'finish'])
        completion = self.session._queries[(result.subject_id, 1)]['completion']
        ack_record = json.loads(completion.ack)
        self.assertTrue(ack_record['ack_send_complete'])
        self.assertEqual(ack_record['engine_at'], result.engine_at)

    async def test_closing_before_ack_send_keeps_prompt_undelivered(self):
        from improvement_native_transport import GuardianSessionV2

        send_worker = GuardianSessionV2.send_worker

        async def close_then_send(owner, body):
            self.session.close()
            return await send_worker(owner, body)

        with patch.object(GuardianSessionV2, 'send_worker', close_then_send):
            with self.assertRaises(BaseException):
                await self.execute()
        context = self._first_context()
        self.assertIsNone(context['boundary']._ack_witness)
        self.assertFalse(context['boundary']._guardian._accounting_acknowledged)
        self.assertFalse(_engine_event_sent(context))
        call = self._ledger_call(context)
        self.assertIsNotNone(call['engine_at'])
        self.assertEqual(call['status'], 'interrupted')
        self.assertEqual(self.events('native_qualification_query_result'), 0)

    async def test_call_settled_by_recorder_blocks_ack_and_prompt(self):
        from improvement_telemetry import NativeUsageRecorder

        construct = NativeUsageRecorder.__init__

        def settle_on_creation(recorder, ledger, call_id, *args, **kwargs):
            construct(recorder, ledger, call_id, *args, **kwargs)
            self.assertTrue(ledger.settle(call_id, 'interrupted'))

        with patch.object(NativeUsageRecorder, '__init__', settle_on_creation):
            with self.assertRaises(Exception):
                await self.execute()
        context = self._first_context()
        self.assertIsNone(context['boundary']._ack_witness)
        self.assertFalse(context['boundary']._guardian._accounting_acknowledged)
        self.assertFalse(_engine_event_sent(context))

    async def test_ack_with_unknown_delivery_is_charged_and_not_resent(self):
        from improvement_private_channel import PrivateWorkerChannelV2

        send = PrivateWorkerChannelV2.send
        ack_sequences = []

        async def send_then_fail(channel, body):
            sent = await send(channel, body)
            if channel._role == 'host' and body['type'] == 'engine_start_ack':
                ack_sequences.append(sent['sequence'])
                raise OSError('fixture ambiguous completed private ACK')
            return sent

        with patch.object(PrivateWorkerChannelV2, 'send', send_then_fail):
            with self.assertRaises(Exception):
                await self.execute()
        self.assertEqual(ack_sequences, [1])
        context = self._first_context()
        self.assertIsNone(context['boundary']._ack_witness)
        call = self._ledger_call(context)
        self.assertIsNotNone(call['engine_at'])
        self.assertEqual(call['status'], 'interrupted')
        with self.assertRaises(Exception):
            await self.execute()
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 0)

    # -- staging, cleanup and pending proofs ---------------------------------------

    async def test_staged_evidence_before_cleanup_is_not_a_final_result(self):
        workspace = self.admission.trials.workspace
        gate = _Gate()
        with patch.object(workspace, 'cleanup', _pause_before(gate, workspace.cleanup)):
            task = asyncio.create_task(self.execute())
            try:
                await self.wait_event(gate.reached)
                context = self._first_context()
                binding = context['binding']
                self.assertTrue(Path(context['receipt']['path']).exists())
                self.assertEqual(self.events('native_qualification_query_evidence'), 1)
                self.assertEqual(self.events('native_qualification_query_result'), 0)
                with self.assertRaises(Exception):
                    self._stored(self.session.assets, self.session.principal, binding.subject_id, 1)
                self.assertEqual(self._ledger_call(context)['status'], 'ok')
                await self._cancel_twice(task)
            finally:
                gate.opened.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIs(self.session._pending_proofs.get((binding.subject_id, 1)), context)
        self.assertIsNotNone(context['cleanup'])
        self.assertEqual(self.events('native_qualification_query_result'), 0)
        call_id = context['link']['call_id']
        result = await self.execute()
        self.assertEqual(result.call_id, call_id)
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertFalse(self.session._pending_proofs)
        self.assertEqual(self.read_result(result), result)

    async def test_unsaved_native_evidence_pins_workspace_and_handles(self):
        from improvement_native_parent import NativeParentBoundary

        workspace = self.admission.trials.workspace
        save_preflight = NativeParentBoundary._save_preflight
        cleanup_calls = []
        release_calls = []
        failed_saves = []
        first_seen = []

        def unresolved_save(boundary, *args):
            if not hasattr(boundary, '_query_binding'):
                return save_preflight(boundary, *args)
            binding = boundary._query_binding
            resource = self.session._attempt_resources[(binding.subject_id, binding.attempt)]
            if not first_seen:
                first_seen.extend((resource, resource['lifetime'][0]))
            failed_saves.append(boundary)
            raise OSError('owned evidence store unavailable')

        def refuse_cleanup(*args):
            cleanup_calls.append(args)
            raise OSError('test prevents deletion while native evidence is unknown')

        def refuse_release(handles):
            release_calls.append(handles)
            raise OSError('test prevents releasing original unresolved lifetime')

        try:
            with (
                patch.object(NativeParentBoundary, '_save_preflight', unresolved_save),
                patch.object(workspace, 'cleanup', refuse_cleanup),
                patch.object(workspace, 'release_execution', refuse_release),
            ):
                with self.assertRaises(Exception):
                    await self.execute()
                context = self._first_context()
                boundary = context['boundary']
                resource = self.session._attempt_resources[(context['identifier'], 1)]
                handles = resource['lifetime'][0]
                kept = Path(context['receipt']['path'])
                _report(
                    'FIX1_UNRESOLVED_NATIVE',
                    state=boundary._owner_state,
                    evidence_settled=boundary._evidence_settled,
                    workspace=str(kept),
                    handles=[id(handle) for handle in handles],
                    closed=[handle.closed for handle in handles],
                    cleanup_calls=len(cleanup_calls),
                    release_calls=len(release_calls),
                    close_failures=len(failed_saves),
                )
                self.assertGreaterEqual(len(failed_saves), 2)
                self.assertEqual(boundary._owner_state, 'RETAINED_UNKNOWN')
                self.assertFalse(boundary._evidence_settled)
                self.assertEqual(cleanup_calls, [])
                self.assertEqual(release_calls, [])
                self.assertIs(resource, first_seen[0])
                self.assertIs(handles, first_seen[1])
                self.assertTrue(kept.is_dir())
                self.assertTrue(all(not handle.closed for handle in handles))
                with self.assertRaisesRegex(RuntimeError, 'owners_unsettled'):
                    self.session.cleanup()
        finally:
            await self.session.aclose_queries()
        self.assertFalse(kept.exists())
        self.assertTrue(all(handle.closed for handle in handles))
        self.assertEqual(boundary._owner_state, 'DETACHED')
        self.assertFalse(self.session._attempt_resources or self.session._owners)

    async def test_losing_claim_on_same_trial_leaves_preparation_alone(self):
        from improvement_trial_runner import TrialRunner

        await self.session.verify_native()
        admitted = await asyncio.to_thread(
            self.admission.admit_qualification, self.session, self.session.principal, self.public
        )
        trials = self.admission.trials
        workspace = trials.workspace
        prepare, claim = workspace.prepare, trials.claim
        gate = _Gate()
        cleanup_calls = []
        release_calls = []
        refusals = []
        receipts = []

        def held_prepare(*args):
            receipt = prepare(*args)
            receipts.append(receipt)
            gate.hold()
            return receipt

        def blocked_cleanup(*args):
            cleanup_calls.append(args)
            raise OSError('RED guard preserves active prepared workspace')

        def blocked_release(handles):
            release_calls.append(handles)
            raise OSError('RED guard preserves original active lifetime')

        def recorded_claim(*args, **kwargs):
            try:
                return claim(*args, **kwargs)
            except IM.ConflictError as error:
                refusals.append(str(error))
                raise

        winner = TrialRunner.for_qualification(self.session, self.admission)
        loser = TrialRunner.for_qualification(self.session, self.admission)
        principal = self.session.principal
        with patch.object(workspace, 'prepare', held_prepare):
            task = asyncio.create_task(winner.run_qualification(principal, admitted.trial_id))
            try:
                await self.wait_event(gate.reached)
                key = (admitted.trial_id, 1)
                resource = self.session._attempt_resources[key]
                handles = resource['lifetime'][0]
                prepared_path = Path(receipts[0]['path'])
                self.assertNotIn(key, self.session._queries)
                with (
                    patch.object(workspace, 'cleanup', blocked_cleanup),
                    patch.object(workspace, 'release_execution', blocked_release),
                    patch.object(trials, 'claim', recorded_claim),
                ):
                    with self.assertRaises(Exception):
                        await loser.run_qualification(principal, admitted.trial_id)
                _report(
                    'FIX2_LOSING_CLAIM',
                    claim_refusals=refusals,
                    cleanup_calls=len(cleanup_calls),
                    release_calls=len(release_calls),
                    workspace=str(prepared_path),
                    handles=[id(handle) for handle in handles],
                    closed=[handle.closed for handle in handles],
                    original_task_done=task.done(),
                    query_bound=key in self.session._queries,
                )
                self.assertEqual(len(refusals), 1)
                self.assertEqual(cleanup_calls, [])
                self.assertEqual(release_calls, [])
                self.assertIs(self.session._attempt_resources[key], resource)
                self.assertIs(resource['lifetime'][0], handles)
                self.assertTrue(prepared_path.is_dir())
                self.assertTrue(all(not handle.closed for handle in handles))
                self.assertFalse(task.done())
            finally:
                gate.opened.set()
                result = await task
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 1)
        self.assertEqual(self.read_result(result), result)
        self.assertFalse(prepared_path.exists())
        self.assertTrue(all(handle.closed for handle in handles))
        self.assertFalse(self.session._attempt_resources)

    async def test_rival_run_cannot_take_over_active_finalizer(self):
        for index, replay in enumerate((False, True)):
            with self.subTest(retained_replay=replay):
                if index:
                    await self.reopen()
                await self._race_active_finalizer(replay)

    async def _race_active_finalizer(self, replay):
        """Second runner arrives while the first one is inside its finalizer cleanup."""
        from improvement_trial_runner import TrialRunner

        await self.session.verify_native()
        principal = self.session.principal
        admitted = await asyncio.to_thread(
            self.admission.admit_qualification, self.session, principal, self.public
        )
        trials = self.admission.trials
        workspace = trials.workspace
        first = TrialRunner.for_qualification(self.session, self.admission)
        second = TrialRunner.for_qualification(self.session, self.admission)
        if replay:
            # Leave a committed finalizer behind so the next run is a retained replay.
            with patch.object(
                workspace, 'cleanup', side_effect=OSError('retain committed finalizer')
            ):
                with self.assertRaises(Exception):
                    await first.run_qualification(principal, admitted.trial_id)
        cleanup, release = workspace.cleanup, workspace.release_execution
        gate = _Gate()
        cleanup_calls = []
        release_calls = []

        def single_cleanup(*args):
            cleanup_calls.append(args)
            if len(cleanup_calls) > 1:
                raise OSError('RED guard blocks duplicate finalizer deletion')
            gate.hold()
            return cleanup(*args)

        def release_once_opened(handles):
            release_calls.append(handles)
            if not gate.opened.is_set():
                raise OSError('RED guard blocks rival lifetime release')
            return release(handles)

        with (
            patch.object(workspace, 'cleanup', single_cleanup),
            patch.object(workspace, 'release_execution', release_once_opened),
        ):
            task = asyncio.create_task(first.run_qualification(principal, admitted.trial_id))
            try:
                await self.wait_event(gate.reached)
                key = (admitted.trial_id, 1)
                resource = self.session._attempt_resources[key]
                handles = resource['lifetime'][0]
                finalizing = Path(self.session._queries[key]['receipt']['path'])
                closed_before = [handle.closed for handle in handles]
                self.assertEqual(self.events('native_qualification_query_evidence'), 1)
                self.assertEqual(trials.get(principal, admitted.trial_id)['status'], 'completed')
                with self.assertRaises(Exception):
                    await second.run_qualification(principal, admitted.trial_id)
                _report(
                    'FIX2_ACTIVE_FINALIZER',
                    retained_replay=replay,
                    cleanup_calls=len(cleanup_calls),
                    release_calls=len(release_calls),
                    handles=[id(handle) for handle in handles],
                    closed=[handle.closed for handle in handles],
                    original_task_done=task.done(),
                    workspace=str(finalizing),
                )
                self.assertEqual(len(cleanup_calls), 1)
                self.assertEqual(release_calls, [])
                self.assertIs(self.session._attempt_resources[key], resource)
                self.assertIs(resource['lifetime'][0], handles)
                self.assertEqual([handle.closed for handle in handles], closed_before)
                if not replay:
                    self.assertTrue(all(not handle.closed for handle in handles))
                self.assertTrue(finalizing.is_dir())
                self.assertFalse(task.done())
            finally:
                gate.opened.set()
                result = await task
        self.assertEqual(len(cleanup_calls), 1)
        self.assertEqual(len(release_calls), 1)
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 1)
        self.assertEqual(self.read_result(result), result)
        self.assertFalse(finalizing.exists())
        self.assertTrue(all(handle.closed for handle in handles))
        self.assertFalse(self.session._attempt_resources or self.session._pending_proofs)

    async def test_cancel_during_stage_cleanup_records_only_diagnostic(self):
        trials = self.admission.trials
        gate = _Gate()
        with patch.object(
            trials.workspace, 'cleanup', _pause_before(gate, trials.workspace.cleanup)
        ):
            task = asyncio.create_task(self.execute())
            try:
                await self.wait_event(gate.reached)
                context = self._first_context()
                self.assertEqual(self.events('native_qualification_query_evidence'), 1)
                self.assertEqual(self._ledger_call(context)['status'], 'ok')
                await self._cancel_twice(task)
            finally:
                gate.opened.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertIs(self.session._pending_proofs.get((context['identifier'], 1)), context)
        self.session.close()
        await self.session.aclose_queries()
        self.assertEqual(self.events('native_qualification_query_cleanup_diagnostic'), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 0)
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertFalse(
            self.session._pending_proofs or self.session._attempt_resources or self.session._owners
        )

    async def test_failed_cleanup_after_commit_replays_the_same_proof(self):
        workspace = self.admission.trials.workspace
        with patch.object(workspace, 'cleanup', side_effect=OSError('post-stage cleanup failed')):
            with self.assertRaises(Exception):
                await self.execute()
        context = self._first_context()
        key = (context['identifier'], 1)
        self.assertEqual(self.events('native_qualification_query_evidence'), 1)
        self.assertIs(self.session._pending_proofs.get(key), context)
        self.assertIn(key, self.session._attempt_resources)
        self.assertIsNone(context['cleanup'])
        call_id = context['link']['call_id']
        result = await self.execute()
        self.assertEqual(result.call_id, call_id)
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.events('native_qualification_query_evidence'), 1)
        self.assertEqual(self.read_result(result), result)
        self.assertFalse(self.session._pending_proofs or self.session._attempt_resources)

    async def test_rolled_back_stage_keeps_no_pending_proof(self):
        def roll_back_stage(operation):
            if operation == 'native_qualification_query_evidence':
                raise OSError('stage transaction rolled back')

        with self._intercept_events(before=roll_back_stage):
            with self.assertRaises(Exception):
                await self.execute()
        context = self._first_context()
        self.assertIsNotNone(context['stage'])
        self.assertEqual(self.events('native_qualification_query_evidence'), 0)
        self.assertFalse(self.session._pending_proofs)
        await self.session.aclose_queries()
        self.assertEqual(self.events('native_qualification_query_cleanup_diagnostic'), 0)
        self.assertEqual(self.events('native_qualification_query_result'), 0)

    # -- hand-off revocation ------------------------------------------------------

    async def test_runner_refuses_handoff_once_authority_is_revoked(self):
        for index, (replay, expiry) in enumerate(_HANDOFF_CASES):
            with self.subTest(replay=replay, expiry=expiry):
                if index:
                    await self.reopen()
                await self._refused_handoff(replay, expiry)

    async def _refused_handoff(self, replay, expiry):
        """Revoke authority right after the off-loop call returns a result.

        ``expiry`` moves the clock past the session deadline; otherwise the reviewed
        candidate registry is emptied. Either way the runner must refuse to hand
        the result over, while the stored result stays readable.
        """
        import improvement_trial_runner as runner_module
        from improvement_qualification_results import QualificationQueryResult

        await self.session.verify_native()
        principal = self.session.principal
        admitted = await asyncio.to_thread(
            self.admission.admit_qualification, self.session, principal, self.public
        )
        runner = runner_module.TrialRunner.for_qualification(self.session, self.admission)
        if replay == 'pending':

            def refuse_final(operation):
                if operation == 'native_qualification_query_result':
                    raise OSError('owned pending-proof fixture')

            with self._intercept_events(before=refuse_final):
                with self.assertRaises(OSError):
                    await runner.run_qualification(principal, admitted.trial_id)
            self.assertEqual(len(self.session._pending_proofs), 1)
        elif replay:
            await runner.run_qualification(principal, admitted.trial_id)
        settled = runner_module._settled_call
        saved_reviews = {}
        clock_patches = []
        results = []

        async def revoke_after_thread(callback, *args, **kwargs):
            answer = await settled(callback, *args, **kwargs)
            if type(answer) is QualificationQueryResult:
                results.append(answer)
                if expiry:
                    clock_patches.append(
                        patch.object(
                            QS.time, 'time', return_value=self.session._scope['deadline_at'] + 1
                        )
                    )
                    clock_patches[-1].start()
                else:
                    saved_reviews.update(registry.REVIEWED_QUALIFICATION_CANDIDATES)
                    registry.REVIEWED_QUALIFICATION_CANDIDATES.clear()
            return answer

        try:
            with patch.object(runner_module, '_settled_call', revoke_after_thread):
                with self.assertRaises(PermissionError):
                    await runner.run_qualification(principal, admitted.trial_id)
        finally:
            for clock in reversed(clock_patches):
                clock.stop()
            registry.REVIEWED_QUALIFICATION_CANDIDATES.update(saved_reviews)
        self.assertEqual(len(results), 1)
        result = results[0]
        self.assertEqual(self.read_result(result), result)
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 1)
        _report(
            'FIX1_DIRECT_HANDOFF',
            replay=replay,
            expiry=expiry,
            refused=True,
            historical_call=result.call_id,
            attempts=1,
            finals=1,
        )

    async def test_failed_final_append_retries_from_pending_proof(self):
        failures = []

        def fail_first_final(operation):
            if operation == 'native_qualification_query_result' and not failures:
                failures.append(True)
                raise OSError('fixture immutable append failure')

        with self._intercept_events(before=fail_first_final):
            with self.assertRaisesRegex(OSError, 'append failure'):
                await self.execute()
        self.assertEqual(len(self.session._pending_proofs), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 0)
        self.assertIsNotNone(self._first_context()['cleanup'])
        result = await self.execute()
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 1)
        self.assertFalse(self.session._pending_proofs)
        self.assertEqual(self.read_result(result), result)

    async def test_review_revoked_during_final_write_blocks_publication(self):
        import improvement_qualification_results as results

        write = results._write
        saved_reviews = {}

        def write_then_revoke(assets, principal, value):
            envelope = write(assets, principal, value)
            if type(value) is dict and 'result' in value:
                saved_reviews.update(registry.REVIEWED_QUALIFICATION_CANDIDATES)
                registry.REVIEWED_QUALIFICATION_CANDIDATES.clear()
            return envelope

        try:
            with patch.object(results, '_write', write_then_revoke):
                with self.assertRaises(PermissionError):
                    await self.execute()
            self.assertEqual(self.events('native_qualification_query_result'), 0)
            self.assertEqual(len(self.session._pending_proofs), 1)
        finally:
            registry.REVIEWED_QUALIFICATION_CANDIDATES.update(saved_reviews)
        result = await self.execute()
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.read_result(result), result)

    # -- cold result reads --------------------------------------------------------

    async def test_cold_read_after_workspace_removal_matches_ledger_call(self):
        result = await self.execute()
        context = self.session._queries[(result.subject_id, 1)]
        self.assertFalse(Path(context['receipt']['path']).exists())
        self.assertEqual(
            self.admission.trials.ledger.get(result.call_id)['engine_at'], result.engine_at
        )
        self.session.close()
        cold_assets, cold_principal = self.session.open_forensic(
            self.session.root, expected_run_hash=self.session.run_hash
        )
        with (
            patch.object(QS, 'observe_release', side_effect=AssertionError('cold source scan')),
            patch.object(QS, '_runtime_identity', side_effect=AssertionError('cold runtime')),
        ):
            self.assertEqual(
                self._stored(cold_assets, cold_principal, result.subject_id, 1), result
            )
        trials = self.admission.trials
        for reader in (trials.read_result, trials.read_artifact, trials.read_receipt):
            with self.assertRaises(PermissionError):
                reader(self.session.principal, result.subject_id, 1)

    async def test_cold_read_fails_on_missing_blob_or_ledger_drift(self):
        result = await self.execute()
        from improvement_qualification_results import _stored, _read, _FINAL, _identity

        assets = self.session.assets
        principal = self.session.principal
        with closing(assets.store._conn()) as connection:
            trace_json = connection.execute(
                'SELECT blob_hashes_json FROM improvement_trial_observations LIMIT 1'
            ).fetchone()[0]
            decision_json = connection.execute(
                "SELECT result_json FROM improvement_events WHERE operation='native_image_decision' LIMIT 1"
            ).fetchone()[0]
            final, _ = _stored(
                assets,
                principal,
                connection,
                _FINAL,
                _identity(self.session.run_hash, 'trial', result.subject_id, 1),
            )
        # One blob from each evidence family: the trace, an image decision and the
        # cleanup record. Removing any one of them must break the cold read.
        for digest in (
            json.loads(trace_json)[0],
            json.loads(decision_json)['blob_hashes'][0],
            final['cleanup']['blob_hashes'][0],
        ):
            blob = assets.blobs._path(principal.brain_id, digest)
            saved = blob.read_bytes()
            try:
                blob.unlink()
                with self.assertRaises(Exception):
                    self.read_result(result)
            finally:
                blob.write_bytes(saved)
        # Drift the ledger join by one tick, then restore it exactly.
        with assets.store._Tx(assets.store) as connection:
            connection.execute(
                'UPDATE agent_calls SET engine_at=engine_at+1 WHERE id=?', (result.call_id,)
            )
        with self.assertRaises(Exception):
            self.read_result(result)
        with assets.store._Tx(assets.store) as connection:
            connection.execute(
                'UPDATE agent_calls SET engine_at=? WHERE id=?', (result.engine_at, result.call_id)
            )
        self.assertEqual(self.read_result(result), result)

    # -- host operations, close and cancellation ----------------------------------

    async def test_close_while_admitting_keeps_host_operation_owned(self):
        await self.session.verify_native()
        gate = _Gate()
        admit = _pause_before(gate, self.admission.admit_qualification)
        with patch.object(self.admission, 'admit_qualification', admit):
            task = asyncio.create_task(self.execute())
            try:
                await self.wait_event(gate.reached)
                self.session.close()
                task.cancel()
                task.cancel()
                await asyncio.sleep(0.025)
                self.assertIn(task, self.session._host_operations)
                with self.assertRaises(RuntimeError):
                    self.session.cleanup()
            finally:
                gate.opened.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.session._host_operations or self.session._owners)
        self.assertEqual(self.events('native_qualification_attempt'), 0)

    async def test_parked_second_attempt_outlives_first_publication(self):
        await self.session.verify_native()
        admit = self.admission.admit_qualification
        gate = _Gate()

        def hold_second_repeat(session, principal, public):
            admitted = admit(session, principal, public)
            if public['repeat'] == 2:
                gate.hold()
            return admitted

        with patch.object(self.admission, 'admit_qualification', hold_second_repeat):
            second = asyncio.create_task(
                self.execute({**self.public, 'event_key': 'second-host', 'repeat': 2})
            )
            try:
                await self.wait_event(gate.reached)
                first = await self.execute()
                self.assertEqual(self.read_result(first), first)
                self.assertIn(second, self.session._host_operations)
                with self.assertRaises(RuntimeError):
                    self.session.cleanup()
            finally:
                gate.opened.set()
            with self.assertRaises(asyncio.CancelledError):
                await second
        self.assertFalse(self.session._host_operations)
        with closing(self.session.assets.store._conn()) as connection:
            statuses = connection.execute('SELECT status FROM agent_calls ORDER BY id')
            self.assertEqual([row[0] for row in statuses], ['refunded', 'ok'])

    async def test_cancel_storm_during_prepare_keeps_lifetime_until_cleanup(self):
        from improvement_sandbox import WorkspaceCleanupError

        await self.session.verify_native()
        trials = self.admission.trials
        cleanup = trials.workspace.cleanup
        gate = _Gate()
        failures = []

        def fail_first_cleanup(*args):
            if not failures:
                failures.append(True)
                raise OSError('fixture cleanup incomplete')
            return cleanup(*args)

        try:
            with (
                patch.object(
                    trials.workspace, 'prepare', _pause_after(gate, trials.workspace.prepare)
                ),
                patch.object(trials.workspace, 'cleanup', fail_first_cleanup),
            ):
                task = asyncio.create_task(self.execute())
                try:
                    await self.wait_event(gate.reached)
                    task.cancel()
                    task.cancel()
                    await asyncio.sleep(0.01)
                    task.cancel()
                    self.assertIn(task, self.session._host_operations)
                finally:
                    gate.opened.set()
                with self.assertRaises(WorkspaceCleanupError):
                    await task
            self.assertFalse(self.session._owners)
            self.assertEqual(self.events('native_qualification_attempt'), 0)
            with patch.object(
                self.session._temporary,
                'cleanup',
                side_effect=AssertionError('root deletion must remain unreachable'),
            ):
                with self.assertRaisesRegex(RuntimeError, 'owners_unsettled'):
                    self.session.cleanup()
        finally:
            await asyncio.to_thread(trials.cleanup_terminal, self.session.principal)
            await self.session.aclose_queries()

    async def test_environment_drift_after_config_import_is_refused(self):
        worker = self.source / 'improvement_worker.py'
        _splice(
            worker,
            'if technical: profile.bind_qualification_runtime(native_session, user_prompt=prompt)',
            "if technical:\n            os.environ['PYTHONUTF8']='1'\n            profile.bind_qualification_runtime(native_session, user_prompt=prompt)",
        )
        self.guardian['source']['files'][worker.name] = _sha256_file(worker)
        await self.reopen()
        with self.assertRaises(Exception):
            await self.execute()
        context = self._first_context()
        self.assertIsNone(self._ledger_call(context)['engine_at'])
        self.assertEqual(self.events('native_qualification_query_result'), 0)
        self.assertEqual(context['boundary']._guardian._allowed, {'adapter_version', 'auth_status'})

    async def test_closing_with_pending_proof_writes_cleanup_diagnostic(self):
        def refuse_final(operation):
            if operation == 'native_qualification_query_result':
                raise OSError('fixture final append failure')

        with self._intercept_events(before=refuse_final):
            with self.assertRaises(OSError):
                await self.execute()
        self.assertTrue(self.session._pending_proofs)
        await self.session.aclose_queries()
        self.assertFalse(
            self.session._pending_proofs or self.session._attempt_resources or self.session._owners
        )
        self.assertEqual(self.events('native_qualification_query_cleanup_diagnostic'), 1)
        self.assertEqual(self.events('native_qualification_query_result'), 0)
        with self.assertRaises(PermissionError):
            await self.execute()
        self.assertEqual(self.events('native_qualification_attempt'), 1)

    async def test_cancel_at_each_worker_phase_keeps_native_owner(self):
        for index, phase in enumerate(('sdk', 'input', 'receive', 'drain')):
            with self.subTest(phase=phase):
                if index:
                    await self.reopen()
                await self._cancel_at_worker_phase(phase)

    async def _cancel_at_worker_phase(self, phase):
        """Park the worker at ``phase`` through marker files, then cancel twice."""
        root = self.session.root
        (root / ('hold-' + phase)).write_bytes(b'owned fixture gate')
        task = asyncio.create_task(self.execute())
        try:
            async with asyncio.timeout(90):
                while not (root / ('started-' + phase)).exists():
                    await asyncio.sleep(0.005)
            self.assertIn(task, self.session._host_operations)
            await self._cancel_twice(task)
            with patch.object(
                self.session._temporary,
                'cleanup',
                side_effect=AssertionError('no root deletion during native close'),
            ):
                with self.assertRaises(RuntimeError):
                    self.session.cleanup()
        finally:
            (root / ('release-' + phase)).write_bytes(b'owned fixture release')
        with self.assertRaises(asyncio.CancelledError):
            await task
        await self.session.aclose_queries()
        self.assertFalse(
            self.session._owners or self.session._host_operations or self.session._attempt_resources
        )
        self.assertEqual(self.events('native_qualification_query_result'), 0)
        context = self._first_context()
        self.assertEqual(self._ledger_call(context)['engine_at'] is None, phase == 'sdk')
        self.assertTrue(context['boundary']._guardian.closed)

    async def test_cancel_during_query_decision_write_keeps_writer(self):
        from improvement_native_decisions import NativeImageDecisionStore

        persist_decision = NativeImageDecisionStore.persist
        gate = _Gate()

        def hold_query_decision(store, principal, joined, **kwargs):
            stored = persist_decision(store, principal, joined, **kwargs)
            if joined['purpose'] == 'query':
                gate.hold()
            return stored

        with patch.object(NativeImageDecisionStore, 'persist', hold_query_decision):
            task = asyncio.create_task(self.execute())
            try:
                await self.wait_event(gate.reached)
                await self._cancel_twice(task)
                with self.assertRaises(RuntimeError):
                    self.session.cleanup()
                self.assertIn(task, self.session._host_operations)
            finally:
                gate.opened.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        await self.session.aclose_queries()
        self.assertFalse(self.session._owners or self.session._attempt_resources)
        self.assertEqual(self.events('native_qualification_query_result'), 0)

    async def test_cancel_during_final_append_settles_without_new_query(self):
        gate = _Gate()

        def hold_final(operation):
            if operation == 'native_qualification_query_result':
                gate.hold()

        with self._intercept_events(after=hold_final):
            task = asyncio.create_task(self.execute())
            try:
                await self.wait_event(gate.reached)
                await self._cancel_twice(task)
                self.assertIn(task, self.session._host_operations)
                self.assertTrue(self.session._pending_proofs)
            finally:
                gate.opened.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertFalse(self.session._host_operations or self.session._pending_proofs)
        result = await self.execute()
        self.assertEqual(self.events('native_qualification_attempt'), 1)
        self.assertEqual(self.read_result(result), result)


class QualificationQueryBoundaryTests(unittest.TestCase):
    def test_observed_source_closure_covers_result_consumers(self):
        from improvement_claude import profile_hash, PROFILE_SOURCES
        import improvement_native_release as release
        from test_improvement_native_sdk import pin
        from test_improvement_native_release import NativeReleaseTests

        registries_before = (
            copy.deepcopy(registry.REVIEWED_QUALIFICATION_CANDIDATES),
            copy.deepcopy(registry.REVIEWED_RELEASES),
        )
        config = pin()
        config.update(profile_hash=profile_hash(), profile_version='claude-owned-images-v3')
        # The source closure is observed against declared inert wheel bytes, never
        # the host's unrelated installed RECORD files or the Win32 runtime. The
        # production inventory and RECORD validator still reads every fixture file.
        wheels = NativeReleaseTests('runTest')
        wheels.setUp()
        self.addCleanup(wheels.doCleanups)
        server_files = list(SERVER.rglob('*.py'))
        known = (
            {path.stem for path in server_files}
            | set(sys.stdlib_module_names)
            | set(sys.builtin_module_names)
        )
        third_party = set()
        for path in server_files:
            relative = path.relative_to(SERVER).as_posix()
            for imported in release._imports(path.read_bytes(), relative):
                top_level = imported.split('.')[0]
                if top_level not in known:
                    third_party.add(top_level)
        _, installed = release._catalog(wheels.packages)
        stub = b'# Inert inventory fixture; never imported.\n'
        wheels.wheel(
            'qualification-source-fixture',
            '1.0',
            {name + '.py': stub for name in third_party - set(installed)},
        )
        seeds = tuple(sorted((set(PROFILE_SOURCES) | set(release._SEEDS)) - {release._AUTHORITY}))
        sources, imports = release._inventory(
            SERVER, wheels.packages, seeds, sdk_version=config['sdk_version']
        )
        profile_sources = {name: sources[name] for name in PROFILE_SOURCES}
        self.assertEqual(release._fingerprint(profile_sources), config['profile_hash'])
        self.assertIn('qualification_source_fixture-1.0.dist-info/RECORD', imports)
        for name in (
            'improvement_qualification_results.py',
            'improvement_qualification_session.py',
            'improvement_trial_admission.py',
            'improvement_trial_runner.py',
            'improvement_trials.py',
            'improvement_native_parent.py',
            'improvement_native_profile.py',
        ):
            self.assertEqual(sources[name], _sha256_file(SERVER / name))
        registries_after = (registry.REVIEWED_QUALIFICATION_CANDIDATES, registry.REVIEWED_RELEASES)
        self.assertEqual(registries_after, registries_before)

    def test_startup2_and_default_profile_reject_qualification_packet(self):
        from test_improvement_qualification_protocol import startup
        from improvement_native_protocol import validate_startup2
        from improvement_native_profile import NativeProfileBinding
        from improvement_native_sdk import NativeInvocationSet

        packet = startup('trial')
        with self.assertRaises(ValueError):
            validate_startup2(packet)
        # The same packet stripped down to an ordinary startup2 must fail too.
        ordinary = dict(packet)
        del ordinary['qualification']
        ordinary.update(version=2, type='startup2')
        with self.assertRaises(ValueError):
            validate_startup2(ordinary)
        request = packet['request']
        with self.assertRaises(ValueError):
            NativeInvocationSet(
                request['config_pin'],
                image_channels={},
                emit_dispatch=None,
                environment=packet['environment'],
                cwd=request['receipt']['path'],
                source_policy_hash='c' * 64,
            )
        with self.assertRaises(ValueError):
            NativeProfileBinding(
                object(),
                kind='trial',
                identity={},
                data_hash='c' * 64,
                user_prompt='fixture',
                environment=packet['environment'],
                query_policy={},
            )

    def test_startup3_rejects_v1_and_tampered_query_bindings(self):
        from test_improvement_qualification_protocol import startup, digest
        from improvement_qualification_protocol import validate_startup3
        from improvement_native_worker import NativeWorkerSessionV2

        packet = startup('trial')
        self.assertEqual(validate_startup3(packet), packet)
        with self.assertRaises(ValueError):
            NativeWorkerSessionV2.from_startup3(packet, namespace='trial')
        qualification = packet['qualification']
        link = qualification['attempt_link']
        copied = (
            'run_hash',
            'kind',
            'subject_id',
            'attempt',
            'request_hash',
            'workspace_hash',
            'materialization_hash',
            'engine_config_hash',
        )
        binding = {
            'version': 1,
            'domain': 'qualification',
            'supported': False,
            'account_ready': False,
            'preflight_hash': '1' * 64,
        }
        binding.update((field, link[field]) for field in copied)
        binding['authority_hash'] = digest(binding)
        qualification.update(
            version=2, preflight_hash=binding['preflight_hash'], query_binding=binding
        )
        link['capability_hash'] = packet['request']['capability_hash'] = binding['authority_hash']
        self.assertEqual(validate_startup3(packet), packet)
        tampered_fields = (
            ('supported', True),
            ('account_ready', True),
            ('request_hash', 'f' * 64),
            ('authority_hash', 'e' * 64),
        )
        for field, value in tampered_fields:
            tampered = copy.deepcopy(packet)
            tampered['qualification']['query_binding'][field] = value
            with self.subTest(name=field), self.assertRaises(ValueError):
                validate_startup3(tampered)
        # A parsed packet alone still carries no adoption, runtime or private
        # channel authority.
        owner = NativeWorkerSessionV2.from_startup3(packet, namespace='trial')
        from improvement_native_profile import NativeProfileBinding

        with self.assertRaises(TypeError):
            NativeProfileBinding.from_qualification_worker(
                owner,
                kind='trial',
                identity={},
                data_hash='c' * 64,
                user_prompt='fixture',
                query_policy={},
            )


if __name__ == '__main__':
    unittest.main()
