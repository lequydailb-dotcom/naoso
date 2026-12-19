"""Trial profile for the Claude engine that runs isolated: what a trial may see, run and report.

Whether a trial result may be released is decided elsewhere; this module only builds the closed
profile, checks the runtime it would use and turns the SDK stream into host events.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import json
import math
import subprocess
import sys
import tempfile
import time
from contextlib import aclosing
from pathlib import Path

import winproc

from improvement_blobs import MAX_ASSET_BYTES, check_ancestry
from improvement_cases import _digest, _fields, _frozen, _text
from improvement_store import _hash, _json
from improvement_native_qualifications import profile_qualification as _profile_qualification

PROFILE_VERSION = 'claude-isolated-roles-v2'
PROFILE_SOURCES = (
    'improvement_claude.py',
    'improvement_sandbox.py',
    'improvement_worker.py',
    'claude_sdk_engine.py',
    'improvement_native_transport.py',
    'improvement_operation_adapter.py',
    'improvement_operation_worker.py',
    'improvement_operation_profile.py',
    'improvement_operation_workspace.py',
    'improvement_operation_protocol.py',
    'improvement_operation_execution.py',
    'improvement_operation_evidence.py',
    'improvement_trial_evidence.py',
    'improvement_operation_checks.py',
    'improvement_operation_results.py',
    'improvement_trial_checks.py',
    'improvement_operation_runner.py',
    'improvement_operation_tasks.py',
    'improvement_operation_recovery.py',
    'improvement_operation_retry.py',
    'improvement_operation_schema.py',
    'improvement_operation_records.py',
    'improvement_compose_schema.py',
    'improvement_recipe_schema.py',
    'improvement_recipe_view_schema.py',
    'improvement_compose_protocol.py',
    'improvement_harness2_compose.py',
    'improvement_recipe_sources.py',
    'improvement_compose_permissions.py',
    'improvement_compose_inputs.py',
    'improvement_compositions.py',
    'improvement_compose_candidates.py',
    'turn_context.py',
    'improvement_telemetry.py',
    'improvement_native_protocol.py',
    'improvement_improver_inputs.py',
    'improvement_tuning_history.py',
    'improvement_generation_protocol.py',
    'improvement_comparison_plans.py',
    'improvement_proposals.py',
    'improvement_skill_candidates.py',
    'improvement_role_workflow.py',
    'improvement_semantic_review.py',
    'improvement_semantic_protocol.py',
    'improvement_semantic_records.py',
    'improvement_dependency_evidence.py',
    'improvement_execution_limits.py',
    'improvement_native_lifetime.py',
    'improvement_trials.py',
    'improvement_trial_host.py',
    'improvement_trial_records.py',
    'improvement_trial_admission.py',
    'improvement_trial_context.py',
    'improvement_trial_sources.py',
    'improvement_trial_sql_context.py',
    'improvement_trial_dashboard.py',
    'improvement_trial_file_sources.py',
    'improvement_trial_selection.py',
    'improvement_trial_service.py',
    'improvement_trial_associations.py',
    'improvement_trial_runner.py',
    'improvement_trial_tasks.py',
    'improvement_trial_results.py',
    'improvement_trial_products.py',
    'improvement_trial_decisions.py',
    'improvement_trial_views.py',
    'improvement_trial_schema.py',
    'improvement_experiment_lineage.py',
    'improvement_experiment_admission.py',
    'improvement_experiment_service.py',
    'improvement_experiment_protocol.py',
    'improvement_experiment_qualification.py',
    'improvement_experiments.py',
    'improvement_experiment_schema.py',
    'improvement_comparison_results.py',
    'improvement_comparison_links.py',
    'improvement_views.py',
    'improvement_view_sources.py',
    'improvement_view_history.py',
    'improvement_view_lineage.py',
    'improvement_view_trial_protocol.py',
    'improvement_view_protocol.py',
    'improvement_view_schema.py',
    'improvement_store.py',
    'improvement_blobs.py',
    'improvement_cases.py',
    'improvement_case_schema.py',
    'improvement_candidate_records.py',
    'improvement_candidate_schema.py',
    'improvement_skill_patch.py',
    'improvement_comparison_schedule.py',
    'improvement_view_admission.py',
    'improvement_view_materialization.py',
    'improvement_view_qualification.py',
    'improvement_view_qualification_history.py',
    'improvement_skill_asset_broker.py',
    'improvement_skill_asset_proof.py',
    'improvement_native_formats.py',
    'improvement_qualification_session.py',
    'improvement_qualification_results.py',
    'improvement_activation_schema.py',
    'improvement_canary_schema.py',
    'improvement_routing_schema.py',
    'improvement_agent_schema.py',
    'improvement_bundle_schema.py',
    'improvement_team_schema.py',
    'improvement_library_schema.py',
)
VERIFIED_NATIVE_RUNTIMES = {
    (
        'win32',
        '2.1.304',
        '019e5174d5d954585edb1a946fe280e44a973050b4897034adf0e16306f85fdd',
        '0.2.116',
    ),
    (
        'win32',
        '2.1.308',
        'c9796ba22a9221586b36371b36f5b66198d66eb4badf6a4cf4a5f7b07becea53',
        '0.2.116',
    ),
    (
        'win32',
        '2.1.309',
        '5441781f2b6bbd07354b4a74560ee88c68c9bf05d6db3c7e24c452c91673dc53',
        '0.2.116',
    ),
    (
        'win32',
        '2.1.310',
        'f9a3920634ae3b961ee92c2eb58d0051f5f8852b120983d0a4f57b6a5efeba61',
        '0.2.116',
    ),
}


# Only these reasoning levels exist for the pinned CLI.
_REASONING_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
_ADAPTER_PIN_FIELDS = (
    'version',
    'provider',
    'engine_id',
    'model',
    'reasoning',
    'cli_path',
    'cli_hash',
    'cli_version',
    'sdk_version',
    'profile_version',
    'profile_hash',
)
_PROFILE_PIN_FIELDS = ('provider', 'model', 'reasoning', 'cli_path', 'sdk_version')
_REQUEST_FIELDS = (
    'version',
    'trial_id',
    'attempt',
    'deadline_at',
    'engine_config_hash',
    'capability_hash',
)
_OBSERVED_RUNTIME_FIELDS = (
    'platform',
    'cli_hash',
    'sdk_version',
    'profile_hash',
    'managed_policy',
    'cli_version',
    'auth',
)
_OBSERVED_AUTH_FIELDS = ('logged_in', 'method', 'provider', 'plan')
# A supported trial runs on exactly this sign-in: a Claude.ai Max plan, first-party API.
_EXPECTED_AUTH = {
    'logged_in': True,
    'method': 'claude.ai',
    'provider': 'firstParty',
    'plan': 'max',
}
_OBSERVATION_ERRORS = (
    OSError,
    ValueError,
    IndexError,
    subprocess.SubprocessError,
    importlib.metadata.PackageNotFoundError,
)
_FIXTURE_TOOL = 'mcp__fixture__fixture_read'
_SKILL_TOOL = 'mcp__skill__skill_asset_read'
# CLI switches that strip every ambient feature from the trial process.
_LOCKDOWN_SWITCHES = (
    'no-session-persistence',
    'disable-slash-commands',
    'no-chrome',
    'restricted',
    'safe-mode',
)
_ASSET_EVENT_TYPES = (
    'native_system',
    'tool_call',
    'tool_result',
    'skill_asset_broker_observation',
)
_READ_EVENT_TYPES = ('native_system', 'tool_call', 'tool_result', 'trial_read_broker_observation')


async def _settled_owned(future):
    # Waits for an operation the caller owns, however often the caller itself is cancelled, and
    # returns (result, last cancellation seen or None). Only cancelling the operation ends early.
    last_cancel = None
    while True:
        try:
            outcome = await asyncio.shield(future)
        except asyncio.CancelledError as cancel:
            if future.cancelled():
                raise
            last_cancel = cancel
            continue
        return outcome, last_cancel


async def _verify_owned(adapter):
    """Run a preflight in a thread and let it finish before a cancelled caller gives up ownership."""
    probe = asyncio.create_task(asyncio.to_thread(adapter.verify))
    (outcome,), cancel = await _settled_owned(asyncio.gather(probe, return_exceptions=True))
    if cancel is not None:
        raise cancel
    if isinstance(outcome, BaseException):
        raise outcome
    return outcome


def profile_hash():
    """One digest over every source file the trial profile's behaviour depends on."""
    server_dir = Path(__file__).parent
    per_file = {}
    for file_name in PROFILE_SOURCES:
        per_file[file_name] = hashlib.sha256((server_dir / file_name).read_bytes()).hexdigest()
    return _hash(per_file)


# Where an administrator can install a managed Claude Code policy, per platform.
_POLICY_DIRS = {
    'win32': Path(r'C:\Program Files\ClaudeCode'),
    'darwin': Path('/Library/Application Support/ClaudeCode'),
    'linux': Path('/etc/claude-code'),
}
_POLICY_FILE_NAMES = ('managed-settings.json', 'managed-settings.d', 'managed-mcp.json')


def _first_existing(paths):
    """True when one of the paths exists (lstat only, nothing is read)."""
    for candidate in paths:
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        return True
    return False


def _policy_in_registry():
    """True when a ClaudeCode policy key exists in either hive, in the 32 or 64 bit view."""
    import winreg

    machine_then_user = (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER)
    both_views = (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY)
    for root_key in machine_then_user:
        for registry_view in both_views:
            if _registry_key_opens(winreg, root_key, winreg.KEY_READ | registry_view):
                return True
    return False


def _registry_key_opens(winreg, root_key, access):
    try:
        with winreg.OpenKey(root_key, r'SOFTWARE\Policies\ClaudeCode', 0, access):
            return True
    except FileNotFoundError:
        return False


def _managed_policy():
    """'present', 'absent' or 'unknown' from existence alone; no policy or login file is read."""
    policy_dir = _POLICY_DIRS.get(sys.platform)
    if policy_dir is None:
        return 'unknown'
    candidates = [policy_dir / file_name for file_name in _POLICY_FILE_NAMES]
    candidates.append(Path.home() / '.claude' / 'remote-settings.json')
    try:
        if _first_existing(candidates):
            return 'present'
        if sys.platform == 'win32':
            if _policy_in_registry():
                return 'present'
        elif sys.platform == 'darwin':
            # No macOS runtime is verified yet, so missing files do not prove there is no MDM.
            return 'unknown'
    except OSError:
        return 'unknown'
    return 'absent'


def _file_sha256(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def _runtime_identity(pin):
    """Static facts about the pinned runtime, read fresh; the binary itself is never started."""
    cli_binary = Path(pin['cli_path'])
    if not cli_binary.is_absolute():
        raise ValueError('invalid_trial_binary')
    check_ancestry(cli_binary)
    cli_digest = _file_sha256(cli_binary)
    policy_state = _managed_policy()
    return {
        'platform': sys.platform,
        'cli_hash': cli_digest,
        'sdk_version': importlib.metadata.version('claude-agent-sdk'),
        'profile_hash': profile_hash(),
        'managed_policy': policy_state,
    }


def _run_quietly(command, environment, timeout):
    return subprocess.run(
        command,
        env=environment,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
        creationflags=winproc.no_window(),
    )


def _runtime_observation(pin):
    """The static identity plus, only for a fully trusted runtime, its version and sign-in state."""
    from improvement_sandbox import worker_environment

    observed = {**_runtime_identity(pin), 'auth': {}}
    cli_digest = observed['cli_hash']
    runtime_key = (sys.platform, pin['cli_version'], cli_digest, observed['sdk_version'])
    trusted = (
        observed['managed_policy'] == 'absent'
        and cli_digest == pin['cli_hash']
        and runtime_key in VERIFIED_NATIVE_RUNTIMES
        and observed['profile_hash'] == pin['profile_hash']
        and _profile_qualification(pin, sys.platform) is not None
    )
    if not trusted:
        return observed
    binary = str(Path(pin['cli_path']))
    with tempfile.TemporaryDirectory(prefix='improvement-verify-') as scratch:
        child_env = worker_environment(Path(scratch))
        version_run = _run_quietly([binary, '--version'], child_env, 10)
        observed['cli_version'] = version_run.stdout.strip().split()[0]
        auth_run = _run_quietly([binary, 'auth', 'status', '--json'], child_env, 15)
        auth_status = json.loads(auth_run.stdout)
        observed['auth'] = {
            'logged_in': auth_status.get('loggedIn') is True,
            'method': auth_status.get('authMethod'),
            'provider': auth_status.get('apiProvider'),
            'plan': auth_status.get('subscriptionType'),
        }
    return observed


def _requested_view(pin):
    return {name: pin[name] for name in ('provider', 'engine_id', 'model', 'reasoning')}


def _outside_profile(pin):
    """True when the pin asks for something this profile does not cover."""
    return (
        pin['provider'] != 'anthropic-cli'
        or pin['engine_id'] != 'claude-sdk'
        or pin['profile_version'] != PROFILE_VERSION
        or pin['reasoning'] not in _REASONING_LEVELS
    )


def _not_supported(reason, requested):
    return {'supported': False, 'reason': reason, 'requested': requested}


def _not_admitted(reason):
    return {'admitted': False, 'reason': reason}


def _inside_event_loop():
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _checked_observation(runtime):
    """Validate an observation a qualified consumer already made, without spawning anything."""
    from improvement_native_protocol import (
        _tree,
        _fields as exact_fields,
        _text as bounded_text,
        _digest as sha256_text,
    )

    _tree(runtime)
    exact_fields(runtime, _OBSERVED_RUNTIME_FIELDS)
    for text_key in ('platform', 'sdk_version', 'cli_version'):
        bounded_text(runtime[text_key], 128)
    for digest_key in ('cli_hash', 'profile_hash'):
        sha256_text(runtime[digest_key])
    policy_state = runtime['managed_policy']
    if type(policy_state) is not str or policy_state not in ('absent', 'present', 'unknown'):
        raise ValueError('invalid_observed_runtime')
    auth = runtime['auth']
    exact_fields(auth, _OBSERVED_AUTH_FIELDS)
    if type(auth['logged_in']) is not bool:
        raise ValueError('invalid_observed_runtime')
    for auth_key in ('method', 'provider', 'plan'):
        if auth[auth_key] is not None:
            bounded_text(auth[auth_key], 128)
    # The preflight repeats these pin values. Compare them with what is installed right now
    # instead of trusting the claim.
    if (
        profile_hash() != runtime['profile_hash']
        or importlib.metadata.version('claude-agent-sdk') != runtime['sdk_version']
    ):
        raise ValueError('observed_runtime_metadata_drift')
    return _frozen(runtime)


def _execution_request(raw_request):
    """Freeze and check a trial execution request; the deadline must still lie ahead."""
    checked = _frozen(raw_request)
    _fields(checked, _REQUEST_FIELDS)
    version, attempt = checked['version'], checked['attempt']
    if type(version) is not int or version != 1 or type(attempt) is not int:
        raise ValueError('invalid_trial_execution_request')
    deadline = checked['deadline_at']
    if type(deadline) not in (int, float):
        raise ValueError('trial_deadline_expired')
    if not math.isfinite(deadline) or deadline <= time.time():
        raise ValueError('trial_deadline_expired')
    for hash_key in ('engine_config_hash', 'capability_hash'):
        _digest(checked[hash_key])
    return checked


class ClaudeTrialAdapter:
    def __init__(self, config_pin, *, workspace_root=None, before_engine_start=None):
        pin = _frozen(config_pin)
        _fields(pin, _ADAPTER_PIN_FIELDS)
        if type(pin['version']) is not int or pin['version'] != 1:
            raise ValueError('unsupported_trial_configuration')
        _digest(pin['cli_hash'])
        _digest(pin['profile_hash'])
        for key, pinned_value in pin.items():
            if key != 'version':
                _text(pinned_value)
        self.pin = pin
        self.workspace_root = None if workspace_root is None else Path(workspace_root)
        self.before_engine_start = before_engine_start
        self._native_boundary = None

    def bind_native_authority(self, assets, principal, *, scope_hash, current, lock=None):
        if self._native_boundary:
            raise ValueError('native_parent_already_bound')
        from improvement_native_parent import NativeParentBoundary

        boundary = NativeParentBoundary(
            self.pin, assets, principal, scope_hash=scope_hash, current=current, lock=lock
        )
        self._native_boundary = boundary

    def verify(self):
        bound = self._native_boundary is not None
        if bound and _inside_event_loop():
            # A bound boundary is asynchronous: it gets a private loop, never a running one.
            raise RuntimeError('native_sync_preflight_in_async_context')
        if bound:
            return asyncio.run(self.verify_async())
        # A release qualified only for the owned native boundary must never fall back to the
        # old subprocess probes because a service forgot to bind that boundary.
        from improvement_native_qualifications import REVIEWED_RELEASES

        config = self.pin
        release_head = (
            sys.platform,
            config['cli_version'],
            config['cli_hash'],
            config['sdk_version'],
            config['profile_version'],
            config['profile_hash'],
        )
        for release in REVIEWED_RELEASES:
            if type(release) is tuple and len(release) == 7 and release[:6] == release_head:
                return _not_supported('native_host_authority_unbound', _requested_view(config))
        return self._verify_with_observer(lambda: _runtime_observation(config))

    async def verify_async(self):
        boundary = self._native_boundary
        if boundary is not None:
            return await boundary.verify(self)
        return await _verify_owned(self)

    def admit_preflight(self):
        """Allow a guarded observation; this grants no account query and no live capability.

        The isolated consumer calls this before its first CLI command and still has to prove
        each real child observation through verify_observed. Passing here is static admission,
        not evidence of sign-in or execution."""
        config = self.pin
        if _outside_profile(config):
            return _not_admitted('unsupported_trial_configuration')
        qualification_hash = _profile_qualification(config, sys.platform)
        if qualification_hash is None:
            return _not_admitted('native_profile_unqualified')
        try:
            identity = _runtime_identity(config)
        except (OSError, ValueError, importlib.metadata.PackageNotFoundError):
            return _not_admitted('runtime_unavailable')
        if identity['managed_policy'] != 'absent':
            return _not_admitted('managed_policy_unverified')
        for field in ('cli_hash', 'sdk_version', 'profile_hash'):
            if identity[field] != config[field]:
                return _not_admitted('trial_runtime_drift')
        runtime_key = (
            identity['platform'],
            config['cli_version'],
            identity['cli_hash'],
            identity['sdk_version'],
        )
        if runtime_key not in VERIFIED_NATIVE_RUNTIMES:
            return _not_admitted('native_enforcement_unverified')
        return {
            'admitted': True,
            'reason': None,
            'runtime': identity,
            'profile_qualification_hash': qualification_hash,
        }

    def verify_observed(self, runtime):
        """Judge a qualified consumer's finished observation without starting another process.

        Only the data and the registration and configuration gates are checked here. That the
        process and channel are genuine must already be settled by the trusted worker or host;
        hashes handed in by a caller carry no authority."""
        return self._verify_with_observer(lambda: _checked_observation(runtime))

    def _verify_with_observer(self, observe):
        pin = self.pin
        requested = _requested_view(pin)
        if _outside_profile(pin):
            return _not_supported('unsupported_trial_configuration', requested)
        qualification_hash = _profile_qualification(pin, sys.platform)
        if qualification_hash is None:
            return _not_supported('native_profile_unqualified', requested)
        try:
            seen = observe()
        except _OBSERVATION_ERRORS:
            return _not_supported('runtime_unavailable', requested)
        if seen.get('managed_policy') != 'absent':
            return _not_supported('managed_policy_unverified', requested)
        drift_fields = ('cli_hash', 'cli_version', 'sdk_version', 'profile_hash')
        if any(seen.get(field) != pin[field] for field in drift_fields):
            return _not_supported('trial_runtime_drift', requested)
        key_fields = ('platform', 'cli_version', 'cli_hash', 'sdk_version')
        if tuple(seen.get(field) for field in key_fields) not in VERIFIED_NATIVE_RUNTIMES:
            return _not_supported('native_enforcement_unverified', requested)
        if seen.get('auth') != _EXPECTED_AUTH:
            return _not_supported('native_auth_policy_unverified', requested)
        runtime = dict(seen, profile_qualification_hash=qualification_hash)
        return {
            'supported': True,
            'reason': None,
            'requested': requested,
            'capability_hash': _hash({'pin': pin, 'runtime': runtime}),
            'runtime': runtime,
        }

    async def execute(self, request, workspace, *, on_closing_observations=None):
        """The parent records the engine start before a query is released in a clean process."""
        from improvement_sandbox import TrialWorkspace

        if not callable(self.before_engine_start) or self.workspace_root is None:
            raise ValueError('trial_start_boundary_unbound')
        request = _execution_request(request)
        workspace_receipt = _frozen(workspace)
        validate = TrialWorkspace(self.workspace_root).validate
        manifest = await asyncio.to_thread(validate, workspace_receipt)
        config_hash = request['engine_config_hash']
        if (
            request['trial_id'] != workspace_receipt['trial_id']
            or request['attempt'] != workspace_receipt['attempt']
            or config_hash != manifest['engine_config_hash']
            or config_hash != _hash(self.pin)
        ):
            raise ValueError('trial_configuration_drift')
        boundary = self._native_boundary
        native_input = manifest['version'] in (4, 5)
        if native_input and boundary is None:
            raise ValueError('trial_native_parent_unbound')
        if not native_input and boundary is not None:
            raise ValueError('trial_native_parent_legacy_input')
        if native_input:
            from improvement_sandbox import trial_system_prompt

            tool_policy = 'pinned_skill' if manifest['version'] == 4 else 'baseline_inline'
            stream = boundary.execute(
                'trial',
                request,
                workspace_receipt,
                adapter=self,
                workspace_root=self.workspace_root,
                brain_id=manifest['brain_id'],
                before_engine_start=self.before_engine_start,
                system_prompt=trial_system_prompt(manifest),
                tool_policy=tool_policy,
                on_closing_observations=on_closing_observations,
            )
        else:
            preflight = await _verify_owned(self)
            if not preflight.get('supported'):
                raise ValueError('trial_capability_drift')
            if preflight.get('capability_hash') != request['capability_hash']:
                raise ValueError('trial_capability_drift')
            from improvement_native_transport import execute_worker

            stream = execute_worker(
                'trial',
                request,
                workspace_receipt,
                config_pin=self.pin,
                workspace_root=self.workspace_root,
                brain_id=manifest['brain_id'],
                before_engine_start=self.before_engine_start,
            )
        async with aclosing(stream) as packets:
            async for item in packets:
                yield item


def _workspace_identity(workspace):
    return {name: workspace[name] for name in ('trial_id', 'attempt', 'input_hash')}


def _sha256_text(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _serves_skill_reads(profile):
    """True when the trial also gets the skill read tool (asset broker or read outcome broker)."""
    return profile._asset_broker is not None or profile._read_outcome_broker is not None


def _binding_unavailable(profile, versions):
    installation = profile._installation
    return (
        installation is None
        or installation['manifest']['version'] not in versions
        or profile._native_binding is not None
        or profile._selection is not None
        or profile._started
    )


def _query_policy(profile, tool_policy):
    installation = profile._installation
    return {
        'version': 2,
        'cli_path': profile.pin['cli_path'],
        'model': profile.pin['model'],
        'reasoning': profile.pin['reasoning'],
        'prompt_hash': installation['prompt_hash'],
        'cwd': installation['workspace']['path'],
        'tools': profile._tools(),
        'tool_policy': tool_policy,
    }


def _tool_reply(text, failed):
    return {'content': [{'type': 'text', 'text': text}], 'is_error': failed}


def _model_coverage(observed_models, pinned_model):
    if not observed_models:
        return 'unknown'
    return 'observed' if observed_models == {pinned_model} else 'mismatch'


def _fixture_inventory(manifest):
    return [
        {name: fixture[name] for name in ('snapshot_id', 'hash', 'source')}
        for fixture in manifest['case']['fixtures']
    ]


def _asset_revisions(manifest, selected):
    revisions = []
    for asset in manifest['assets']:
        revision = {name: asset[name] for name in ('id', 'path', 'hash')}
        revision.update(available=True, selected=selected, observed_use='unknown')
        revisions.append(revision)
    return revisions


def _skill_hit(proofs, asset_id, skill_tool):
    for proof in proofs:
        if (
            proof['tool_name'] == skill_tool
            and proof['outcome'] == 'hit'
            and proof['resource_id'] == asset_id
        ):
            return True
    return False


def _completed_delivery(profile):
    binding = profile._native_binding
    return None if binding is None else binding.completed_delivery


class TrialProfile:
    """Options and raw telemetry built by the host, used only inside an isolated child process."""

    def __init__(self, pin, broker, system_prompt, *, before_query=None):
        frozen_pin = _frozen(pin)
        _fields(frozen_pin, _PROFILE_PIN_FIELDS)
        if frozen_pin['provider'] != 'anthropic-cli':
            raise ValueError('unsupported_trial_configuration')
        if frozen_pin['reasoning'] not in _REASONING_LEVELS:
            raise ValueError('unsupported_trial_configuration')
        for pinned_value in frozen_pin.values():
            _text(pinned_value)
        prompt_ok = isinstance(system_prompt, str)
        if not prompt_ok or len(system_prompt.encode()) > MAX_ASSET_BYTES:
            raise ValueError('invalid_trial_system_prompt')
        self.pin = frozen_pin
        self.broker = broker
        self.system_prompt = system_prompt
        self._before_query, self._started = before_query, False
        # What the stream showed: models, denials, tool inventory and the session id.
        self.observed_models, self.denials = set(), []
        self.actual_reasoning_coverage = 'unknown'
        self._native_tools = self._native_session_id = None
        self._tool_names, self._denied_calls = {}, set()
        # Installation state and the brokers that serve skill reads, each with its event log.
        self._installation = self._selection = None
        self._asset_broker = self._read_outcome_broker = None
        self._pending_asset_events, self._asset_events = [], []
        self._pending_read_observations, self._read_events = [], []
        # Native runtime binding (manifest versions 4 and 5).
        self._native_binding = self._native_environment = None

    def bind_installation(self, manifest, workspace, capability_hash):
        from improvement_sandbox import TrialWorkspace, _manifest, trial_system_prompt

        if self._started or self._installation is not None:
            raise ValueError('trial_installation_already_bound')
        _digest(capability_hash)
        checked = _manifest(manifest)
        workspace_receipt = _frozen(workspace)
        workspaces_root = Path(workspace_receipt['path']).parents[1]
        validated = TrialWorkspace(workspaces_root).validate(workspace_receipt)
        if _hash(validated) != _hash(checked):
            raise ValueError('trial_installation_input_mismatch')
        broker = self.broker
        if broker.grant_hash != checked['grant_hash'] or _hash(
            list(broker.fixtures.values())
        ) != _hash(checked['case']['fixtures']):
            raise ValueError('trial_fixture_installation_mismatch')
        expected_prompt = _sha256_text(trial_system_prompt(checked))
        if _sha256_text(self.system_prompt) != expected_prompt:
            raise ValueError('trial_prompt_installation_mismatch')
        outcome_broker = None
        if checked['version'] == 4:
            from improvement_read_outcome_broker import PinnedReadOutcomeBroker

            outcome_broker = PinnedReadOutcomeBroker(
                checked, fixture_broker=self.broker, **_workspace_identity(workspace_receipt)
            )
        self._installation = {
            'manifest': checked,
            'workspace': workspace_receipt,
            'capability_hash': capability_hash,
            'prompt_hash': expected_prompt,
        }
        self._read_outcome_broker = outcome_broker
        if checked['version'] == 3:
            from improvement_skill_asset_broker import SkillAssetBroker

            self._asset_broker = SkillAssetBroker(checked, **_workspace_identity(workspace_receipt))

    def _tools(self):
        names = [_FIXTURE_TOOL]
        if _serves_skill_reads(self):
            names.append(_SKILL_TOOL)
        return names

    def bind_native_runtime(self, runtime, *, environment, user_prompt):
        """Install the root-owned native client factory for a fresh version 4 or 5 input.

        The binding itself checks the runtime's whole configuration, the exact environment and
        policy, and that the original stream was delivered in full. This profile opens no
        transport and does not treat that proof as the provider accepting anything."""
        if _binding_unavailable(self, (4, 5)):
            raise ValueError('trial_native_binding_unavailable')
        from improvement_native_profile import NativeProfileBinding

        receipt = self._installation['workspace']
        pinned_skill = self._installation['manifest']['version'] == 4
        policy = _query_policy(self, 'pinned_skill' if pinned_skill else 'baseline_inline')
        binding = NativeProfileBinding(
            runtime,
            kind='trial',
            identity=_workspace_identity(receipt),
            data_hash=receipt['input_hash'],
            user_prompt=user_prompt,
            environment=environment,
            query_policy=policy,
        )
        self._adopt_binding(binding, environment)

    def _adopt_binding(self, binding, environment):
        # Keep a finished native binding and expose its client factory on this instance only: a
        # legacy or unbound profile never has one, and a binding that failed to build never gets
        # here, so no fallback to the ambient client can be left behind.
        self._native_environment, self._native_binding = _frozen(environment), binding
        self.create_client = binding.create_client

    def _native_required(self):
        """A version 4 or 5 installation runs only through a bound native runtime."""
        installation = self._installation
        needs_native = installation is not None and installation['manifest']['version'] in (4, 5)
        if needs_native and self._native_binding is None:
            raise ValueError('trial_native_runtime_unbound')

    def bind_qualification_runtime(self, owner, *, user_prompt):
        if _binding_unavailable(self, (5,)):
            raise ValueError('trial_native_binding_unavailable')
        from improvement_native_profile import NativeProfileBinding

        receipt = self._installation['workspace']
        owner_request = owner._packet['request']
        if (
            owner_request['receipt'] != receipt
            or owner_request['capability_hash'] != self._installation['capability_hash']
        ):
            raise ValueError('qualification_profile_installation_changed')
        binding = NativeProfileBinding.from_qualification_worker(
            owner,
            kind='trial',
            identity=_workspace_identity(receipt),
            data_hash=receipt['input_hash'],
            user_prompt=user_prompt,
            query_policy=_query_policy(self, 'baseline_inline'),
        )
        self._adopt_binding(binding, owner._packet['environment'])

    def _read_outcome(self, tool, arguments):
        broker = self._read_outcome_broker
        reply = broker.read(tool, arguments)
        wanted = reply['observation_id']
        evidence = next(
            item for item in reversed(broker.observations) if item['observation_id'] == wanted
        )
        # Before init only the immutable host evidence is kept, with no made-up or empty
        # session field; it is tied to a session once the real init id arrives.
        self._pending_read_observations.append(_json(evidence))
        return reply

    def _flush_read_observations(self):
        session_id = self._native_session_id
        if not (type(session_id) is str and session_id):
            return []
        stored_items, self._pending_read_observations = self._pending_read_observations, []
        return [
            {
                'type': 'trial_read_broker_observation',
                'observation': json.loads(stored),
                'session_id': session_id,
            }
            for stored in stored_items
        ]

    def installation_receipt(self, session_id, *, pending_events=()):
        installation = self._installation
        if installation is None:
            return None
        manifest = installation['manifest']
        workspace = installation['workspace']
        selected = self._selection is not None
        prompt_digest = (self._selection or {}).get('system_prompt_hash')
        tool_names = self._tools()
        native_tools = self._native_tools
        receipt = {
            'version': 1,
            'trial_id': workspace['trial_id'],
            'attempt': workspace['attempt'],
            'session_id': session_id,
            'input_hash': workspace['input_hash'],
            'effective_hash': workspace['effective_hash'],
            'bundle_hash': manifest['bundle_hash'],
            'contract_hash': manifest['contract_hash'],
            'public_contract_hash': manifest['public_contract']['hash'],
            'engine_config_hash': manifest['engine_config_hash'],
            'grant_hash': manifest['grant_hash'],
            'capability_hash': installation['capability_hash'],
            'baseline_context_hash': manifest['baseline_context']['hash'],
            'expected_system_prompt_hash': installation['prompt_hash'],
            'system_prompt_hash': prompt_digest,
            'tool_inventory_hash': _hash(tool_names),
            'observed_tool_inventory_hash': None if native_tools is None else _hash(native_tools),
            'fixture_inventory_hash': _hash(_fixture_inventory(manifest)),
            'asset_revisions': _asset_revisions(manifest, selected),
            'requested': {name: self.pin[name] for name in ('provider', 'model', 'reasoning')},
            'actual_models': sorted(self.observed_models),
            'actual_reasoning': None,
            'coverage': {
                'input': 'host_verified',
                'runtime': 'host_verified',
                'context': manifest['baseline_context']['coverage'],
                'prompt': 'host_attested' if selected else 'unknown',
                'tool_inventory': 'observed' if native_tools == tool_names else 'unknown',
                'model': _model_coverage(self.observed_models, self.pin['model']),
                'reasoning': 'unknown',
            },
        }
        manifest_version = manifest['version']
        if manifest_version in (2, 3, 4):
            receipt['version'] = 2
            receipt['effective_view'] = _frozen(manifest['effective_view'])
        if manifest_version == 3:
            self._add_asset_read_proofs(receipt, manifest, workspace, pending_events)
        elif manifest_version == 4:
            self._add_read_outcome_proofs(receipt, manifest, workspace, pending_events)
        elif manifest_version == 5:
            receipt['version'] = 5
            receipt['native_input_delivery'] = _frozen(_completed_delivery(self))
        return receipt

    def _add_asset_read_proofs(self, receipt, manifest, workspace, pending_events):
        """Version 3: prove skill use from the asset broker's own observations."""
        from improvement_skill_asset_proof import correlate_asset_reads

        stream = self._asset_events + list(pending_events)
        proof = correlate_asset_reads(manifest, workspace, stream)
        receipt['version'] = 3
        receipt['asset_read_proofs'] = proof['proofs']
        verdict_passed = proof['verdict'] == 'pass'
        if verdict_passed:
            for revision in receipt['asset_revisions']:
                revision['observed_use'] = 'observed'

    def _add_read_outcome_proofs(self, receipt, manifest, workspace, pending_events):
        """Version 4: prove skill use from read outcomes, and record the native input delivery."""
        from improvement_read_outcome_proof import correlate_read_outcomes, SKILL_TOOL

        stream = [json.loads(stored) for stored in self._read_events]
        stream += list(pending_events)
        proof = correlate_read_outcomes(manifest, workspace, stream)
        receipt['version'] = 4
        receipt['read_outcome_proofs'] = proof['proofs']
        receipt['native_input_delivery'] = _frozen(_completed_delivery(self))
        verdict_passed = proof['verdict'] == 'pass'
        if verdict_passed:
            for revision in receipt['asset_revisions']:
                if _skill_hit(proof['proofs'], revision['id'], SKILL_TOOL):
                    revision['observed_use'] = 'observed'

    async def before_query(self):
        self._native_required()
        already_used, self._started = self._started, True
        if already_used:
            raise ValueError('trial_profile_already_used')
        acknowledge = self._before_query
        if acknowledge is None:
            raise RuntimeError('host_engine_start_not_acknowledged')
        await acknowledge()

    def _check_engine_matches_installation(self, engine):
        installation = self._installation
        if installation is None:
            return
        if _sha256_text(self.system_prompt) != installation['prompt_hash']:
            raise ValueError('trial_prompt_installation_mismatch')
        if Path(engine.cwd).resolve() != Path(installation['workspace']['path']).resolve():
            raise ValueError('trial_workspace_installation_mismatch')

    def options(self, engine):
        self._native_required()
        from claude_agent_sdk import (
            ClaudeAgentOptions,
            PermissionResultDeny,
            create_sdk_mcp_server,
            tool,
        )

        if engine.session_id:
            raise ValueError('trial_resume_forbidden')
        self._check_engine_matches_installation(engine)
        profile = self

        @tool(
            'fixture_read',
            'Read a pinned authorized fixture by snapshot identity and source version',
            {'snapshot_id': str, 'source_version': str},
        )
        async def fixture_read(arguments):
            if profile._read_outcome_broker is not None:
                outcome = profile._read_outcome(_FIXTURE_TOOL, arguments)
                return _tool_reply(_json(outcome), outcome['outcome'] != 'hit')
            broker = profile.broker
            if isinstance(arguments, dict) and set(arguments) == {'snapshot_id', 'source_version'}:
                selector = {'snapshot_id': arguments['snapshot_id']}
                version = arguments['source_version']
            else:
                selector, version = {}, None
            outcome = broker.read('fixture.read', selector, version, broker.grant_hash)
            text = json.dumps(outcome, ensure_ascii=False)
            return _tool_reply(text, outcome['status'] != 'fixture_hit')

        servers = {'fixture': create_sdk_mcp_server('fixture', tools=[fixture_read])}
        if _serves_skill_reads(self):

            @tool(
                'skill_asset_read',
                'Read the selected immutable trial skill by exact view, asset and content identity',
                {'view_id': str, 'view_hash': str, 'asset_id': str, 'content_hash': str},
            )
            async def skill_asset_read(arguments):
                if profile._read_outcome_broker is not None:
                    outcome = profile._read_outcome(_SKILL_TOOL, arguments)
                    return _tool_reply(_json(outcome), outcome['outcome'] != 'hit')
                asset_broker = profile._asset_broker
                outcome = asset_broker.read(arguments)
                hit = outcome['status'] == 'skill_asset_hit'
                if hit:
                    event = {
                        'type': 'skill_asset_broker_observation',
                        'observation': asset_broker.observations[-1],
                        'session_id': profile._native_session_id,
                    }
                    profile._pending_asset_events.append(_json(event))
                return _tool_reply(_json(outcome), not hit)

            servers['skill'] = create_sdk_mcp_server('skill', tools=[skill_asset_read])

        async def deny(tool_name, _tool_input, _context):
            profile.denials.append(
                {
                    'type': 'tool_denied',
                    'name': str(tool_name),
                    'reason': 'outside_trial_fixture_grant',
                }
            )
            return PermissionResultDeny(
                message='Only the pinned fixture tool is authorized in this trial'
            )

        options = ClaudeAgentOptions(
            cli_path=self.pin['cli_path'],
            cwd=engine.cwd,
            system_prompt=self.system_prompt,
            model=self.pin['model'],
            effort=self.pin['reasoning'],
            tools=[],
            skills=[],
            setting_sources=[],
            plugins=[],
            agents={},
            hooks={},
            add_dirs=[],
            mcp_servers=servers,
            strict_mcp_config=True,
            allowed_tools=self._tools(),
            permission_mode='default',
            can_use_tool=deny,
            settings='{"fastMode":false,"disableAllHooks":true}',
            extra_args=dict.fromkeys(_LOCKDOWN_SWITCHES),
            max_buffer_size=8 * 1024 * 1024,
            stderr=engine._on_stderr,
        )
        if self._native_binding is not None:
            # Only a native binding pins the child's environment; otherwise the SDK default applies.
            options.env = _frozen(self._native_environment)
        self._selection = {'system_prompt_hash': _sha256_text(options.system_prompt)}
        return options

    def observe(self, message):
        """Turn one SDK message into host events. A missing usage field is never made up, and no
        artifact is assembled from narration."""
        from claude_agent_sdk import (
            AssistantMessage,
            ResultMessage,
            SystemMessage,
            ToolResultBlock,
            ToolUseBlock,
            UserMessage,
        )

        queued, self._pending_asset_events = self._pending_asset_events, []
        events = [json.loads(stored) for stored in queued]
        reads_brokered = self._read_outcome_broker is not None
        asset_brokered = self._asset_broker is not None
        is_init = isinstance(message, SystemMessage) and message.subtype == 'init'
        if reads_brokered and not is_init:
            events += self._flush_read_observations()
        match message:
            case SystemMessage():
                _system_events(self, message, events)
                if reads_brokered and is_init:
                    # The host ties reads to this real, exclusive init, so it goes out first
                    # and no early SDK handler can come before it.
                    events += self._flush_read_observations()
            case AssistantMessage():
                uses = [block for block in message.content if isinstance(block, ToolUseBlock)]
                _assistant_events(self, message, events, uses)
            case UserMessage(content=list()):
                results = [block for block in message.content if isinstance(block, ToolResultBlock)]
                _tool_result_events(self, results, events)
            case ResultMessage():
                _result_events(self, message, events)
        if asset_brokered:
            kept = [event for event in events if event['type'] in _ASSET_EVENT_TYPES]
            self._asset_events.extend(_frozen(kept))
        if reads_brokered:
            self._read_events += [
                _json(event) for event in events if event['type'] in _READ_EVENT_TYPES
            ]
        return events


def _system_events(profile, message, events):
    if message.subtype == 'init':
        reported_tools = message.data.get('tools')
        if reported_tools is not None:
            if reported_tools != profile._tools():
                raise ValueError('trial_native_tool_inventory_mismatch')
            profile._native_tools = list(reported_tools)
        profile._native_session_id = message.data.get('session_id')
    events.append(
        {'type': 'native_system', 'subtype': message.subtype, 'data': _frozen(message.data)}
    )


def _assistant_events(profile, message, events, tool_uses):
    model = message.model
    if model:
        profile.observed_models.add(model)
    events.append(
        {
            'type': 'observation',
            'model': message.model,
            'message_id': message.message_id,
            'usage': _frozen(message.usage),
            'session_id': message.session_id,
            'error': message.error,
        }
    )
    detailed = _serves_skill_reads(profile)
    for use in tool_uses:
        profile._tool_names[use.id] = use.name
        call = {'type': 'tool_call', 'name': use.name, 'id': use.id}
        if detailed:
            call['input'] = _frozen(use.input)
            call['session_id'] = message.session_id or profile._native_session_id
        events.append(call)


def _tool_result_events(profile, results, events):
    detailed = _serves_skill_reads(profile)
    for outcome in results:
        call_id, failed = outcome.tool_use_id, outcome.is_error
        tool_name = profile._tool_names.get(call_id)
        if tool_name is not None and tool_name not in profile._tools():
            # A tool outside the grant may only come back as an error, and is logged once.
            if not failed:
                raise ValueError('trial_unknown_tool_execution')
            if call_id not in profile._denied_calls:
                profile._denied_calls.add(call_id)
                denial = {
                    'type': 'tool_denied',
                    'name': tool_name,
                    'tool_use_id': call_id,
                    'reason': 'tool_unavailable_in_trial',
                }
                profile.denials.append(denial)
                events.append(denial)
        result = {'type': 'tool_result', 'id': call_id, 'is_error': failed}
        if detailed:
            # The pinned SDK puts no session on a UserMessage; the id used is the one of the
            # initialised client stream, not a field invented for the wire.
            result['content'] = _frozen(outcome.content)
            result['native_is_error'] = failed
            result['session_id'] = profile._native_session_id
        events.append(result)


def _result_events(profile, message, events):
    known_session = profile._native_session_id
    if known_session and known_session != message.session_id:
        raise ValueError('trial_native_session_mismatch')
    events.append(
        {
            'type': 'usage',
            'usage': _frozen(message.usage),
            'cost_usd': message.total_cost_usd,
            'model_usage': _frozen(message.model_usage),
            'session_id': message.session_id,
        }
    )
    final_text = message.result
    artifact_status = 'unknown'
    if isinstance(final_text, str) and len(final_text.encode('utf-8')) <= MAX_ASSET_BYTES:
        events.append({'type': 'artifact', 'content': final_text, 'hash': _sha256_text(final_text)})
        artifact_status = 'observed'
    installed = profile.installation_receipt(message.session_id, pending_events=events)
    if installed is not None:
        events.append(
            {'type': 'installation_receipt', 'receipt': installed, 'hash': _hash(installed)}
        )
    events.append(
        {
            'type': 'terminal',
            'subtype': message.subtype,
            'is_error': message.is_error,
            'artifact_status': artifact_status,
            'session_id': message.session_id,
            'api_error_status': message.api_error_status,
            'errors': _frozen(message.errors),
            'actual_models': sorted(profile.observed_models),
            'actual_reasoning_coverage': 'unknown',
        }
    )
