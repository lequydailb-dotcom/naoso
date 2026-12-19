"""A file the user attaches or pastes into the chat box must be READABLE on every engine.

Run with: python tests/run.py doc_file_dinh_kem        (no network)

The bug: pasting a long passage into the chat box (the dashboard cuts it into
`van-ban-dan-HHMMSS.txt` and uploads it) made Naota say the file had to be copied into the Brain
folder by hand before it could be read.

It really was broken, at the joint: the dashboard puts a "[File đính kèm để ĐỌC (đường dẫn): ...]"
block into the question with an absolute path under `STATE_DIR/.staging`, then tells the model to
"read the file directly and answer". The six API engines, though, have no file-reading tool other
than `naota_read_file`, and that tool goes through `_safe_path`, locked to the vault, so every
turn with an attachment blew up with `ValueError: nằm ngoài vault`, and the model read that error
and invented the advice "move the file into the Brain". (Claude Code and Codex were unaffected:
they have native file-reading tools.)

This test pins three things:
  1. `_safe_read_path` opens exactly ONE folder, and only when explicitly asked to.
  2. It opens nothing else alongside: no `..`, not the staging folder's parent, nowhere else on
     the disk.
  3. Writes stay locked to the vault, and a dedicated bot (which passes no flag) still cannot see
     the staging folder.
"""

from _paths import ROOT, SERVER  # noqa: E402,F401  (puts server/ on sys.path)
import os
import sys
import tempfile

scratch_dir = tempfile.mkdtemp(prefix='naota-dinhkem-')
os.environ.setdefault('NAOTA_STATE_DIR', scratch_dir)

try:
    sys.stdout.reconfigure(encoding='utf-8')
except Exception:
    pass

import ast  # noqa: E402
import asyncio  # noqa: E402
import inspect  # noqa: E402
import re  # noqa: E402
from pathlib import Path  # noqa: E402

import mcp_hub  # noqa: E402

failed_checks = []


def check(label, passed):
    print(('ok   ' if passed else 'FAIL ') + label)
    if not passed:
        failed_checks.append(label)


PASTED_TEXT = 'đoạn văn dài user vừa dán'
VAULT = Path(scratch_dir) / 'brains' / 'Brain Default'
(VAULT / 'Sources').mkdir(parents=True, exist_ok=True)
VAULT_NOTE = VAULT / 'Sources' / 'ghi-chu.md'
VAULT_NOTE.write_text('nội dung trong vault', encoding='utf-8')

STAGING = Path(scratch_dir) / '.staging'
STAGING.mkdir(parents=True, exist_ok=True)
PASTED = STAGING / 'van-ban-dan-165611.txt'
PASTED.write_text(PASTED_TEXT, encoding='utf-8')

OUTSIDE = Path(scratch_dir) / 'bi-mat.txt'  # same disk, but neither vault nor staging
OUTSIDE.write_text('không được đọc', encoding='utf-8')


def run_tool(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def refused(func, *args, **kwargs):
    """True when the call RAISES ValueError, meaning it was blocked."""
    try:
        func(*args, **kwargs)
    except ValueError:
        return True
    return False


def read_path(target, **kwargs):
    return mcp_hub._safe_read_path(VAULT, target, **kwargs)


# Part 1: _vung_nhan_file points at STATE_DIR/.staging.
check('the upload area is STATE_DIR/.staging', mcp_hub._vung_nhan_file() == STAGING.resolve())

# Part 2: _safe_read_path.
check(
    'a file in the vault reads as before', read_path('Sources/ghi-chu.md') == VAULT_NOTE.resolve()
)
check(
    'BY DEFAULT a staging file is still blocked (dedicated bots must not see it)',
    refused(mcp_hub._safe_read_path, VAULT, str(PASTED)),
)
check(
    'when asked explicitly, a staging file reads by ABSOLUTE PATH',
    read_path(str(PASTED), cho_phep_staging=True) == PASTED.resolve(),
)
check(
    "it also reads by bare FILE NAME (the case of another machine's path)",
    read_path(PASTED.name, cho_phep_staging=True) == PASTED.resolve(),
)
check(
    'another file on the disk stays blocked even with staging on',
    refused(mcp_hub._safe_read_path, VAULT, str(OUTSIDE), cho_phep_staging=True),
)
check(
    'climbing `..` out of staging stays blocked',
    refused(
        mcp_hub._safe_read_path, VAULT, str(STAGING / '..' / 'bi-mat.txt'), cho_phep_staging=True
    ),
)
check(
    "staging's parent folder stays blocked",
    refused(mcp_hub._safe_read_path, VAULT, scratch_dir, cho_phep_staging=True),
)
check(
    'a staging file that does NOT exist is blocked rather than returned as a ghost path',
    refused(mcp_hub._safe_read_path, VAULT, str(STAGING / 'khong-co.txt'), cho_phep_staging=True),
)
# The vault always wins: a same-named file in the vault must shadow the staging one, or staging
# would quietly change what a relative path the user types means.
shadow = VAULT / PASTED.name
shadow.write_text('bản trong vault', encoding='utf-8')
check(
    'on a name clash the VAULT file wins',
    read_path(PASTED.name, cho_phep_staging=True) == shadow.resolve(),
)
shadow.unlink()
check(
    'the original _safe_path behaves the SAME (writes stay locked to the vault)',
    refused(mcp_hub._safe_path, VAULT, str(PASTED)),
)


# Part 3: the real naota_read_file tool, through _builtin_tools.
def tool_routes(staging):
    _tools, routes = mcp_hub._builtin_tools('full', str(VAULT), staging=staging)
    return routes


read_open = tool_routes(True)['naota_read_file']['call']
read_closed = tool_routes(False)['naota_read_file']['call']

check(
    'staging on: naota_read_file returns the pasted file',
    PASTED_TEXT in run_tool(read_open({'path': str(PASTED)})),
)
check(
    'staging on: a vault file still reads normally',
    'nội dung trong vault' in run_tool(read_open({'path': 'Sources/ghi-chu.md'})),
)

closed_reply = run_tool(read_closed({'path': str(PASTED)}))
check('staging off: reading outside the brain is refused', closed_reply.startswith('ERROR:'))
check(
    'the refusal says this is the brain boundary, not a machine fault',
    'ngoài bộ não' in closed_reply and 'khoá tool file trong brain' in closed_reply,
)

outside_reply = run_tool(read_open({'path': str(OUTSIDE)}))
check('staging on still refuses another file on the disk', outside_reply.startswith('ERROR:'))

# `_write` RETURNS an "ERROR: ..." line instead of raising ValueError (changed together with the
# second root for Coding sessions): the Web engine runs its tool loop in text, so an exception in
# the middle of a tool batch kills the whole turn, whereas an error line lets the model fix the path
# next round. The invariant "writing to staging is blocked" is unchanged; only the reporting is.
write_reply = run_tool(
    tool_routes(True)['naota_write_file']['call']({'path': str(PASTED), 'content': 'x'})
)
check(
    'writing into staging stays blocked (only READING was opened)',
    isinstance(write_reply, str) and write_reply.startswith('ERROR:'),
)
check('the pasted file is NOT overwritten', PASTED.read_text(encoding='utf-8') == PASTED_TEXT)

# Part 4: architecture constraints. The flag fails closed and is part of the cache key.
check(
    '_builtin_tools defaults to staging=False',
    inspect.signature(mcp_hub._builtin_tools).parameters['staging'].default is False,
)
check(
    'discover_all defaults to staging=False',
    inspect.signature(mcp_hub.discover_all).parameters['staging'].default is False,
)

hub_source = Path(SERVER, 'mcp_hub.py').read_text(encoding='utf-8')
check(
    "staging is part of discover_all's cache key (turns with different flags share no cache)",
    re.search(r'bool\(force_lazy\),\s*lang,\s*bool\(staging\)', hub_source) is not None,
)
check(
    'workspace_root is in the cache key too (coding sessions on different repos share none)',
    re.search(r'bool\(staging\),\s*_ten_goc\(workspace_root\)', hub_source) is not None,
)

# The staging flag may only be turned on along the OWNER'S CHAT path. Showing up in a dedicated
# bot branch would let strangers read the chat box's upload area, the very hole an old version
# had to patch.
#
# This is checked through the AST, not by counting lines: the old version pinned the number 2, so
# when the Web engine added one more spot ON the dashboard chat path the test went red, and the
# quickest fix was to bump the number, which pinned what needed no pinning and lost what did.
# What must hold is WHICH FUNCTION turns it on, not HOW MANY places.
#
# `websocket_endpoint._do_turn` left the list. Its ONLY spot was the ChatGPT Web engine branch,
# which was removed together with that model. If the flag reappears in that function the check
# below goes red, and whoever changes it has to ask again whether that new path really is the
# owner's chat.
ALLOWED_FUNCTIONS = {
    '_api_stream_mcp',  # API engines, the owner's chat path (discover + inventory)
}


def staging_enabled_at(path):
    """(dotted nested function name, line) of every call passing staging=True."""
    found = []

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            inner = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                inner = scope + [child.name]
            if isinstance(child, ast.Call):
                for keyword in child.keywords:
                    value = keyword.value
                    if (
                        keyword.arg == 'staging'
                        and isinstance(value, ast.Constant)
                        and value.value is True
                    ):
                        found.append(('.'.join(inner), child.lineno))
            visit(child, inner)

    visit(ast.parse(Path(path).read_text(encoding='utf-8')), [])
    return found


enabling_functions = {name for name, _line in staging_enabled_at(Path(SERVER, 'main.py'))}
unexpected = sorted(enabling_functions - ALLOWED_FUNCTIONS)
check(f"only the owner's chat path turns staging on (unexpected: {unexpected})", not unexpected)
check(
    'and it really is still turned on there (no green just because nothing turns it on)',
    enabling_functions == ALLOWED_FUNCTIONS,
)

print()
if failed_checks:
    print('FAILED (%d): %s' % (len(failed_checks), ', '.join(failed_checks)))
    sys.exit(1)
print('ALL PASS')
