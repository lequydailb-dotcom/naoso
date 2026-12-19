"""SDK client for one qualified native profile, plus proof of the original stdin write.

The proof only says the user frame went down the pipe in full. Whether the native process read
it, whether the provider accepted it and whether the model understood it are all left unknown;
anyone using a result has to join it with the dispatch, image and session evidence recorded
under the frozen pipeline qualification.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import replace

from improvement_native_protocol import (
    _canonical,
    _parse,
    _fields,
    _digest,
    _uint,
    _identity,
    MAX_PRIVATE_BYTES,
)

_KINDS = ('trial', 'operation')
_BASIS = 'qualified_original_stdin_write'
# SDK 0.2.116 sends string queries under this wire session; it is not the native init UUID.
_WIRE_SESSION = 'default'

_COVERAGE = {
    'stdin': 'completed_original_stream_write',
    'native_read_ack': 'unknown',
    'provider_acceptance': 'unknown',
    'comprehension': 'unknown',
}

_PROOF_KEYS = frozenset(
    {
        'version',
        'basis',
        'kind',
        'identity',
        'data_hash',
        'user_prompt_hash',
        'user_frame_hash',
        'write_nonce',
        'wire_session_id',
        'native_pid',
        'native_birth',
        'dispatch_nonce',
        'dispatch_hash',
        'coverage',
    }
)
_PROOF_DIGESTS = (
    'data_hash',
    'user_prompt_hash',
    'user_frame_hash',
    'write_nonce',
    'dispatch_nonce',
    'dispatch_hash',
)
_POLICY_KEYS = frozenset(
    {'version', 'cli_path', 'model', 'reasoning', 'prompt_hash', 'cwd', 'tools', 'tool_policy'}
)
_RUNTIME_PINNED = ('cli_path', 'model', 'reasoning')
_WORKER_CHANNELS = ('adapter_version', 'auth_status', 'sdk_version', 'query')
_FIXTURE_TOOL = 'mcp__fixture__fixture_read'
_SKILL_TOOL = 'mcp__skill__skill_asset_read'


def _copy(value):
    """Deep, canonical copy so callers never share mutable state with us."""
    return _parse(_canonical(value))


def _sha(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest()


def _frame(prompt):
    """The exact stdin line SDK 0.2.116 writes for a plain string query."""
    if type(prompt) is not str:
        raise ValueError('invalid_native_user_prompt')
    message = {
        'type': 'user',
        'message': {'role': 'user', 'content': prompt},
        'parent_tool_use_id': None,
        'session_id': _WIRE_SESSION,
    }
    line = json.dumps(message) + '\n'
    if len(line.encode('utf-8')) > MAX_PRIVATE_BYTES:
        raise ValueError('native_user_frame_too_large')
    return line


def _proof_agrees(proof, kind, claimed, wanted, data_hash, user_prompt):
    return (
        type(proof['version']) is int
        and proof['version'] == 1
        and proof['basis'] == _BASIS
        and proof['kind'] == kind
        and claimed == wanted
        and proof['data_hash'] == data_hash
        and proof['wire_session_id'] == _WIRE_SESSION
        and proof['coverage'] == _COVERAGE
        and proof['user_prompt_hash'] == _sha(user_prompt)
        and proof['user_frame_hash'] == _sha(_frame(user_prompt))
    )


def validate_input_delivery(proof, *, kind, identity, data_hash, user_prompt):
    """Check that a delivery proof is internally consistent and matches the request.

    Passing this check does not show that anything ran; it only rules out a malformed or
    mismatched proof.
    """
    if type(kind) is not str or kind not in _KINDS:
        raise ValueError('invalid_native_delivery')
    wanted = _identity(kind, identity)
    _fields(identity, wanted)
    _digest(data_hash)
    checked = _copy(proof)
    _fields(checked, _PROOF_KEYS)
    claimed = _identity(kind, checked['identity'])
    _fields(checked['identity'], claimed)
    if not _proof_agrees(checked, kind, claimed, wanted, data_hash, user_prompt):
        raise ValueError('invalid_native_delivery')
    for name in _PROOF_DIGESTS:
        _digest(checked[name])
    _uint(checked['native_pid'], 32)
    _uint(checked['native_birth'])
    if checked['write_nonce'] == checked['dispatch_nonce']:
        raise ValueError('invalid_native_delivery')
    return checked


def _worker_is_live(cls, owner, kind, worker_type):
    return (
        cls is NativeProfileBinding
        and type(owner) is worker_type
        and owner._qualification
        and kind == 'trial'
        and owner._namespace == kind
        and owner._adopted
        and not owner._closing
        and not owner._closed
        and not owner._failed
    )


def _worker_still_bound(owner, packet, runtime, environment, identity, data_hash, binding_of, live):
    """The worker's packet, runtime, environment and channels are still the ones it adopted."""
    return not (
        packet['qualification']['version'] != 2
        or owner._binding != binding_of(packet)
        or getattr(runtime, '_qualification_owner', None) is not owner
        or not owner._runtime_owns_images
        or live() != environment
        or owner._private.closed
        or owner._private._binding != owner._binding
        or identity != owner._binding['identity']
        or data_hash != packet['request']['receipt']['input_hash']
        or tuple(owner._channels) != _WORKER_CHANNELS
        or any(
            runtime._channels[name] is not channel or channel.closed
            for name, channel in owner._channels.items()
        )
    )


def _record_is_owned(record, channel):
    return not (
        record['channel'] is not channel
        or record['socket'] is not channel._socket
        or record['state'] != 'channel_owned'
        or record['acquisition_unknown']
        or record['close_succeeded']
        or record['close_authority_lost']
        or record['socket'].fileno() < 0
    )


def _allowed_tools(tool_policy):
    tools = [_FIXTURE_TOOL]
    if tool_policy == 'pinned_skill':
        tools.append(_SKILL_TOOL)
    return tools


def _policy_fits(kind, policy, runtime):
    """The query policy is version 2, consistent with its kind and pinned to this runtime."""
    mode = policy['tool_policy']
    if kind == 'trial':
        kind_allows = mode in ('pinned_skill', 'baseline_inline')
    else:
        kind_allows = kind == 'operation' and mode == 'fixture_only'
    tools = _allowed_tools(mode)
    return (
        type(policy['version']) is int
        and policy['version'] == 2
        and policy['tools'] == tools
        and kind_allows
        and all(policy[name] == runtime._pin[name] for name in _RUNTIME_PINNED)
        and policy['cwd'] == runtime._cwd
    )


def _options_fit(options, policy, options_type):
    return (
        type(options) is options_type
        and type(options.system_prompt) is str
        and _sha(options.system_prompt) == policy['prompt_hash']
        and options.model == policy['model']
        and options.effort == policy['reasoning']
        and str(options.cli_path) == policy['cli_path']
        and str(options.cwd) == policy['cwd']
        and options.allowed_tools == policy['tools']
        and options.tools == []
    )


class NativeProfileBinding:
    """Hands out exactly one SDK client; the surrounding worker still owns runtime cleanup."""

    def __init__(
        self, runtime, *, kind, identity, data_hash, user_prompt, environment, query_policy
    ):
        from improvement_native_sdk import _environment

        self._initialize(
            runtime,
            kind=kind,
            identity=identity,
            data_hash=data_hash,
            user_prompt=user_prompt,
            environment=_environment(environment),
            query_policy=query_policy,
        )

    @classmethod
    def from_qualification_worker(
        cls, owner, *, kind, identity, data_hash, user_prompt, query_policy
    ):
        from improvement_native_worker import NativeWorkerSessionV2
        from improvement_qualification_protocol import validate_startup3, worker_binding3
        from improvement_qualification_environment import validate_dummy_environment
        import os

        if not _worker_is_live(cls, owner, kind, NativeWorkerSessionV2):
            raise TypeError('active_qualification_worker_required')
        startup = validate_startup3(owner._packet)
        owner._same_loop()
        dummy_env = validate_dummy_environment(startup['environment'])
        invocations = owner.invocations
        if not _worker_still_bound(
            owner,
            startup,
            invocations,
            dummy_env,
            identity,
            data_hash,
            worker_binding3,
            lambda: dict(os.environ),
        ):
            raise ValueError('qualification_profile_owner_changed')
        owned = (owner._private, *owner._channels.values())
        if len(owner._records) != len(owned):
            raise ValueError('qualification_profile_owner_changed')
        for record, channel in zip(owner._records, owned):
            if not _record_is_owned(record, channel):
                raise ValueError('qualification_profile_owner_changed')
        binding = cls.__new__(cls)
        binding._initialize(
            invocations,
            kind=kind,
            identity=identity,
            data_hash=data_hash,
            user_prompt=user_prompt,
            environment=dummy_env,
            query_policy=query_policy,
        )
        return binding

    def _initialize(
        self, runtime, *, kind, identity, data_hash, user_prompt, environment, query_policy
    ):
        from improvement_native_sdk import NativeInvocationSet

        if type(runtime) is not NativeInvocationSet:
            raise TypeError('concrete_native_runtime_required')
        if runtime.closed or runtime._closing or runtime._poisoned:
            raise ValueError('native_runtime_unavailable')
        if type(kind) is not str or kind not in _KINDS:
            raise ValueError('invalid_native_profile')
        normalized = _identity(kind, identity)
        _fields(identity, normalized)
        self._identity = _copy(normalized)
        _digest(data_hash)
        if environment != runtime._environment:
            raise ValueError('native_profile_environment_drift')
        requested = _copy(query_policy)
        _fields(requested, _POLICY_KEYS)
        if not _policy_fits(kind, requested, runtime):
            raise ValueError('native_profile_query_policy_drift')
        _digest(requested['prompt_hash'])
        self._frame = _frame(user_prompt)
        self._user_prompt = user_prompt
        self._runtime = runtime
        self._kind = kind
        self._data_hash = data_hash
        self._environment = environment
        self._policy = requested
        self._write_nonce = secrets.token_hex(32)
        self._used = False
        self._transport = None
        self._delivery = None

    @property
    def completed_delivery(self):
        if self._delivery is None:
            return None
        return _copy(self._delivery)

    def create_client(self, options):
        if self._used:
            raise ValueError('native_profile_client_already_used')
        self._used = True
        from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

        if not _options_fit(options, self._policy, ClaudeAgentOptions):
            raise ValueError('native_profile_options_drift')
        child_options = replace(options, env=dict(self._environment))
        self._transport = self._runtime.transport(
            child_options,
            query_policy=_copy(self._policy),
            on_user_write=self._completed_user_write,
        )
        # The client keeps the caller's options (and the SDK callbacks on them); only the
        # transport built above carries the copied child environment.
        return ClaudeSDKClient(options=options, transport=self._transport)

    def _write_is_bound(self, transport, process, stdin, creation, dispatch_nonce, dispatch_hash):
        native_entry = transport._native_entry
        if native_entry is None:
            return False
        return (
            transport._native_user is True
            and transport._process is process
            and process is native_entry['capture'].process
            and process.stdin is stdin
            and transport._stdin_stream is not None
            and transport._stdin_stream.transport_stream is stdin
            and _canonical(creation) == _canonical(native_entry['creation'])
            and dispatch_nonce == self._runtime._channels['query']._nonce
            and dispatch_hash == hashlib.sha256(_canonical(native_entry['dispatch'])).hexdigest()
        )

    async def _completed_user_write(
        self, data, *, process, stdin, creation, dispatch_nonce, dispatch_hash
    ):
        current = self._transport
        if self._delivery is not None or current is None or data != self._frame:
            raise ValueError('native_input_delivery_refused')
        if not self._write_is_bound(
            current, process, stdin, creation, dispatch_nonce, dispatch_hash
        ):
            raise ValueError('native_input_delivery_unbound')
        self._delivery = validate_input_delivery(
            {
                'version': 1,
                'basis': _BASIS,
                'kind': self._kind,
                'identity': _copy(self._identity),
                'data_hash': self._data_hash,
                'user_prompt_hash': _sha(self._user_prompt),
                'user_frame_hash': _sha(data),
                'write_nonce': self._write_nonce,
                'wire_session_id': _WIRE_SESSION,
                'native_pid': creation['native_pid'],
                'native_birth': creation['native_birth'],
                'dispatch_nonce': dispatch_nonce,
                'dispatch_hash': dispatch_hash,
                'coverage': dict(_COVERAGE),
            },
            kind=self._kind,
            identity=self._identity,
            data_hash=self._data_hash,
            user_prompt=self._user_prompt,
        )
