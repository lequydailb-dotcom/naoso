"""Checks that a Windows launch of the SDK116 trial query carries exactly the pinned arguments.

Nothing here touches the disk, a client or a process: it only compares values handed to it.
"""

import hashlib
import json
import re
import subprocess
from pathlib import PureWindowsPath
from typing import NamedTuple

# Bits for CREATE_NO_WINDOW, CREATE_SUSPENDED and DEBUG_ONLY_THIS_PROCESS, and nothing else.
_LAUNCH_FLAGS = 0x08000006
_MAX_COMMAND_CHARS = 32766
_FIXTURE_READ = 'mcp__fixture__fixture_read'
_SKILL_READ = 'mcp__skill__skill_asset_read'

# Each policy names the tools the query may allow and the in-process MCP servers it may declare.
_TOOL_POLICIES = {
    'fixture_only': ((_FIXTURE_READ,), ('fixture',)),
    'pinned_skill': ((_FIXTURE_READ, _SKILL_READ), ('fixture', 'skill')),
    'baseline_inline': ((_FIXTURE_READ,), ('fixture',)),
}
_BASE_PIN_KEYS = frozenset(
    {'version', 'cli_path', 'model', 'reasoning', 'prompt_hash', 'cwd', 'tools'}
)
_TEXT_PIN_KEYS = ('cli_path', 'model', 'reasoning', 'prompt_hash', 'cwd')
_EFFORT_LEVELS = ('low', 'medium', 'high', 'xhigh', 'max')
_SHA256_HEX = re.compile(r'[0-9a-f]{64}')


class _Slot(NamedTuple):
    """A position in the command whose value is captured instead of compared."""

    name: str


# The options SDK116 `_build_command` emits, in order, after the CLI path. A value of None means a
# bare flag; a `_Slot` value is read out and checked against the pin later. Matching this exact
# sequence rules out repeated flags, a different order, `--flag=value` spellings and overrides.
_OPTIONS = (
    ('--output-format', 'stream-json'),
    ('--verbose', None),
    ('--system-prompt', _Slot('prompt')),
    ('--tools', ''),
    ('--allowedTools', _Slot('allowed_tools')),
    ('--model', _Slot('model')),
    ('--permission-prompt-tool', 'stdio'),
    ('--permission-mode', 'default'),
    ('--settings', _Slot('settings')),
    ('--mcp-config', _Slot('mcp_config')),
    ('--strict-mcp-config', None),
    ('--setting-sources=', None),
    ('--no-session-persistence', None),
    ('--disable-slash-commands', None),
    ('--no-chrome', None),
    ('--restricted', None),
    ('--safe-mode', None),
    ('--effort', _Slot('reasoning')),
    ('--input-format', 'stream-json'),
)


def _flatten(options):
    shape = [_Slot('cli_path')]
    for flag, value in options:
        shape.append(flag)
        if value is not None:
            shape.append(value)
    return tuple(shape)


_COMMAND_SHAPE = _flatten(_OPTIONS)


def _reject():
    # The message stays generic on purpose: no prompt, command, settings or path may leak through it.
    raise ValueError('invalid_query_dispatch')


def _checked_text(value):
    """Return a string that has no NUL and survives UTF-16 encoding; reject anything else."""
    if type(value) is not str or '\x00' in value:
        _reject()
    try:
        value.encode('utf-16-le')
    except UnicodeEncodeError:
        _reject()
    return value


def _require_absolute(path):
    if not PureWindowsPath(_checked_text(path)).is_absolute():
        _reject()


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _digest_json(value):
    canonical = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False
    )
    return _digest(canonical)


def _parse_strict(raw):
    """Parse JSON, refusing repeated keys and the NaN/Infinity constants."""

    def unique_object(pairs):
        built = {}
        for key, item in pairs:
            if key in built:
                _reject()
            built[key] = item
        return built

    def no_constants(_name):
        _reject()

    try:
        return json.loads(raw, object_pairs_hook=unique_object, parse_constant=no_constants)
    except (ValueError, RecursionError):
        raise ValueError('invalid_query_dispatch') from None


def _read_pin(expected):
    """Validate the closed pin; return a private copy plus the version and chosen policy."""
    if type(expected) is not dict or any(type(key) is not str for key in expected):
        _reject()
    version = expected.get('version')
    if type(version) is not int or version not in (1, 2):
        _reject()
    wanted_keys = (_BASE_PIN_KEYS | {'tool_policy'}) if version == 2 else _BASE_PIN_KEYS
    if set(expected) != wanted_keys:
        _reject()
    pin = dict(expected)
    # Version 1 predates tool policies and always meant the fixture plus skill pair.
    policy = pin['tool_policy'] if version == 2 else 'pinned_skill'
    if type(policy) is not str or policy not in _TOOL_POLICIES:
        _reject()
    allowed, _servers = _TOOL_POLICIES[policy]
    for key in _TEXT_PIN_KEYS:
        _checked_text(pin[key])
    pinned_tools = pin['tools']
    model = pin['model']
    shape_ok = (
        bool(model)
        and not model.startswith('-')
        and pin['reasoning'] in _EFFORT_LEVELS
        and _SHA256_HEX.fullmatch(pin['prompt_hash']) is not None
        and type(pinned_tools) is list
        and all(type(tool) is str for tool in pinned_tools)
        and pinned_tools == list(allowed)
    )
    if not shape_ok:
        _reject()
    pin['tools'] = list(pinned_tools)
    _require_absolute(pin['cli_path'])
    _require_absolute(pin['cwd'])
    return pin, version, policy


def _read_launch(argv, command_line, executable, cwd, creationflags, pin):
    """Check the process-creation inputs and return a copy of the argument list."""
    launch_ok = (
        type(argv) is list
        and len(argv) == len(_COMMAND_SHAPE)
        and executable is None
        and type(creationflags) is int
        and creationflags == _LAUNCH_FLAGS
    )
    if not launch_ok:
        _reject()
    args = list(argv)
    for arg in args:
        _checked_text(arg)
    _checked_text(command_line)
    _checked_text(cwd)
    if cwd != pin['cwd']:
        _reject()
    # Windows caps a command line at 32766 UTF-16 units; the line must be what list2cmdline builds.
    if len(command_line.encode('utf-16-le')) // 2 > _MAX_COMMAND_CHARS:
        _reject()
    if subprocess.list2cmdline(args) != command_line:
        _reject()
    return args


def _fill_slots(args):
    """Walk the arguments against the fixed shape, returning what landed in each slot."""
    captured = {}
    for given, wanted in zip(args, _COMMAND_SHAPE):
        if isinstance(wanted, _Slot):
            captured[wanted.name] = given
        elif given != wanted:
            _reject()
    return captured


def _read_settings(raw):
    settings = _parse_strict(raw)
    if type(settings) is not dict or set(settings) != {'fastMode', 'disableAllHooks'}:
        _reject()
    if settings['fastMode'] is not False or settings['disableAllHooks'] is not True:
        _reject()
    return settings


def _read_mcp_config(raw, servers):
    config = _parse_strict(raw)
    if type(config) is not dict or set(config) != {'mcpServers'}:
        _reject()
    declared = config['mcpServers']
    if type(declared) is not dict or set(declared) != set(servers):
        _reject()
    for server_name, entry in declared.items():
        if type(entry) is not dict or set(entry) != {'type', 'name'}:
            _reject()
        kind, label = entry['type'], entry['name']
        if type(kind) is not str or kind != 'sdk':
            _reject()
        if type(label) is not str or label != server_name:
            _reject()
    return config


def validate_query_dispatch(argv, *, command_line, executable, cwd, creationflags, expected):
    """Confirm a Windows query launch matches its pin and return only a sanitized summary.

    `expected` is a closed pin: cli_path, the chosen model and reasoning effort, the SHA-256 of the
    raw UTF-8 prompt, the workspace cwd and the exact tools list. Version 1 is the fixture and skill
    inventory with result bytes. Version 2 adds `tool_policy`: `fixture_only` for the existing
    operation inventory, `pinned_skill` for the two read-only tools, or `baseline_inline` with the
    fixture tool alone for the native baseline bundle. Picking a policy grants no role and starts
    nothing.

    Only the installed SDK116 trial query shape is accepted, including the stdio permission-prompt
    option its SDKClient passes. The raw command line must equal `subprocess.list2cmdline(argv)`,
    `executable` must be None and `creationflags` must be exactly the hidden, suspended, debug-only
    set. Nothing is repaired or normalized, and a prompt that looks like a flag is refused.

    Any failure raises ValueError with one generic message. On success the summary holds the chosen
    model, effort and tools, hashes that bind the raw argv, command and pins without echoing them,
    and coverage marked unknown for the OS boundary, the image, provider acceptance and internal
    reasoning. Passing a captured launch here does not prove the OS saw it; interception, image and
    lifetime proof and session binding are checked elsewhere.
    """
    pin, version, policy = _read_pin(expected)
    allowed, servers = _TOOL_POLICIES[policy]
    args = _read_launch(argv, command_line, executable, cwd, creationflags, pin)
    slots = _fill_slots(args)
    prompt = slots['prompt']
    matches_pin = (
        slots['cli_path'] == pin['cli_path']
        and slots['model'] == pin['model']
        and slots['reasoning'] == pin['reasoning']
        and slots['allowed_tools'] == ','.join(allowed)
        and not prompt.startswith('-')
        and _digest(prompt) == pin['prompt_hash']
    )
    if not matches_pin:
        _reject()
    settings = _read_settings(slots['settings'])
    mcp_config = _read_mcp_config(slots['mcp_config'], servers)
    summary = {
        'version': version,
        'verdict': 'pass',
        'basis': 'query_argument_consistency',
        'model': slots['model'],
        'reasoning': slots['reasoning'],
        'prompt_hash': pin['prompt_hash'],
        'tools': list(allowed),
        'argv_hash': _digest_json(args),
        'command_line_hash': _digest(command_line),
        'cli_path_hash': _digest(pin['cli_path']),
        'cwd_hash': _digest(cwd),
        'settings_hash': _digest_json(settings),
        'mcp_config_hash': _digest_json(mcp_config),
        'expected_hash': _digest_json(pin),
        'creationflags': creationflags,
    }
    summary['coverage'] = dict.fromkeys(
        ('os_boundary', 'image', 'provider_acceptance', 'internal_reasoning'), 'unknown'
    )
    if version == 2:
        summary['tool_policy'] = policy
    return summary
