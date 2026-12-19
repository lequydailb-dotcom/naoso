"""Shape and consistency checks for the engineering-only startup3 packet.

This module grants nothing: it never launches a process and never vouches for an account. It
also observes nothing (no files, environment, clock, registry or processes). The authenticated
native owner has to hand over this exact startup and separately prove its source, the private
channel it came through, the empty HOME, the active scope, the budget and the M0 joins. The
production startup2 parser keeps rejecting every one of these engineering extensions.
"""

from __future__ import annotations

import hashlib
import math
from pathlib import PurePosixPath, PureWindowsPath
import re

from improvement_native_protocol import (
    _canonical,
    _digest,
    _fields,
    _parse,
    _text,
    _tree,
    validate_startup2,
    worker_binding,
    MAX_PRIVATE_BYTES,
)
from improvement_qualification_environment import _endpoint, validate_dummy_environment

_SCOPE_KEYS = frozenset(
    {
        'version',
        'domain',
        'account_ready',
        'run_nonce',
        'root',
        'brain_id',
        'pin_hash',
        'release_fingerprint',
        'review_hash',
        'endpoint',
        'maximum_queries',
        'created_at',
        'deadline_at',
    }
)
_SCOPE_DIGESTS = ('run_nonce', 'pin_hash', 'release_fingerprint', 'review_hash')
_MAX_SCOPE_SECONDS = 3600

_PIN_KEYS = frozenset(
    {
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
    }
)
_REASONING_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
_SEMVER = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+')

_LINK_KEYS = frozenset(
    {
        'version',
        'domain',
        'run_hash',
        'brain_id',
        'kind',
        'subject_id',
        'attempt',
        'request_hash',
        'workspace_hash',
        'materialization_hash',
        'engine_config_hash',
        'capability_hash',
        'call_id',
        'call_binding',
    }
)
_LINK_DIGESTS = (
    'run_hash',
    'request_hash',
    'workspace_hash',
    'materialization_hash',
    'engine_config_hash',
    'capability_hash',
)
_CALL_KEYS = frozenset(
    {'brain_id', 'purpose', 'context_ref', 'mirror_ref', 'reason_ref', 'attempt'}
)
_CONTEXT_REF = re.compile(r'improvement:[A-Za-z0-9_.:-]{1,160}')

_STARTUP_KEYS = frozenset(
    {
        'version',
        'type',
        'kind',
        'launch_nonce',
        'worker_pid',
        'worker_birth',
        'private_share',
        'images',
        'request',
        'environment',
        'qualification',
    }
)
_QUALIFICATION_KEYS_V1 = frozenset(
    {'version', 'run_hash', 'scope', 'environment_hash', 'attempt_link'}
)
_QUALIFICATION_KEYS_V2 = _QUALIFICATION_KEYS_V1 | {'preflight_hash', 'query_binding'}
# Dummy-provider variables that startup2 must never see.
_ENGINEERING_ONLY_ENV = ('ANTHROPIC_API_KEY', 'ANTHROPIC_BASE_URL')
# Environment paths that only have to stay inside the qualification root.
_ROOTED_ENV = (
    'TEMP',
    'TMP',
    'NAOTA_STATE_DIR',
    'BRAINS_DIR',
    'OBSIDIAN_VAULT_PATH',
    'BRAIN_PATH',
    'SOURCES_PATH',
)

_QUERY_BINDING_KEYS = frozenset(
    {
        'version',
        'domain',
        'supported',
        'account_ready',
        'run_hash',
        'preflight_hash',
        'kind',
        'subject_id',
        'attempt',
        'request_hash',
        'workspace_hash',
        'materialization_hash',
        'engine_config_hash',
        'authority_hash',
    }
)
# Fields a query binding copies straight from its attempt link.
_LINK_COPIED = (
    'run_hash',
    'kind',
    'subject_id',
    'request_hash',
    'workspace_hash',
    'materialization_hash',
    'engine_config_hash',
)
_QUERY_BINDING_DIGESTS = (
    'run_hash',
    'preflight_hash',
    'request_hash',
    'workspace_hash',
    'materialization_hash',
    'engine_config_hash',
    'authority_hash',
)

_OBSERVATION_KEYS = frozenset(
    {
        'platform',
        'cli_hash',
        'sdk_version',
        'profile_hash',
        'managed_policy',
        'cli_version',
        'auth',
    }
)
_OBSERVED_PIN_FIELDS = ('cli_hash', 'sdk_version', 'profile_hash', 'cli_version')
_AUTH_TEXT = ('method', 'provider', 'plan')


def _fingerprint(value):
    return hashlib.sha256(_canonical(value)).hexdigest()


def _snapshot(value):
    """A detached copy of validated data, so later edits by the caller cannot reach it."""
    return _parse(_canonical(value))


def _path(text):
    """A normalised absolute path: a lettered Windows drive path or a POSIX path, no dot parts."""
    _text(text, 4000)
    if {'.', '..'} & set(text.replace('\\', '/').split('/')):
        raise ValueError('qualification_path_invalid')
    windows = PureWindowsPath(text)
    if windows.is_absolute():
        if re.fullmatch('[A-Za-z]:', windows.drive) is None:
            raise ValueError('qualification_path_invalid')
        parsed = windows
    else:
        parsed = PurePosixPath(text)
        if '\\' in text or not parsed.is_absolute():
            raise ValueError('qualification_path_invalid')
    if str(parsed) != text:
        raise ValueError('qualification_path_invalid')
    return parsed


def _within(text, root):
    """Parse `text` as a path that must sit under `root` and use the same path flavour."""
    inner = _path(text)
    if type(inner) is type(root) and inner.is_relative_to(root):
        return inner
    raise ValueError('qualification_path_foreign')


def _is_timestamp(value):
    return type(value) in (int, float) and math.isfinite(value)


def validate_scope(value):
    """Closed, bounded scope data only; a hash that matches it is still not authority."""
    _tree(value)
    _fields(value, _SCOPE_KEYS)
    budget = value['maximum_queries']
    acceptable = (
        type(value['version']) is int
        and value['version'] == 1
        and value['domain'] == 'qualification'
        and value['account_ready'] is False
        and type(budget) is int
        and 1 <= budget <= 32
    )
    if not acceptable:
        raise ValueError('qualification_scope_invalid')
    for field in _SCOPE_DIGESTS:
        _digest(value[field])
    _endpoint(value['endpoint'])
    if not (_is_timestamp(value['created_at']) and _is_timestamp(value['deadline_at'])):
        raise ValueError('qualification_scope_invalid')
    if not 0 < value['deadline_at'] - value['created_at'] <= _MAX_SCOPE_SECONDS:
        raise ValueError('qualification_scope_invalid')
    root_path = _path(value['root'])
    if _within(value['brain_id'], root_path) != root_path / 'brain':
        raise ValueError('qualification_brain_invalid')
    return _snapshot(value)


def _check_pin(pin):
    _fields(pin, _PIN_KEYS)
    expected = (
        type(pin['version']) is int
        and pin['version'] == 1
        and pin['provider'] == 'anthropic-cli'
        and pin['engine_id'] == 'claude-sdk'
        and pin['sdk_version'] == '0.2.116'
        and pin['profile_version'] == 'claude-owned-images-v3'
        and pin['reasoning'] in _REASONING_LEVELS
    )
    if not expected:
        raise ValueError('qualification_pin_invalid')
    for name, item in pin.items():
        if name == 'version':
            continue
        _text(item)
    _digest(pin['cli_hash'])
    _digest(pin['profile_hash'])
    _path(pin['cli_path'])
    if _SEMVER.fullmatch(pin['cli_version']) is None:
        raise ValueError('qualification_pin_invalid')


def _check_link(link, *, kind, request, scope, run_hash):
    """The attempt link names this run, scope, stored_receipt and capability, and a matching call."""
    _fields(link, _LINK_KEYS)
    call_id = link['call_id']
    well_typed = (
        type(link['version']) is int
        and link['version'] == 1
        and link['domain'] == 'qualification'
        and type(call_id) is int
        and 1 <= call_id < 2**63
    )
    if not well_typed:
        raise ValueError('qualification_link_invalid')
    for name in _LINK_DIGESTS:
        _digest(link[name])
    stored_receipt = request['receipt']
    subject = stored_receipt[kind + '_id']
    consistent = (
        link['run_hash'] == run_hash
        and link['brain_id'] == scope['brain_id']
        and link['kind'] == kind
        and link['subject_id'] == subject
        and type(link['attempt']) is int
        and link['attempt'] == stored_receipt['attempt']
        and link['workspace_hash'] == _fingerprint(stored_receipt)
        and link['materialization_hash'] == stored_receipt['input_hash']
        and link['engine_config_hash'] == scope['pin_hash']
        and link['capability_hash'] == request['capability_hash']
    )
    if not consistent:
        raise ValueError('qualification_link_inconsistent')
    call = link['call_binding']
    _fields(call, _CALL_KEYS)
    wanted = {
        'brain_id': scope['brain_id'],
        'purpose': 'improve_probe' if kind == 'trial' else stored_receipt['purpose'],
        'mirror_ref': 'improvement_' + kind + ':' + subject,
    }
    wanted['reason_ref'] = wanted['mirror_ref'] + ':attempt:' + str(stored_receipt['attempt'])
    call_agrees = (
        all(call[name] == item for name, item in wanted.items())
        and type(call['attempt']) is int
        and call['attempt'] == stored_receipt['attempt']
    )
    if not call_agrees:
        raise ValueError('qualification_call_inconsistent')
    context_ref = call['context_ref']
    _text(context_ref, 1000)
    if _CONTEXT_REF.fullmatch(context_ref) is None:
        raise ValueError('qualification_call_inconsistent')


def _base(startup):
    """The startup2 packet hidden inside a startup3, minus every engineering-only field."""
    dummy = validate_dummy_environment(startup['environment'])
    packet = {name: item for name, item in startup.items() if name != 'qualification'}
    packet['version'] = 2
    packet['type'] = 'startup2'
    packet['environment'] = {
        name: item for name, item in dummy.items() if name not in _ENGINEERING_ONLY_ENV
    }
    return packet


def _check_env_paths(env, root):
    """HOME is its own folder under the root with the Windows profile folders inside it, and
    every other path variable also stays under the root."""
    profile = _within(env['HOME'], root)
    roaming = profile / 'AppData' / 'Roaming'
    local = profile / 'AppData' / 'Local'
    if (
        profile == root
        or env['USERPROFILE'] != str(profile)
        or _within(env['APPDATA'], root) != roaming
        or _within(env['LOCALAPPDATA'], root) != local
    ):
        raise ValueError('qualification_home_inconsistent')
    for variable in _ROOTED_ENV:
        _within(env[variable], root)


def validate_startup3(value):
    _tree(value)
    _fields(value, _STARTUP_KEYS)
    if not (type(value['version']) is int and value['version'] == 3):
        raise ValueError('invalid_qualification_startup')
    if value['type'] != 'startup3':
        raise ValueError('invalid_qualification_startup')
    # The extra fields are translated away on purpose, here only: the production startup2
    # parser never sees the engineering environment or scope.
    validate_startup2(_base(value))
    section = value['qualification']
    allowed = _QUALIFICATION_KEYS_V2 if section.get('version') == 2 else _QUALIFICATION_KEYS_V1
    _fields(section, allowed)
    version = section['version']
    if type(version) is not int or version not in (1, 2):
        raise ValueError('invalid_qualification_startup')
    _digest(section['run_hash'])
    _digest(section['environment_hash'])
    scope = validate_scope(section['scope'])
    request = value['request']
    pin = request['config_pin']
    _check_pin(pin)
    env = value['environment']
    if (
        section['run_hash'] != _fingerprint(scope)
        or scope['pin_hash'] != _fingerprint(pin)
        or section['environment_hash'] != _fingerprint(env)
        or env['ANTHROPIC_BASE_URL'] != scope['endpoint']
    ):
        raise ValueError('qualification_startup_inconsistent')
    root = _path(scope['root'])
    _check_env_paths(env, root)
    kind = value['kind']
    if kind == 'preflight':
        if version != 1 or section['attempt_link'] is not None:
            raise ValueError('qualification_preflight_link_forbidden')
        return _snapshot(value)
    _within(request['workspace_root'], root)
    _within(request['receipt'].get('path'), root)
    _check_link(
        section['attempt_link'],
        kind=kind,
        request=request,
        scope=scope,
        run_hash=section['run_hash'],
    )
    if version == 2:
        validate_query_binding(
            section['query_binding'],
            link=section['attempt_link'],
            preflight_hash=section['preflight_hash'],
        )
    return _snapshot(value)


def _follows_link(binding, link, preflight_hash, authority):
    """A query binding repeats its attempt link and preflight exactly."""
    return (
        type(binding['attempt']) is int
        and binding['attempt'] == link['attempt']
        and binding['preflight_hash'] == preflight_hash
        and all(binding[field] == link[field] for field in _LINK_COPIED)
        and authority == link['capability_hash']
    )


def validate_query_binding(value, *, link, preflight_hash):
    _fields(value, _QUERY_BINDING_KEYS)
    _digest(preflight_hash)
    authority = value['authority_hash']
    unsupported_v1 = (
        type(value['version']) is int
        and value['version'] == 1
        and value['domain'] == 'qualification'
        and value['supported'] is False
        and value['account_ready'] is False
    )
    if not (
        unsupported_v1
        and _follows_link(value, link, preflight_hash, authority)
        and _fingerprint({key: item for key, item in value.items() if key != 'authority_hash'})
        == authority
    ):
        raise ValueError('qualification_query_binding_inconsistent')
    for field in _QUERY_BINDING_DIGESTS:
        _digest(value[field])
    return _snapshot(value)


def encode_startup3(value):
    line = _canonical(validate_startup3(value)) + b'\n'
    if len(line) > MAX_PRIVATE_BYTES:
        raise ValueError('qualification_startup_too_large')
    return line


def decode_startup3(raw):
    framed = type(raw) is bytes and raw.endswith(b'\n') and len(raw) <= MAX_PRIVATE_BYTES
    if not framed:
        raise ValueError('invalid_qualification_startup')
    return validate_startup3(_parse(raw.removesuffix(b'\n')))


def worker_binding3(value):
    """The real private-channel incarnation and nonces; the packet data adds no provenance."""
    checked = validate_startup3(value)
    return worker_binding(_base(checked))


def validate_technical_observation(value, *, pin):
    """Check the fixed diagnostic observation. It grants no account capability at all."""
    _check_pin(pin)
    _tree(value)
    _fields(value, _OBSERVATION_KEYS)
    if (
        value['platform'] != 'win32'
        or value['managed_policy'] != 'absent'
        or any(value[name] != pin[name] for name in _OBSERVED_PIN_FIELDS)
    ):
        raise ValueError('qualification_observation_drift')
    auth = value['auth']
    _fields(auth, {'logged_in', 'method', 'provider', 'plan'})
    if type(auth['logged_in']) is not bool:
        raise ValueError('qualification_auth_invalid')
    for name in _AUTH_TEXT:
        if auth[name] is not None:
            _text(auth[name], 128)
    on_subscription = auth['method'] == 'claude.ai' or auth['plan'] is not None
    if on_subscription:
        raise PermissionError('qualification_subscription_forbidden')
    return _snapshot(value)
