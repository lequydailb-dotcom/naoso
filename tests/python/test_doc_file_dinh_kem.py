"""A file the user attaches or pastes into the chat box must be READABLE on every engine.

    python tests/run.py doc_file_dinh_kem        (no network)

The bug: pasting a long passage into the chat (the dashboard turns it into
`van-ban-dan-HHMMSS.txt` and uploads it) made Naota answer that the file had to be copied into
the Brain folder before it could be read.

It really was broken, at the seam. The dashboard adds a "[File đính kèm để ĐỌC (đường dẫn): ...]"
block with an absolute path under `STATE_DIR/.staging` and tells the model to read the file
directly. Yet the six API engines have no file reader besides `naota_read_file`, which goes
through `_safe_path` and is locked to the vault. Every turn with an attachment therefore hit
`ValueError: nằm ngoài vault`, and the model turned that error into the advice "move the file into
the Brain". (Claude Code and Codex were fine because they read files natively.)

Three things are locked here:
  1. `_safe_read_path` opens exactly ONE extra folder, and only when asked explicitly.
  2. Nothing else opens with it: no `..`, not the parent of staging, nowhere else on disk.
  3. Writes stay locked to the vault, and a dedicated bot (which does not pass the flag) still
     cannot see staging.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  - puts server/ on sys.path
import os
import sys
import tempfile

_SCRATCH = tempfile.mkdtemp(prefix='naota-dinhkem-')
os.environ.setdefault('NAOTA_STATE_DIR', _SCRATCH)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import asyncio  # noqa: E402
import ast  # noqa: E402
import inspect  # noqa: E402
from pathlib import Path  # noqa: E402

import mcp_hub  # noqa: E402

_failures = []


def expect(name, cond):
    print(('ok   ' if cond else 'FAIL ') + name)
    if not cond:
        _failures.append(name)


PASTED_TEXT = 'đoạn văn dài user vừa dán'

VAULT = Path(_SCRATCH) / 'brains' / 'Brain Default'
VAULT_NOTE = VAULT / 'Sources' / 'ghi-chu.md'
VAULT_NOTE.parent.mkdir(parents=True, exist_ok=True)
VAULT_NOTE.write_text('nội dung trong vault', encoding='utf-8')

STAGE = Path(_SCRATCH) / '.staging'
STAGE.mkdir(parents=True, exist_ok=True)
PASTED = STAGE / 'van-ban-dan-165611.txt'
PASTED.write_text(PASTED_TEXT, encoding='utf-8')

# Same disk, but neither in the vault nor in staging.
OUTSIDE = Path(_SCRATCH) / 'bi-mat.txt'
OUTSIDE.write_text('không được đọc', encoding='utf-8')


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def is_blocked(function, *args, **kwargs):
    """True when the call raises ValueError, i.e. the path was refused."""
    try:
        function(*args, **kwargs)
        return False
    except ValueError:
        return True


def read_path(target, **flags):
    return mcp_hub._safe_read_path(VAULT, target, **flags)


def read_blocked(target, **flags):
    return is_blocked(mcp_hub._safe_read_path, VAULT, target, **flags)


# -- 1. _vung_nhan_file points at STATE_DIR/.staging --
expect('the upload area is STATE_DIR/.staging', mcp_hub._vung_nhan_file() == STAGE.resolve())

# -- 2. _safe_read_path --
expect('a vault file reads as before', read_path('Sources/ghi-chu.md') == VAULT_NOTE.resolve())
expect(
    'BY DEFAULT a staging file stays blocked (dedicated bots must not see it)',
    read_blocked(str(PASTED)),
)
expect(
    'asked explicitly, a staging file reads by ABSOLUTE PATH',
    read_path(str(PASTED), cho_phep_staging=True) == PASTED.resolve(),
)
expect(
    'it also reads by bare FILE NAME (when the path came from another machine)',
    read_path(PASTED.name, cho_phep_staging=True) == PASTED.resolve(),
)
STILL_BLOCKED = (
    ('another file on disk stays blocked even with staging on', str(OUTSIDE)),
    ('climbing `..` out of staging stays blocked', str(STAGE / '..' / 'bi-mat.txt')),
    ("staging's parent folder stays blocked", _SCRATCH),
    (
        'a staging file that does NOT exist is refused, never a phantom path',
        str(STAGE / 'khong-co.txt'),
    ),
)
for label, target in STILL_BLOCKED:
    expect(label, read_blocked(target, cho_phep_staging=True))

# The vault always wins: a same-named file in the vault must hide the staging one, otherwise
# staging would quietly change what a relative path the user types refers to.
shadow = VAULT / PASTED.name
shadow.write_text('bản trong vault', encoding='utf-8')
expect(
    'on a name clash the VAULT file wins',
    read_path(PASTED.name, cho_phep_staging=True) == shadow.resolve(),
)
shadow.unlink()
expect(
    'the original _safe_path is UNCHANGED (writes stay locked to the vault)',
    is_blocked(mcp_hub._safe_path, VAULT, str(PASTED)),
)


# -- 3. The real naota_read_file tool, built through _builtin_tools --
def tool(name, staging):
    _tools, routes = mcp_hub._builtin_tools('full', str(VAULT), staging=staging)
    return routes[name]['call']


read_with_staging = tool('naota_read_file', True)
read_without_staging = tool('naota_read_file', False)

expect(
    'staging on: naota_read_file returns exactly the pasted text',
    PASTED_TEXT in run(read_with_staging({'path': str(PASTED)})),
)
expect(
    'staging on: vault files still read normally',
    'nội dung trong vault' in run(read_with_staging({'path': 'Sources/ghi-chu.md'})),
)

refusal = run(read_without_staging({'path': str(PASTED)}))
expect('staging off: a file outside the brain is refused', refusal.startswith('ERROR:'))
expect(
    'the refusal names the brain boundary, not a machine fault',
    'ngoài bộ não' in refusal and 'khoá tool file trong brain' in refusal,
)

outside_refusal = run(read_with_staging({'path': str(OUTSIDE)}))
expect('staging on still refuses other files on disk', outside_refusal.startswith('ERROR:'))

# `_write` RETURNS an "ERROR: ..." line instead of raising ValueError (changed together with the
# second root for Coding sessions). The Web engine drives tools through text, so an exception in
# the middle of a tool batch kills the whole turn, while an error line lets the model fix the path
# next round. The rule "writing into staging is blocked" is the same; only the reporting changed.
write_result = run(tool('naota_write_file', True)({'path': str(PASTED), 'content': 'x'}))
expect(
    'writing into staging stays blocked (only READ is opened)',
    isinstance(write_result, str) and write_result.startswith('ERROR:'),
)
expect('the pasted file was NOT overwritten', PASTED.read_text(encoding='utf-8') == PASTED_TEXT)


# -- 4. Architecture: the flag fails closed and is part of the cache key --
def default_of(function, parameter):
    return inspect.signature(function).parameters[parameter].default


expect(
    '_builtin_tools defaults to staging=False',
    default_of(mcp_hub._builtin_tools, 'staging') is False,
)
expect(
    'discover_all defaults to staging=False', default_of(mcp_hub.discover_all, 'staging') is False
)

hub_source = Path(SERVER, 'mcp_hub.py').read_text(encoding='utf-8')
# the cache key is one tuple; fold line breaks into single spaces before searching it
flat_hub_source = ' '.join(hub_source.split())
expect(
    'staging is in the discover_all cache key (turns with different flags never share a cache)',
    'bool(force_lazy), lang, bool(staging)' in flat_hub_source,
)
expect(
    'workspace_root is in the cache key too (coding sessions on different repos never share)',
    'bool(staging), _ten_goc(workspace_root)' in flat_hub_source,
)

# The staging flag may only be switched on along the OWNER's chat path. If it appeared on the
# dedicated-bot path, strangers could read the chat upload area, which is exactly the hole an
# older version had to patch.
#
# This is checked with the AST, not by counting lines. The old test pinned the number 2, so when
# the Web engine added one more switch on the right dashboard path the test went red and the
# quickest fix was to bump the number: locking what did not need locking and losing what did.
# What has to hold is WHICH function switches it on, not HOW MANY places do.
#
# `websocket_endpoint._do_turn` left the list. Its ONLY switch was the ChatGPT Web engine branch,
# which was removed together with that model. If the flag shows up there again, the check below
# goes red and whoever changed it has to ask again whether the new path really is the owner's
# chat.
ALLOWED_FUNCTIONS = {
    '_api_stream_mcp',  # the API engines, on the owner's chat path (discover + inventory)
}


def staging_switches(path):
    """(dotted nested function name, line) of every call passing staging=True."""
    found = []

    def walk(node, enclosing):
        for child in ast.iter_child_nodes(node):
            is_function = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            scope = enclosing + [child.name] if is_function else enclosing
            if isinstance(child, ast.Call):
                for keyword in child.keywords:
                    if (
                        keyword.arg == 'staging'
                        and isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is True
                    ):
                        found.append(('.'.join(scope), child.lineno))
            walk(child, scope)

    walk(ast.parse(Path(path).read_text(encoding='utf-8')), [])
    return found


switching_functions = {name for name, _line in staging_switches(Path(SERVER, 'main.py'))}
unexpected = sorted(switching_functions - ALLOWED_FUNCTIONS)
expect(f'only the owner chat path switches staging on (unexpected: {unexpected})', not unexpected)
expect(
    'and it really is still switched on there (not green just because nothing switches it)',
    switching_functions == ALLOWED_FUNCTIONS,
)

print()
if _failures:
    print('FAILED (%d): %s' % (len(_failures), ', '.join(_failures)))
    sys.exit(1)
print('ALL PASS')
