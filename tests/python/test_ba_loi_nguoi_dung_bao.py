"""Three bugs real users reported, and the checks that keep them from coming back.

    python tests/run.py ba_loi

All three are the kind that never shows on a dev machine:

1. INSTALL DIES AT STEP 2 ON VIETNAMESE WINDOWS. `pip install -r requirements.txt` raised
   UnicodeDecodeError in the middle of `setup.bat [2/3]`. The cause: pip reads the file with
   `auto_decode()`, and with no BOM and no PEP-263 style encoding line in the FIRST TWO LINES it
   decodes with `locale.getpreferredencoding()`, which on Vietnamese Windows is cp1252/cp1258,
   while the file carries Vietnamese comments. Linux and macOS have a UTF-8 locale so they never
   see it, and `chcp 65001` in setup.bat does not help either (it changes the console code page,
   not the ANSI one).

2. THE MODEL BLAMES THE WRONG CAUSE WHEN A WRITE IS BLOCKED. A Kanban job at the `suggest` level
   has `naota_write_file` refuse, by design. But the old refusal was vague, and the model made up
   a plausible but entirely wrong cause: the user was told "the filesystem has a sandbox
   permission error" and went hunting for a disk problem, when all that was needed was raising the
   job to Ghi nháp. A message for a MACHINE to read is an interface too, and a wrong one does
   real harm.

3. HITTING THE TOOL ROUND CEILING AND STOPPING WITH NO WAY OUT. The number 8 was hard-coded in
   three different places in engine.py, and the message only gave the number, not where to
   change it.

No network.
"""

from _paths import ROOT, SERVER  # noqa: E402  (also puts server/ on sys.path)
import asyncio
import locale
import os
import re
import sys
import tempfile
from pathlib import Path

failed = []


def check(label, passed, detail=''):
    suffix = f'  [{detail}]' if detail and not passed else ''
    print(('ok   ' if passed else 'FAIL ') + label + suffix)
    if not passed:
        failed.append(label)


# ---- 1. requirements.txt must decode with pip's OWN decoder, even under a cp1252 locale ----
requirements = (ROOT / 'requirements.txt').read_bytes()
first_two_lines = requirements.split(b'\n')[:2]

check(
    'requirements.txt holds Vietnamese comments (otherwise this test proves nothing)',
    any(byte > 127 for byte in requirements),
)
check(
    'CANARY: the encoding line sits in the FIRST TWO LINES (pip looks at exactly two)',
    any(
        line[0:1] == b'#' and re.search(rb'coding[:=]\s*([-\w.]+)', line)
        for line in first_two_lines
    ),
    [line[:40] for line in first_two_lines],
)

# Run pip's OWN function rather than a copy of it: a copy would be marking its own homework.
try:
    from pip._internal.utils.encoding import auto_decode
except Exception as exc:  # a pip new enough to have dropped auto_decode
    print(f'ok   (bỏ qua) pip ở máy này không còn auto_decode: {exc}')
    auto_decode = None


def decodes_under(codepage):
    """True when pip's auto_decode reads the file while the locale reports `codepage`."""
    real_preferred = locale.getpreferredencoding
    locale.getpreferredencoding = lambda do_setlocale=True: codepage
    try:
        auto_decode(requirements)
    except UnicodeDecodeError:
        return False
    finally:
        locale.getpreferredencoding = real_preferred
    return True


if auto_decode is not None:
    # The user's machine exactly: Vietnamese Windows with ANSI code page cp1252.
    check(
        'CANARY: pip reads requirements.txt under a cp1252 locale (Vietnamese Windows)',
        decodes_under('cp1252'),
    )
    check('pip reads it under cp1258 as well', decodes_under('cp1258'))

# The encoding line is a comment, so pip skips it when resolving; it must not turn into an oddly
# named "package".
check(
    'the encoding line is a comment, not a requirement',
    requirements.split(b'\n')[0].startswith(b'#'),
)

# ---- 2. The write refusal must state the RIGHT cause and WHAT TO DO ----
import mcp_hub  # noqa: E402

hub_source = (SERVER / 'mcp_hub.py').read_text(encoding='utf-8')
# Every pre-write fence lives in `_BuiltinKit._write_gate`, shared by naota_write_file and
# naota_edit_file. Its 'readonly' branch returns the `_READONLY_WRITE_REFUSAL` sentence.
gate_at = hub_source.find('async def _write_gate(self, args')
refusal_at = hub_source.find('_READONLY_WRITE_REFUSAL = (')
gate_body = hub_source[gate_at : gate_at + 1400]
refusal_text = gate_body + hub_source[refusal_at : refusal_at + 900]

check(
    'the write refusal branch is found',
    gate_at > 0
    and refusal_at > 0
    and 'readonly' in gate_body
    and '_READONLY_WRITE_REFUSAL' in gate_body,
)
check(
    'CANARY: it says plainly this is NOT a sandbox error (the very cause the model invented)',
    'sandbox' in refusal_text.lower() and 'KHÔNG phải' in refusal_text,
)
check('it says plainly this is not a disk error', 'ổ đĩa' in refusal_text)
check(
    'it names the exact place to change: the Tasks page and the Ghi nháp level',
    'trang Việc' in refusal_text and 'Ghi nháp' in refusal_text,
)
check(
    'it tells the model not to retry the write but to put the content in its answer',
    'ĐỪNG thử ghi lại' in refusal_text,
)

# Run the refusal branch FOR REAL, not just read the words in the source.
vault = Path(tempfile.mkdtemp(prefix='naota-write-test-'))
NOTE = {'path': 'thu.md', 'content': 'xin chao'}
_, suggest_routes = mcp_hub._builtin_tools('suggest', str(vault))
write_tool = suggest_routes.get('naota_write_file')
check(
    'at suggest the write tool is still VISIBLE (so the model knows to ask for more access)',
    write_tool is not None,
)
if write_tool:
    refusal = asyncio.run(write_tool['call'](dict(NOTE)))
    check('at suggest it really refuses', refusal.startswith('ERROR'))
    check('and creates NO file on disk', not (vault / 'thu.md').exists())
    check(
        'the reply carries enough for the user to fix it themselves',
        'Ghi nháp' in refusal and 'sandbox' in refusal.lower(),
        refusal[:80],
    )

_, auto_routes = mcp_hub._builtin_tools('auto', str(vault))
written = asyncio.run(auto_routes['naota_write_file']['call'](dict(NOTE)))
check(
    'at auto it really writes',
    not written.startswith('ERROR') and (vault / 'thu.md').is_file(),
    written[:80],
)

# ---- 3. The tool round ceiling: declared once, adjustable, and the message says what to do ----
import engine  # noqa: E402

engine_source = (SERVER / 'engine.py').read_text(encoding='utf-8')
check('CANARY: no hard-coded range(8) anywhere any more', 'for _ in range(8):' not in engine_source)
check(
    'no message hard-codes the number 8 any more', 'giới hạn 8 vòng gọi tool' not in engine_source
)
# Each loop keeps its round count so the model can be told to wrap up when rounds run low.
check(
    'all three tool loops read from one place',
    engine_source.count('rounds = _max_tool_rounds()') == 3
    and engine_source.count('for round_no in range(rounds):') == 3,
    engine_source.count('rounds = _max_tool_rounds()'),
)

ROUNDS_VAR = 'NAOTA_MAX_TOOL_ROUNDS'
# Default went from 8 to 30 and the upper clamp from 40 to 120. Users kept hitting 8 on ordinary
# multi-step jobs; the brake against a stuck loop moved to _LapGuard, tested below.
CEILING_CASES = (
    (None, 30),
    ('3', 3),
    ('40', 40),
    ('999', 120),
    ('0', 1),
    ('-5', 1),
    ('abc', 30),
    ('', 30),
)
previous_value = os.environ.get(ROUNDS_VAR)
try:
    for configured, expected in CEILING_CASES:
        os.environ.pop(ROUNDS_VAR, None)
        if configured is not None:
            os.environ[ROUNDS_VAR] = configured
        ceiling = engine._max_tool_rounds()
        check(
            f'ceiling with the variable at {configured!r} -> {expected}',
            ceiling == expected,
            ceiling,
        )
    os.environ.pop(ROUNDS_VAR, None)
    out_of_rounds = engine._het_vong_msg()
    check('the message gives the number in force', '30 vòng' in out_of_rounds, out_of_rounds[:70])
    check('the message names the variable that raises the ceiling', ROUNDS_VAR in out_of_rounds)
    check('the message suggests splitting the request', 'chia nhỏ' in out_of_rounds)
    check('the message says the answer may be unfinished', 'còn dở' in out_of_rounds)
    os.environ[ROUNDS_VAR] = '20'
    check('changing the variable changes the message', '20 vòng' in engine._het_vong_msg())
finally:
    os.environ.pop(ROUNDS_VAR, None)
    if previous_value is not None:
        os.environ[ROUNDS_VAR] = previous_value

# ---- The stuck-loop brake (_LapGuard): looks for the actual symptom instead of counting ----
READ_A = [('doc_file', '{"path":"a.md"}')]
guard = engine._LapGuard()
guard.ghi(READ_A)
check('first round: no nudge', guard.loi_nhac() == '' and not guard.ket())
guard.ghi(READ_A)
check('second repeat: still no nudge', guard.loi_nhac() == '')
guard.ghi(READ_A)
check('third identical round: nudge', 'ĐỪNG gọi lại' in guard.loi_nhac())
guard.ghi(READ_A)
check('fourth: not stopped yet (nudged, one more chance)', not guard.ket())
guard.ghi(READ_A)
check('fifth identical round: stop', guard.ket())
stuck_message = engine._loi_ket_vong()
check(
    'the stop message says it is stuck in a loop and what to do',
    'kẹt vòng lặp' in stuck_message and 'đổi model' in stuck_message,
)

read_write_read = engine._LapGuard()
read_write_read.ghi(READ_A)
read_write_read.ghi(READ_A)
read_write_read.ghi([('ghi_file', '{"path":"a.md"}')])  # a different tool breaks the run
read_write_read.ghi(READ_A)  # reading again after a write is legitimate and must not be flagged
check(
    'a different tool or argument breaks the run (read, edit, read again is not flagged)',
    read_write_read.lap == 1 and read_write_read.loi_nhac() == '' and not read_write_read.ket(),
)

reordered = engine._LapGuard()
for _ in range(3):
    reordered.ghi([('b', '{}'), ('a', '{}')])  # order within a round does not matter
check('the same tools in another order still count as a repeat', reordered.lap == 3)

check(
    'all three tool loops carry the stuck-loop brake',
    engine_source.count('guard = _LapGuard()') == 3,
    engine_source.count('guard = _LapGuard()'),
)

env_doc = (ROOT / 'docs' / '16-cau-hinh-env.md').read_text(encoding='utf-8')
check('the new variable is in the env documentation', ROUNDS_VAR in env_doc)

if failed:
    print('\nFAIL - test_ba_loi_nguoi_dung_bao: ' + str(len(failed)) + ' lỗi: ' + ', '.join(failed))
    sys.exit(1)
print('\nOK - test_ba_loi_nguoi_dung_bao: tất cả pass')
