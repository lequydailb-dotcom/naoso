"""A SHORT description of one tool call, so the chat's progress block says what is happening.

The bug behind it: the "Đang chạy công cụ" block showed nothing but "Đang gọi: Bash", "Đang gọi:
Read" twenty times in a row, with no way to tell which command ran or which file was read. The
engines DO send the call's parameters (Claude/Grok/Antigravity as `input`, Codex as a raw `item`);
main.py simply threw them away and passed only the name down to the dashboard.

`chi_tiet` pulls ONE readable line out of those parameters: a shell command, a file path, a search
pattern, a URL, a search query. When nothing fits it returns "" and the dashboard keeps its old
label rather than making one up. It only reads and never raises: an odd payload just yields "".

Keys match regardless of case. Antigravity names its parameters in PascalCase (`CommandLine`,
`Path`, `AbsolutePath`, `TargetFile`, measured on agy 1.5.15), and a lowercase-only lookup left
every agy step without a label, so the chat read "Run command", "Read file" twenty times over."""

import json

# One line in the chat; longer text is cut, a human eye does not need the full version.
TRAN = 160
_PATH_KEEP = 3  # trailing segments kept of a long absolute path
_LONG_PATH = 40
_MAX_DEPTH = 3
_ELLIPSIS = '…'

# Lowercase, in order of preference. The key saying WHAT is being done (Bash's description,
# Antigravity's toolSummary, both written by the model for a person) beats the technical detail
# (the command); paths, URLs and search text come after that.
_KEYS = (
    'description',
    'toolsummary',
    'command',
    'cmd',
    'commandline',
    'file_path',
    'notebook_path',
    'absolutepath',
    'targetfile',
    'path',
    'directorypath',
    'url',
    'uri',
    'pattern',
    'query',
    'q',
    'searchpath',
    'searchdirectory',
    'prompt',
    'skill',
    'name',
    'title',
    'text',
)
_COMMAND_KEYS = frozenset({'command', 'cmd', 'commandline'})
_NESTED_KEYS = ('arguments', 'input', 'parameters', 'args')

# Shell wrappers around the real command: the reader wants what is inside.
_SHELL_PREFIXES = (
    'bash -lc ',
    'sh -c ',
    '/bin/bash -lc ',
    '/bin/sh -c ',
    'cmd.exe /c ',
    'cmd /c ',
)


def _single_line(text) -> str:
    flat = ' '.join(str(text).split())
    if len(flat) > TRAN:
        flat = flat[: TRAN - 1].rstrip() + _ELLIPSIS
    return flat


def _looks_absolute(text: str) -> bool:
    return text.startswith('/') or (len(text) > 2 and text[1] == ':')


def _short_path(text: str) -> str:
    """A long absolute path (/root/.naota/brains/x/wiki/a.md) keeps only its last 3 segments."""
    if len(text) <= _LONG_PATH or ' ' in text or not _looks_absolute(text):
        return text
    segments = text.replace('\\', '/').rstrip('/').split('/')
    if len(segments) <= _PATH_KEEP:
        return text
    return _ELLIPSIS + '/' + '/'.join(segments[-_PATH_KEEP:])


def _strip_shell(command: str) -> str:
    lowered = command.lower()
    prefix = next((p for p in _SHELL_PREFIXES if lowered.startswith(p)), '')
    if not prefix:
        return command
    return command[len(prefix) :].strip().strip('\'"')


def _path_list(paths: list) -> str:
    shown = ', '.join(_short_path(path) for path in paths[:_PATH_KEEP])
    return shown + (' ' + _ELLIPSIS if len(paths) > _PATH_KEEP else '')


def _first_named_value(fields: dict) -> str:
    for key in _KEYS:
        value = fields.get(key)
        # Codex sends a command as a list: ["bash", "-lc", "..."].
        if isinstance(value, list) and value and all(isinstance(part, str) for part in value):
            value = ' '.join(value)
        if not isinstance(value, str) or not value.strip():
            continue
        value = value.strip()
        if key in _COMMAND_KEYS:
            value = _strip_shell(value)
        return _short_path(value)
    return ''


def _patched_paths(changes) -> str:
    """Codex apply_patch: `changes` is [{path: ...}, ...] or {path: {...}}."""
    if isinstance(changes, dict):
        return _path_list(list(changes)) if changes else ''
    if not isinstance(changes, list):
        return ''
    paths = [
        entry.get('path') for entry in changes if isinstance(entry, dict) and entry.get('path')
    ]
    return _path_list(paths) if paths else ''


def _as_mapping(value):
    """`arguments` may be a JSON string (Codex function_call, MCP) as well as a nested dict."""
    if isinstance(value, str) and value.strip().startswith('{'):
        try:
            return json.loads(value)
        except Exception:
            return None
    return value


def _describe(fields, depth: int = 0) -> str:
    if depth > _MAX_DEPTH or not isinstance(fields, dict):
        return ''
    folded: dict = {}
    for key, value in fields.items():
        folded.setdefault(str(key).lower(), value)
    found = _first_named_value(folded) or _patched_paths(folded.get('changes'))
    if found:
        return found
    for key in _NESTED_KEYS:
        nested = _as_mapping(folded.get(key))
        found = _describe(nested, depth + 1) if isinstance(nested, dict) else ''
        if found:
            return found
    return ''


def chi_tiet(ev) -> str:
    """One line describing the call in an engine's `tool_call` event; "" when nothing comes out."""
    if not isinstance(ev, dict):
        return ''
    try:
        found = _describe(ev.get('input')) or _describe(ev.get('item'))
    except Exception:
        found = ''
    return _single_line(found) if found else ''
